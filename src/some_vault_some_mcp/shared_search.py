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

from .core.filters import escape_string, split_tokens
from .core.frontmatter import extract_all_tags
from .core.indexer import _scan_vault_complete, scoring_vector, shared_generation_reader, under_uncertain
from .core.note_source import EditError, NoteLimits, Snapshot, body_offset, fits, json_text, response_overhead
from .tools.search import _BOOST_FACTOR, _KW_WEIGHT, _SEMANTIC_WEIGHT, _locator, _original_span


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
                previews.append({"line": number, "content": snippet[leading:].rstrip(),
                                 "match_start_byte": start, "match_end_byte": end,
                                 "hit_offset": first - left - leading,
                                 "clipped": bool(left or right < len(line))})
        if count < 20:
            offset += len(match[0].encode())
    if not count:
        return None
    return {"vault": ctx.vault, "path": path, "matching_lines": count, "matches": previews,
            "_digest": hashlib.sha256(raw).hexdigest(),
            "truncated": count > len(previews) or any(preview["clipped"] for preview in previews)}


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
            rank = -hit["matching_lines"] if wildcard else 0
            best.add((rank, ctx.vault, path, hit["matches"][0]["match_start_byte"]), hit)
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
    best.add((-score, vault, path, row["source_start_byte"], row["chunk_index"]), {
        "vault": vault, "path": path, "title": row["title"], "heading": row["heading"] or None,
        "snippet": content[:300], "clipped": len(content) > 300, "score": round(min(1.0, score), 4),
        "tags": split_tokens(row["tags"]), "projects": split_tokens(row["projects"]), "area": row["area"] or None,
        "_digest": row["content_hash"], "source_start_byte": row["source_start_byte"],
        "source_end_byte": row["source_end_byte"], "section_id": row["section_id"],
    })


def _qualify_hits(ctx, cancelled, hits, exact):
    if not ctx.available:
        raise _Changed
    # Process winners for the same note together without retaining every snapshot.
    snapshot = None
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
        if snapshot.revision != "sha256:" + digest:
            raise _Changed
        targets = hit["matches"] if exact else [hit]
        kind = "match" if exact else "source"
        for target in targets:
            start, end = target.pop(f"{kind}_start_byte"), target.pop(f"{kind}_end_byte")
            section = target.pop("section_id", None)
            if "get_note" in ctx.names and isinstance(start, int) and isinstance(end, int):
                locator = _locator(snapshot, path, start, end, kind)
                if locator and section:
                    locator["section_id"] = section
                target.update(locator)
    if not ctx.available:
        raise _Changed


def _error(code, message):
    return {"kind": "error", "code": code, "message": message}


def _compact(hit, *, locators):
    compact = {key: hit[key] for key in ("vault", "path") if key in hit}
    if "score" in hit:
        compact.update(score=hit["score"], snippet=hit["snippet"][:32], clipped=True)
        if locators:
            compact.update({key: hit[key] for key in ("source_revision", "page_start_byte", "source_start_byte",
                                                       "source_end_byte", "section_id") if key in hit})
    else:
        match = hit["matches"][0]
        offset = match["hit_offset"]
        preview = {"line": match["line"], "content": match["content"][offset:offset + 32]}
        if locators:
            preview.update({key: match[key] for key in ("source_revision", "page_start_byte",
                                                        "match_start_byte", "match_end_byte") if key in match})
        compact.update(matching_lines=hit["matching_lines"], truncated=True, matches=[preview])
    return compact


def _bounded(hits, coverage, budget, truncated):
    result = {"hits": [], "truncated": truncated, **coverage}
    if not fits(result, budget):
        return _error("LIMIT_EXCEEDED", "Search coverage exceeds the response budget.")
    for hit in hits:
        result["hits"].append(hit)
        if fits(result, budget):
            continue
        result["truncated"] = True
        result["hits"][-1] = _compact(hit, locators=True)
        if not fits(result, budget):
            result["hits"][-1] = _compact(hit, locators=False)
        if not fits(result, budget):
            result["hits"].pop()
            break
    return result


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
    from .tools.search import EmbeddingError, _ranked as rank_single

    limit = args["top_k"]

    def rank(ctx, cancelled):
        if (ctx.provider is None or not ctx.config.db_path
                or not ctx.gate.is_ready and _read_manifest(ctx.config.db_path) is None):
            return None, False
        return rank_single(
            args["query"], ctx.config.db_path, ctx.provider, limit + 1, args.get("tags"),
            args.get("folder"), ctx.root, ctx.limits, "get_note" in ctx.names, args["mode"] == "hybrid",
        )

    try:
        results, skipped = await _in_vault(ctx, cancelled, rank)
    except EmbeddingError:
        return _error("EMBEDDING_ERROR", "Invalid or unavailable query embedding. Use mode='exact' or retry.")
    if results is None:
        return _error("SEARCH_UNAVAILABLE", "Ranked search is unavailable. Use mode='exact' or retry.")
    hits = [{"path": row.file_path, **row.model_dump(exclude={"file_path"}, exclude_unset=True)}
            for row in results[:limit]]
    coverage = {"partial": skipped, "unavailable": []}
    return _bounded(hits, coverage, ctx.budget, len(results) > limit or any(hit["clipped"] for hit in hits))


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
        coverage = {"partial": bool(partial or unavailable),
                    "unavailable": sorted(unavailable, key=lambda entry: entry["vault"])}
        if getattr(contexts[0], "single_vault", False):
            for hit in hits:
                del hit["vault"]
        elif not wildcard:
            coverage["vault"] = contexts[0].vault
        truncated = best.count > args["top_k"] or any(hit.get("truncated", hit.get("clipped")) for hit in hits)
        return _bounded(hits, coverage, budget, truncated)
    except (_Changed, _Unavailable):
        return _error("INCOMPLETE_SEARCH", "Search inputs changed. Retry the search.")
    finally:
        cancelled.set()
