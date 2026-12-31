"""Coordinate search passes and drain per-vault workers on shutdown."""

import asyncio
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

from ..core.indexer import scoring_vector
from ..mcp.responses import response_overhead
from ..vault.view import can_edit_path
from .exact import _exact_vault
from .live import _Changed, _Unavailable, _check_cancelled, _prepare, _qualify_hits
from .pooled import _rank_vault
from .ranking import _WORDS, _Best, _Bm25, _rank_candidate
from .results import _bounded, _error

_workers: dict[str, ThreadPoolExecutor] = {}
_retiring: set[ThreadPoolExecutor] = set()
_worker_lock = threading.Lock()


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
    from .generations import _read_manifest
    from .local import EmbeddingError, _ranked_compact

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
