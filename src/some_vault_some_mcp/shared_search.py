"""Live exact search and pooled ranked search for shared vaults."""

from __future__ import annotations

import asyncio
import hashlib
import heapq
import math
import re
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass, field
from itertools import islice

from .core.filters import escape_string
from .core.frontmatter import extract_all_tags
from .core.indexer import _scan_vault_complete, scoring_vector, shared_generation_reader, under_uncertain
from .core.note_pages import first_page_end, jump_for
from .core.note_source import EditError, NoteLimits, Snapshot, body_offset
from .mcp.responses import fits, json_text, response_overhead
from .shared_view import can_edit_path
from .tools.search import (_BOOST_FACTOR, _KW_WEIGHT, _SEMANTIC_WEIGHT, _distinct_title,
                           _original_span, _score_int)


_WORDS = re.compile(r"\w+")
_LINES = re.compile(r"[^\r\n]*(?:\r\n?|\n|\Z)")
_BATCH_SIZE = 256
_COLUMN_NAMES = (
    "file_path", "chunk_index", "content_hash", "vector", "content", "title", "heading",
    "tags", "projects", "area", "source_start_byte", "source_end_byte", "section_id",
)
_workers: dict[str, ThreadPoolExecutor] = {}
_retiring: set[ThreadPoolExecutor] = set()
_worker_lock = threading.Lock()


class _Unavailable(Exception):
    pass


class _Changed(Exception):
    pass


def _check_cancelled(cancelled):
    if cancelled.is_set():
        raise asyncio.CancelledError


def drain_search(root: str) -> None:
    """Drain search work before the caller releases the vault's root lock."""
    with _worker_lock:
        worker = _workers.get(root)
        if worker is None:
            return
        _retiring.add(worker)
    # A cancelled asyncio caller cannot interrupt a running filesystem or index read.
    worker.shutdown(wait=True)
    with _worker_lock:
        if _workers.get(root) is worker:
            del _workers[root]
        _retiring.discard(worker)


async def _in_vault(ctx, cancelled, function, *args):
    # A blocked vault can occupy only its own worker. Never queue writer work on it.
    key = ctx.config.vault_path

    def run():
        _check_cancelled(cancelled)
        with _worker_lock:
            if not ctx.runtime.ready or worker in _retiring:
                raise _Unavailable("offline")
        if not ctx.available:
            raise _Unavailable("offline")
        # Locator checks must reserve the vault field added to get_note pages.
        response_overhead.set(getattr(ctx, "overhead", 0))
        result = function(ctx, cancelled, *args)
        if not ctx.available:
            raise _Unavailable("offline")
        return result

    with _worker_lock:
        worker = _workers.get(key)
        if not ctx.runtime.ready or worker in _retiring:
            raise _Unavailable("offline")
        if worker is None:
            worker = _workers[key] = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vault-search")
        future = asyncio.get_running_loop().run_in_executor(worker, copy_context().run, run)

    return await future


@dataclass(frozen=True)
class _Filters:
    folder: str
    tags: frozenset[str]

    def _inside(self, path, folder):
        return not folder or path.startswith(folder + "/")

    def file(self, ctx, path):
        if not self._inside(path, self.folder):
            return False
        try:
            return ctx.visible(path)
        except ValueError:
            return False

    def prefix(self, ctx, prefix):
        if self._inside(self.folder, prefix) or prefix == self.folder:
            return ctx.may_read_prefix(self.folder)
        return self._inside(prefix, self.folder) and ctx.may_read_prefix(prefix)

    def inventory(self, ctx, cancelled):
        if getattr(ctx, "unfiltered_local", False):
            from .core.paths import walk_vault
            # The local walker also admits safe file aliases and literal POSIX backslashes.
            paths = [path for path in walk_vault(ctx.root) if ctx.listed(path) and self.file(ctx, path)]
            return paths, set(), set()
        try:
            scan = _scan_vault_complete(
                ctx.config.vault_path, excluded_dirs=ctx.config.excluded_dirs,
                may_visit=lambda prefix: self.prefix(ctx, prefix),
                may_read=lambda path: self.file(ctx, path),
                check_cancelled=lambda: _check_cancelled(cancelled),
            )
        except OSError as exc:
            raise _Unavailable("unreadable") from exc
        if "" in scan.uncertain_prefixes:
            raise _Unavailable("unreadable")
        uncertain = {prefix for prefix in scan.uncertain_prefixes if self.prefix(ctx, prefix)}
        skipped = {path for path in scan.skipped if path.lower().endswith(".md") and self.file(ctx, path)}
        if getattr(ctx, "excluded_tags", None):
            skipped = {path for path in skipped if ctx.read_sibling(path) is not None}
        return sorted(scan.files), uncertain, skipped

    def live(self, ctx, path):
        try:
            raw = ctx.snapshot(path).raw if getattr(ctx, "unfiltered_local", False) else ctx.read(path)
        except ValueError:
            return None
        text = raw.decode()
        if not self.tags or self.tags.intersection(extract_all_tags(text.replace("\r\n", "\n").replace("\r", "\n"))):
            return raw, text
        return None


@dataclass
class _Candidate:
    # Heap root is the least desirable hit, including tie order.
    key: tuple
    hit: dict = field(compare=False)

    def __lt__(self, other):
        return self.key > other.key


class _Best:
    def __init__(self, limit):
        self.limit = limit
        self.heap = []
        self.count = 0

    def add(self, key, hit):
        self.count += 1
        candidate = _Candidate(key, hit)
        if len(self.heap) < self.limit:
            heapq.heappush(self.heap, candidate)
        elif key < self.heap[0].key:
            heapq.heapreplace(self.heap, candidate)

    def hits(self):
        return [entry.hit for entry in sorted(self.heap, key=lambda entry: entry.key)]

    def extend(self, other):
        for candidate in other.heap:
            self.add(candidate.key, candidate.hit)
        self.count += other.count - len(other.heap)


def _snapshot(ctx, path, raw, digest):
    try:
        start, editable = body_offset(raw), True
    except EditError:
        start, editable = len(raw), False
    limits = NoteLimits(ctx.budget, ctx.config.max_source_bytes)
    return Snapshot(path, raw, "sha256:" + digest, start, editable, (0, 0, 0), limits)


def _exact_hit(ctx, path, raw, text, needle, sensitive, cancelled):
    count = offset = 0
    previews = []
    width = min(300, ctx.budget // 4)
    for number, match in enumerate(_LINES.finditer(text), 1):
        if number % _BATCH_SIZE == 0:
            _check_cancelled(cancelled)
        line = match[0].rstrip("\r\n")
        position = (line if sensitive else line.lower()).find(needle)
        if position >= 0:
            count += 1
            if count <= 20:
                first, last = _original_span(line, position, position + len(needle), sensitive)
                start = offset + len(line[:first].encode())
                end = start + len(line[first:last].encode())
                left = min(max(0, len(line) - width), max(0, first - width // 3))
                right = min(len(line), left + width)
                snippet = line[left:right]
                leading = min(first - left, len(snippet) - len(snippet.lstrip()))
                entry = {"line": number, "preview": snippet[leading:].rstrip(),
                         "_match_start_byte": start, "_match_end_byte": end,
                         "_hit_offset": first - left - leading}
                if left or right < len(line):
                    entry["clipped"] = True
                previews.append(entry)
        if count < 20:
            offset += len(match[0].encode())
    if not count:
        return None
    hit = {"vault": ctx.vault, "path": path, "matches": previews,
           "_matching_lines": count, "_digest": hashlib.sha256(raw).hexdigest()}
    if count > len(previews):
        hit["matching_lines"] = count
    return hit


def _exact_vault(ctx, cancelled, filters, needle, sensitive, wildcard, top_k):
    if not ctx.available:
        raise _Unavailable("offline")
    paths, uncertain, skipped = filters.inventory(ctx, cancelled)
    best = _Best(top_k)
    for path in paths:
        _check_cancelled(cancelled)
        try:
            note = filters.live(ctx, path)
        except (OSError, UnicodeError, EditError):
            skipped.add(path)
            continue
        if note is not None and (hit := _exact_hit(ctx, path, *note, needle, sensitive, cancelled)):
            rank = -hit["_matching_lines"] if wildcard else 0
            best.add((rank, ctx.vault, path, hit["matches"][0]["_match_start_byte"]), hit)
    if not ctx.available:
        raise _Unavailable("offline")
    return best, bool(uncertain or skipped)


def _rows(table, paths, cancelled):
    paths = iter(paths)
    while batch_paths := list(islice(paths, _BATCH_SIZE)):
        _check_cancelled(cancelled)
        strings = ",".join(f"'{escape_string(path)}'" for path in batch_paths)
        batches = table.search().where(f"file_path IN ({strings})").select(list(_COLUMN_NAMES))
        with batches.to_batches(batch_size=_BATCH_SIZE) as reader:
            for batch in reader:
                _check_cancelled(cancelled)
                yield from batch.to_pylist()


def _file_rows(table, eligible, dimensions, cancelled):
    """Verify complete chunks before permitting any row from a file to score."""
    seen = Counter()
    row_hashes = Counter()
    invalid = set()
    for row in _rows(table, eligible, cancelled):
        path = row["file_path"]
        digest, count = eligible[path]
        index = row["chunk_index"]
        if (row["content_hash"] != digest or not isinstance(index, int) or not 0 <= index < count
                or seen[path] & (1 << index) or not isinstance(row["content"], str)):
            invalid.add(path)
            continue
        try:
            scoring_vector(row["vector"], dimensions)
        except ValueError:
            invalid.add(path)
            continue
        seen[path] |= 1 << index
        # Row order may change when a generation is copied. Chunk indices are unique.
        row_hashes[path] ^= int.from_bytes(hashlib.sha256(json_text(row).encode()).digest(), "big")
    valid = {path: row_hashes[path] for path, (_, count) in eligible.items()
             if path not in invalid and seen[path].bit_count() == count}
    return valid


@dataclass(frozen=True)
class _RankPass:
    generation: str
    signature: bytes
    partial: bool


def _status(ctx, cancelled, ranked):
    if not ctx.available:
        return "offline"
    if ranked:
        if not ctx.features["semantic_search"]:
            return "disabled"
        if ctx.provider is None or not ctx.config.db_path:
            return "index_unavailable"
        if ctx.gate is not None and not ctx.gate.is_ready:
            return "index_unavailable" if ctx.gate.error else "indexing"
    return None


def _prepare(ctx, cancelled, ranked, folder, tags):
    reason = _status(ctx, cancelled, ranked)
    if not reason and folder:
        from .shared_storage import canonical_relative
        try:
            folder = canonical_relative(ctx.config.vault_path, folder, prospective=True,
                                        literal_backslash=getattr(ctx, "unfiltered_local", False))
        except (OSError, ValueError):
            return "unreadable", None
    return reason, None if reason else _Filters(folder, tags)


def _rank_vault(ctx, cancelled, filters, consume, expected=None):
    if reason := _status(ctx, cancelled, ranked=True):
        raise _Unavailable(reason)
    paths, uncertain, skipped = filters.inventory(ctx, cancelled)
    current = {}
    for path in paths:
        _check_cancelled(cancelled)
        try:
            note = filters.live(ctx, path)
        except (OSError, UnicodeError):
            skipped.add(path)
            continue
        if note is not None:
            current[path] = hashlib.sha256(note[0]).hexdigest()
    # Live reads occur outside the lease. The lease and all blocking work in
    # this pass belong to one vault.
    _check_cancelled(cancelled)
    if not ctx.runtime.ready:
        raise _Unavailable("offline")
    try:
        with shared_generation_reader(ctx.config.db_path, ctx.provider) as (table, generation, coverage):
            if table is None:
                raise _Unavailable("index_unavailable")
            _check_cancelled(cancelled)
            uncertain |= {prefix for prefix in coverage["uncertain_prefixes"] if filters.prefix(ctx, prefix)}
            files = coverage["files"]
            eligible = {path: (digest, files[path][1]) for path, digest in current.items()
                        if path in files and files[path][0] == digest and not under_uncertain(path, uncertain)}
            valid = _file_rows(table, eligible, ctx.provider.dimensions, cancelled)
            missing = current.keys() - valid.keys()
            # Include the eligible live revisions even when their chunks are pending.
            signature = hashlib.sha256(json_text([current, valid, sorted(skipped), sorted(uncertain)]).encode()).digest()
            if expected is not None and signature != expected.signature:
                raise _Changed
            for row in _rows(table, (path for path in valid if eligible[path][1]), cancelled):
                consume(ctx.vault, row)
    except (OSError, ValueError, RuntimeError) as exc:
        raise _Unavailable("index_unavailable") from exc
    if not ctx.available:
        raise _Unavailable("offline")
    return _RankPass(generation, signature, bool(missing or skipped or uncertain))


@dataclass
class _Bm25:
    terms: set[str]
    count: int = 0
    total_length: int = 0
    frequency: Counter = field(default_factory=Counter)
    maximum: float = 0.0

    def stats(self, vault, row):
        tokens = Counter(_WORDS.findall(row["content"].casefold()))
        self.count += 1
        self.total_length += tokens.total()
        self.frequency.update(self.terms.intersection(tokens))

    def score(self, row):
        if not self.total_length or not self.terms:
            return 0.0
        tokens = Counter(_WORDS.findall(row["content"].casefold()))
        average = self.total_length / self.count
        length_factor = 1.2 * (0.25 + 0.75 * tokens.total() / average)
        return math.fsum(math.log1p((self.count - self.frequency[term] + 0.5) / (self.frequency[term] + 0.5))
                         * 2.2 * tokens[term] / (tokens[term] + length_factor)
                         for term in self.terms if tokens[term])

    def observe(self, vault, row):
        self.maximum = max(self.maximum, self.score(row))


def _rank_candidate(best, vector, bm25, vault, row):
    values = row["vector"]
    norm = math.hypot(*values)
    cosine = max(0.0, min(1.0, math.fsum(q * (v / norm) for q, v in zip(vector, values))))
    score = cosine
    if bm25 is not None:
        keyword = bm25.score(row) / bm25.maximum if bm25.maximum else 0.0
        score = _SEMANTIC_WEIGHT * cosine + _KW_WEIGHT * keyword
        if cosine and keyword:
            score *= _BOOST_FACTOR
    path, content = row["file_path"], row["content"]
    hit = {"vault": vault, "path": path}
    if title := _distinct_title(path, row["title"]):
        hit["title"] = title
    if heading := row["heading"]:
        hit["heading"] = heading
    hit["score"] = _score_int(score)
    hit["snippet"] = content[:300]
    if len(content) > 300:
        hit["clipped"] = True
    hit.update(
        _digest=row["content_hash"],
        _source_start_byte=row["source_start_byte"],
        _source_end_byte=row["source_end_byte"],
    )
    best.add((-score, vault, path, row["source_start_byte"], row["chunk_index"]), hit)


def _qualify_hits(ctx, cancelled, hits, exact):
    if not ctx.available:
        raise _Changed
    # Process winners for the same note together without retaining every snapshot.
    snapshot = None
    first_end = None
    first_checked = False
    for hit in sorted(hits, key=lambda candidate: candidate["path"]):
        _check_cancelled(cancelled)
        path, digest = hit["path"], hit.pop("_digest")
        if snapshot is None or path != snapshot.path:
            try:
                if getattr(ctx, "unfiltered_local", False):
                    snapshot = ctx.snapshot(path)
                else:
                    raw = ctx.read(path)
                    snapshot = _snapshot(ctx, path, raw, hashlib.sha256(raw).hexdigest())
            except (OSError, ValueError, EditError) as exc:
                raise _Changed from exc
            first_end = None
            first_checked = False
        if snapshot.revision != "sha256:" + digest:
            raise _Changed
        targets = hit["matches"] if exact else [hit]
        kind = "match" if exact else "source"
        note_rev = None
        for target in targets:
            start, end = target.pop(f"_{kind}_start_byte"), target.pop(f"_{kind}_end_byte")
            if ("get_note" in ctx.names and isinstance(start, int) and isinstance(end, int)
                    and not isinstance(start, bool) and not isinstance(end, bool)):
                if not first_checked:
                    first_end = first_page_end(snapshot, can_edit=can_edit_path(ctx, path))
                    first_checked = True
                jump = jump_for(snapshot, path, start, end, first_end)
                if jump is not None:
                    target["start_byte"], note_rev = jump
        if note_rev is not None:
            if exact:
                reordered = {k: hit[k] for k in ("vault", "path") if k in hit}
                reordered["revision"] = note_rev
                for k, v in hit.items():
                    if k not in reordered:
                        reordered[k] = v
                hit.clear()
                hit.update(reordered)
            else:
                hit["revision"] = note_rev
    if not ctx.available:
        raise _Changed


def _error(code, message):
    return {"kind": "error", "code": code, "message": message}


def _strip_internal(hit):
    out = {k: v for k, v in hit.items() if not k.startswith("_")}
    if "matches" in out:
        out["matches"] = [{k: v for k, v in m.items() if not k.startswith("_")} for m in out["matches"]]
    return out


def _result_payload(accepted, coverage, truncated):
    out = {}
    if "vault" in coverage:
        out["vault"] = coverage["vault"]
    out["hits"] = accepted
    if truncated:
        out["truncated"] = True
    if coverage.get("partial"):
        out["partial"] = True
    if coverage.get("unavailable"):
        out["unavailable"] = coverage["unavailable"]
    return out


def _slice_text(text: str, length: int, offset: int | None) -> str:
    if offset is None:
        return text[:length]
    left = min(max(0, len(text) - length), max(0, offset - length // 3))
    return text[left:left + length]


def _shrink_field(base, orig_text, offset, min_len, setter, trial_fits):
    if len(orig_text) <= min_len:
        return None
    if not trial_fits(setter(base, _slice_text(orig_text, min_len, offset), True)):
        return None
    lo, hi = min_len, len(orig_text) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if trial_fits(setter(base, _slice_text(orig_text, mid, offset), True)):
            lo = mid
        else:
            hi = mid - 1
    return setter(base, _slice_text(orig_text, lo, offset), True)


def _fit_hit(raw_hit, trial_fits):
    public = _strip_internal(raw_hit)
    if trial_fits(public):
        return public
    for key in ("title", "heading"):
        if key in public:
            public = {k: v for k, v in public.items() if k != key}
            if trial_fits(public):
                return public

    if "matches" in raw_hit:
        total = raw_hit.get("_matching_lines", len(raw_hit["matches"]))
        matches = public["matches"]

        def with_matches(k):
            kept = [dict(m) for m in matches[:k]]
            cand = {k2: v for k2, v in public.items() if k2 not in ("matches", "matching_lines", "revision")}
            if "revision" in public and any("start_byte" in m for m in kept):
                cand["revision"] = public["revision"]
            if k < total:
                cand["matching_lines"] = total
            cand["matches"] = kept
            return cand

        if len(matches) > 1:
            if trial_fits(with_matches(1)):
                lo, hi = 1, len(matches) - 1
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    if trial_fits(with_matches(mid)):
                        lo = mid
                    else:
                        hi = mid - 1
                return with_matches(lo)
            public = with_matches(1)

        first_raw = raw_hit["matches"][0]
        orig_text = first_raw["preview"]
        offset = first_raw.get("_hit_offset", 0)
        orig_clipped = bool(first_raw.get("clipped"))

        def set_match(base, text, clipped):
            cand = dict(base)
            m0 = dict(base["matches"][0])
            m0["preview"] = text
            if clipped:
                m0["clipped"] = True
            else:
                m0.pop("clipped", None)
            cand["matches"] = [m0]
            return cand

        if fitted := _shrink_field(public, orig_text, offset, 1, set_match, trial_fits):
            return fitted

        if "revision" in public or "start_byte" in public["matches"][0]:
            no_jump = {k: v for k, v in public.items() if k != "revision"}
            m0 = {k: v for k, v in public["matches"][0].items() if k != "start_byte"}
            no_jump["matches"] = [m0]
            no_jump = set_match(no_jump, orig_text, orig_clipped)
            if trial_fits(no_jump):
                return no_jump
            if fitted := _shrink_field(no_jump, orig_text, offset, 1, set_match, trial_fits):
                return fitted
        return None

    orig_text = raw_hit["snippet"]
    orig_clipped = bool(raw_hit.get("clipped"))

    def set_snippet(base, text, clipped):
        cand = dict(base)
        cand["snippet"] = text
        if clipped:
            cand["clipped"] = True
        else:
            cand.pop("clipped", None)
        return cand

    if fitted := _shrink_field(public, orig_text, None, 1, set_snippet, trial_fits):
        return fitted

    if "start_byte" in public or "revision" in public:
        no_jump = {k: v for k, v in public.items() if k not in ("start_byte", "revision")}
        no_jump = set_snippet(no_jump, orig_text, orig_clipped)
        if trial_fits(no_jump):
            return no_jump
        if fitted := _shrink_field(no_jump, orig_text, None, 1, set_snippet, trial_fits):
            return fitted
    return None


def _bounded(hits, coverage, budget, truncated):
    if not fits(_result_payload([], coverage, truncated or bool(hits)), budget):
        return _error("LIMIT_EXCEEDED", "Search coverage exceeds the response budget.")
    accepted = []
    for i, raw_hit in enumerate(hits):
        reserve_trunc = truncated or i < len(hits) - 1

        def trial_fits(cand):
            return fits(_result_payload(accepted + [cand], coverage, reserve_trunc), budget)

        fitted = _fit_hit(raw_hit, trial_fits)
        if fitted is None:
            truncated = True
            break
        accepted.append(fitted)
    return _result_payload(accepted, coverage, truncated)


async def _ranked(contexts, filters, cancelled, args, best, unavailable):
    hybrid = args["mode"] == "hybrid"
    provider = contexts[0].provider
    try:
        vector = await asyncio.to_thread(lambda: scoring_vector(provider.embed_query(args["query"]), provider.dimensions))
    except Exception:
        return _error("EMBEDDING_ERROR", "Invalid or unavailable query embedding. Use mode='exact' or retry.")
    norm = math.hypot(*vector)
    vector = [value / norm for value in vector]
    bm25 = _Bm25(set(_WORDS.findall(args["query"].casefold()))) if hybrid else None

    def rank(vault, row):
        _rank_candidate(best, vector, bm25, vault, row)

    first_passes = {}
    for ctx in contexts:
        local_stats = _Bm25(bm25.terms) if hybrid else None
        local_best = _Best(best.limit)

        def rank_local(vault, row):
            _rank_candidate(local_best, vector, None, vault, row)

        try:
            first_passes[ctx.vault] = await _in_vault(ctx, cancelled, _rank_vault, filters[ctx.vault],
                                                    local_stats.stats if hybrid else rank_local)
        except _Unavailable as exc:
            unavailable.append({"vault": ctx.vault, "reason": str(exc)})
            continue
        if hybrid:
            bm25.count += local_stats.count
            bm25.total_length += local_stats.total_length
            bm25.frequency.update(local_stats.frequency)
        else:
            best.extend(local_best)
    if not first_passes:
        return _error("SEARCH_UNAVAILABLE", "Ranked search is unavailable. Use mode='exact' or retry.")
    if hybrid:
        for consume in (bm25.observe, rank):
            for ctx in contexts:
                if state := first_passes.get(ctx.vault):
                    try:
                        await _in_vault(ctx, cancelled, _rank_vault, filters[ctx.vault], consume, state)
                    except _Unavailable as exc:
                        raise _Changed from exc
    return any(state.partial for state in first_passes.values())


async def _single_index(ctx, cancelled, args):
    # Unfiltered VAULT_PATH indexes predate shared coverage and can serve older generations.
    from .core.indexer import _read_manifest
    from .tools.search import EmbeddingError, _ranked_compact

    limit = args["top_k"]

    def rank(ctx, cancelled):
        if (ctx.provider is None or not ctx.config.db_path
                or not ctx.gate.is_ready and _read_manifest(ctx.config.db_path) is None):
            return None, False
        return _ranked_compact(
            args["query"], ctx.config.db_path, ctx.provider, limit + 1, args.get("tags"),
            args.get("folder"), ctx.root, ctx.limits, "get_note" in ctx.names, args["mode"] == "hybrid",
            can_edit=can_edit_path(ctx, ""),
        )

    try:
        results, skipped = await _in_vault(ctx, cancelled, rank)
    except EmbeddingError:
        return _error("EMBEDDING_ERROR", "Invalid or unavailable query embedding. Use mode='exact' or retry.")
    if results is None:
        return _error("SEARCH_UNAVAILABLE", "Ranked search is unavailable. Use mode='exact' or retry.")
    coverage = {"partial": True} if skipped else {}
    return _bounded(results[:limit], coverage, ctx.budget, len(results) > limit)


async def search(contexts: list, args: dict, *, wildcard: bool, partial: bool = False) -> dict:
    if not contexts:
        return _error("PERMISSION_DENIED", "No searchable vault is readable.")
    args = {"mode": "hybrid", "top_k": 10, **args}
    if not args["query"]:
        return _error("INVALID_ARGUMENT", "Supply a nonempty search query.")
    exact = args["mode"] == "exact"
    cancelled = threading.Event()
    best = _Best(args["top_k"])
    budget = min(ctx.budget for ctx in contexts)
    unavailable, ready = [], []
    filters = {}
    folder = (args.get("folder") or "").strip("/")
    tags = frozenset(tag.lower() for tag in args.get("tags") or ())
    try:
        if not exact and getattr(contexts[0], "unfiltered_local", False):
            return await _single_index(contexts[0], cancelled, args)
        for ctx in sorted(contexts, key=lambda item: item.vault):
            try:
                reason, view_filters = await _in_vault(ctx, cancelled, _prepare, not exact, folder, tags)
            except _Unavailable as exc:
                reason, view_filters = str(exc), None
            if reason:
                unavailable.append({"vault": ctx.vault, "reason": reason})
            else:
                filters[ctx.vault] = view_filters
                ready.append(ctx)
        if exact:
            sensitive = args.get("case_sensitive", False)
            needle = args["query"] if sensitive else args["query"].lower()
            succeeded = 0
            for ctx in ready:
                try:
                    local, skipped = await _in_vault(ctx, cancelled, _exact_vault, filters[ctx.vault],
                                                     needle, sensitive, wildcard, args["top_k"])
                except _Unavailable as exc:
                    unavailable.append({"vault": ctx.vault, "reason": str(exc)})
                    continue
                succeeded += 1
                partial |= skipped
                best.extend(local)
            if not succeeded:
                return _error("SEARCH_UNAVAILABLE", "Exact search is unavailable.")
        else:
            if not ready:
                return _error("SEARCH_UNAVAILABLE", "Ranked search is unavailable. Use mode='exact' or retry.")
            result = await _ranked(ready, filters, cancelled, args, best, unavailable)
            if isinstance(result, dict):
                return result
            partial |= result
        hits = best.hits()
        for ctx in ready:
            if selected := [hit for hit in hits if hit["vault"] == ctx.vault]:
                await _in_vault(ctx, cancelled, _qualify_hits, selected, exact)
        if any(not ctx.available for ctx in ready if not any(
                item["vault"] == ctx.vault for item in unavailable)):
            raise _Changed
        coverage = {}
        if partial or unavailable:
            coverage["partial"] = True
        if unavailable:
            coverage["unavailable"] = sorted(unavailable, key=lambda entry: entry["vault"])
        single_vault = getattr(contexts[0], "single_vault", False)
        if single_vault or not wildcard:
            for hit in hits:
                hit.pop("vault", None)
        if not single_vault and not wildcard:
            coverage["vault"] = contexts[0].vault
        truncated = best.count > args["top_k"]
        return _bounded(hits, coverage, budget, truncated)
    except (_Changed, _Unavailable):
        return _error("INCOMPLETE_SEARCH", "Search inputs changed. Retry the search.")
    finally:
        cancelled.set()
