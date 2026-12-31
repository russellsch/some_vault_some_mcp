"""Pooled shared search, permission-sensitive coverage, and cancellation."""

import asyncio
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from some_vault_some_mcp.search import generations, pooled, query as search_query
from some_vault_some_mcp.vault import storage as shared_runtime
from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.core import indexer
from some_vault_some_mcp.vault import paths
from some_vault_some_mcp.mcp.responses import fits


class Provider:
    dimensions = 2
    model = "test-pooling"

    def __init__(self):
        self.query = [1, 0]
        self.queries = 0
        self.documents = 0

    def embed_query(self, query):
        self.queries += 1
        return self.query

    def embed_texts(self, texts):
        vectors = []
        for text in texts:
            self.documents += 1
            if "underflows" in text:
                vectors.append([1e-60, 0])
            elif "balanced" in text:
                vectors.append([0.8, 0.6])
            elif "keyword_only" in text:
                vectors.append([0, 1])
            else:
                vectors.append([1, 0])
        return vectors


class View:
    def __init__(self, base, vault, provider, *, private=True, enabled=True, budget=12000):
        self.root = base / vault
        self.root.mkdir(exist_ok=True)
        self.vault = vault
        self.config = VaultMcpConfig(vault_path=str(self.root), db_path=str(base / f"{vault}.lance"))
        self.provider = provider
        self.gate = None
        self.runtime = SimpleNamespace(ready=True)
        self.available = True
        self.case_sensitive = True
        self.names = {"get_note": "get_note"}
        self.features = {"semantic_search": enabled}
        self.private = private
        self.budget = budget

    def visible(self, path):
        return self.private or not path.startswith("private/")

    def may_read_prefix(self, path):
        return self.private or not (path == "private" or path.startswith("private/"))

    def read(self, path):
        assert self.visible(path), "search touched a denied source"
        return (self.root / path).read_bytes()

    def write(self, path, text):
        note = self.root / path
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text(text, encoding="utf8")

    def index(self, *, incremental=False, **kwargs):
        run = indexer.incremental_index if incremental else indexer.full_index
        return run(str(self.root), self.config.db_path, self.provider, shared_config=self.config, **kwargs)


async def find(views, mode="hybrid", query="apple", **kwargs):
    return await search_query.search(views, {"mode": mode, "query": query, **kwargs}, wildcard=len(views) > 1)


@pytest.mark.parametrize("changed", [False, True])
def test_shared_read_distinguishes_windows_timestamps_from_live_changes(tmp_path, monkeypatch, changed):
    view = View(tmp_path, "a", Provider())
    view.write("note.md", "apple")
    before = (view.root / "note.md").lstat()
    calls = 0

    def handle_stat(fd):
        nonlocal calls
        info = os.fstat(fd)
        calls += 1
        # Windows path stat can report creation time where fstat reports change time.
        return SimpleNamespace(
            st_dev=info.st_dev, st_ino=info.st_ino, st_size=info.st_size,
            st_mode=info.st_mode, st_nlink=info.st_nlink,
            st_mtime_ns=info.st_mtime_ns,
            st_ctime_ns=before.st_ctime_ns + 100 * (calls if changed else 1),
        )

    monkeypatch.setattr(shared_runtime, "os", SimpleNamespace(**{**vars(os), "fstat": handle_stat}))
    if changed:
        with pytest.raises(OSError, match="File changed during read"):
            shared_runtime.read_bytes(view.config, "note.md")
    else:
        assert shared_runtime.read_bytes(view.config, "note.md") == b"apple"


@pytest.mark.asyncio
async def test_pooled_ranking_has_no_local_candidate_cap_or_hidden_rows(tmp_path):
    provider = Provider()
    a = View(tmp_path, "a", provider, private=False)
    b = View(tmp_path, "b", provider)
    for vault in (a, b):
        vault.write("00-semantic.md", "semantic x y")
        vault.write("01-semantic.md", "semantic x y")
        vault.write("02-keywords.md", "keyword_only apple apple apple apple")
        vault.write("03-keywords.md", "keyword_only apple apple apple apple")
    a.write("winner.md", "balanced apple x y")
    a.index()
    b.index()
    baseline = await find([b, a], top_k=1)
    assert [(hit["vault"], hit["path"]) for hit in baseline["hits"]] == [("a", "winner.md")]
    assert not baseline.get("partial")
    assert provider.queries == 1

    a.write("private/denied.md", "apple apple apple apple apple")
    a.index(incremental=True)
    assert await find([a, b], top_k=1) == baseline

    semantic = await find([b, a], mode="semantic", top_k=2)
    assert [(hit["vault"], hit["path"]) for hit in semantic["hits"]] == [
        ("a", "00-semantic.md"), ("a", "01-semantic.md"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("long_size", [30, 100])
async def test_bm25_length_normalization_and_unclamped_order(tmp_path, long_size):
    provider = Provider()
    view = View(tmp_path, "a", provider)
    view.write("z-short.md", "apple " + "x " * 9)
    view.write("a-long.md", "apple apple " + "x " * (long_size - 2))
    view.index()
    result = await find([view])
    assert [hit["path"] for hit in result["hits"]] == ["z-short.md", "a-long.md"]
    assert [hit["score"] for hit in result["hits"]] == [100, 100]
    provider.query = [0, 0]
    assert (await find([view]))["code"] == "EMBEDDING_ERROR"


@pytest.mark.asyncio
async def test_current_coverage_is_reader_scoped_and_records_empty_files(tmp_path):
    provider = Provider()
    a = View(tmp_path, "a", provider, private=False)
    a.write("search.md", "apple #old")
    a.write("empty.md", "---\ntitle: empty\n---\n")
    a.index()
    a.write("private/unindexed.md", "apple apple apple")
    assert not (await find([a])).get("partial")
    a.private = True
    assert (await find([a]))["partial"]
    a.write("private/unindexed.md", "apple underflows")
    a.index(incremental=True)
    with generations.shared_generation_reader(a.config.db_path, provider) as (table, _, coverage):
        assert table.count_rows() == 1
        assert coverage["files"]["empty.md"][1] == 0
        assert coverage["pending"] == ["private/unindexed.md"]
    a.private = False
    assert not (await find([a])).get("partial")
    a.write("search.md", "apple #new")
    assert not (await find([a], tags=["old"])).get("partial")
    pending = await find([a], tags=["new"])
    assert pending["partial"] and pending["hits"] == []
    assert [hit["path"] for hit in (await find([a], mode="exact", tags=["new"]))["hits"]] == ["search.md"]


def test_index_diagnostics_uses_shared_exclusions_and_generation_coverage(tmp_path, monkeypatch):
    provider = Provider()
    view = View(tmp_path, "diagnostics", provider)
    view.config.excluded_dirs = ["skip-shared"]
    monkeypatch.setattr(paths, "_extra_excluded", frozenset({"skip-single-vault"}))
    view.write("skip-shared/excluded.md", "apple excluded")
    view.write("skip-single-vault/included.md", "apple included")
    view.write("empty.md", "---\ntitle: empty\n---\n")
    view.index()

    def status():
        return indexer.get_shared_index_status(view.config, provider)

    assert status() == {"search": "ready", "files": 2, "chunks": 1, "pending": 0, "degraded": False}

    view.write("empty.md", "---\ntitle: changed\n---\n")
    view.write("fresh.md", "apple fresh")
    view.write("invalid.md", "apple underflows")
    view.index(incremental=True, single_file="invalid.md")
    assert status() == {"search": "ready", "files": 2, "chunks": 1, "pending": 3, "degraded": False}

    (view.root / "skip-single-vault/included.md").unlink()
    assert status()["pending"] == 4
    view.index(incremental=True)
    assert status() == {"search": "ready", "files": 2, "chunks": 1, "pending": 1, "degraded": False}


@pytest.mark.asyncio
async def test_failed_subtree_retains_rows_and_marks_only_eligible_readers(tmp_path, monkeypatch):
    provider = Provider()
    a = View(tmp_path, "a", provider, private=False)
    a.write("private/locked.md", "apple private")
    a.write("public.md", "apple public")
    scandir = os.scandir
    locked = True

    def scan(path):
        if locked and isinstance(path, (str, Path)) and Path(path) == a.root / "private":
            raise PermissionError("simulated unreadable private subtree")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", scan)
    a.index()
    assert not (await find([a])).get("partial")
    a.private = True
    assert (await find([a]))["partial"]
    locked = False
    a.index(incremental=True)
    assert not (await find([a])).get("partial")
    locked = True
    a.write("public.md", "apple current")
    a.index(incremental=True)
    with generations.shared_generation_reader(a.config.db_path, provider) as (table, _, coverage):
        assert table.count_rows() == 2
        assert coverage["uncertain_prefixes"] == ["private"]
    assert indexer.get_shared_index_status(a.config, provider)["pending"] == 1
    for mode in ("exact", "hybrid"):
        visible = await find([a], mode=mode)
        assert visible["partial"] and [hit["path"] for hit in visible["hits"]] == ["public.md"]
        a.private = False
        assert not (await find([a], mode=mode)).get("partial")
        a.private = True
    a.write("public.md", "apple ahead of the index")
    assert indexer.get_shared_index_status(a.config, provider)["pending"] == 2
    locked = False
    assert (await find([a]))["partial"]
    assert indexer.get_shared_index_status(a.config, provider)["pending"] == 2
    a.index(incremental=True)
    assert not (await find([a])).get("partial")
    assert indexer.get_shared_index_status(a.config, provider)["pending"] == 0


@pytest.mark.asyncio
async def test_exact_counts_all_lines_and_disabled_and_offline_coverage(tmp_path):
    provider = Provider()
    a = View(tmp_path, "a", provider, budget=512)
    b = View(tmp_path, "b", provider, enabled=False, budget=512)
    a.write("Notes/older.md", "apple #yes\n" * 21)
    b.write("Notes/winner.md", "apple #yes\n" * 25)
    b.write("Elsewhere.md", "apple #yes\n" * 30)
    a.index()
    result = await find([a, b], mode="exact", folder="Notes", tags=["yes"], top_k=1)
    assert fits(result, 512)
    assert result["truncated"] and not result.get("partial")
    assert [(hit["vault"], hit["path"], hit["matching_lines"]) for hit in result["hits"]] == [
        ("b", "Notes/winner.md", 25),
    ]
    assert provider.queries == 0
    ranked = await find([a, b], top_k=1)
    assert ranked["partial"] and ranked["unavailable"] == [{"vault": "b", "reason": "disabled"}]
    assert (await find([b]))["code"] == "SEARCH_UNAVAILABLE"
    assert provider.queries == 1
    b.available = False
    assert (await find([a, b], mode="exact"))["unavailable"] == [{"vault": "b", "reason": "offline"}]
    assert (await find([b], mode="exact"))["code"] == "SEARCH_UNAVAILABLE"
    assert (await find([a], mode="exact", query="absent"))["hits"] == []
    a.budget = 12000
    full = await find([a], mode="exact")
    hit = full["hits"][0]
    match = hit["matches"][0]
    assert full["vault"] == "a" and "vault" not in hit
    assert match == {"line": 1, "preview": "apple #yes"}
    assert "revision" not in hit and "start_byte" not in match


@pytest.mark.asyncio
@pytest.mark.parametrize("denied", [True, False])
async def test_hybrid_verifies_visible_inputs_across_publication(tmp_path, monkeypatch, denied):
    provider = Provider()
    a = View(tmp_path, "a", provider, private=False)
    a.write("readable.md", "apple public")
    a.write("private/hidden.md", "different private")
    a.index()
    before = await find([a])
    original = search_query._rank_vault
    published = False

    def publish(ctx, *args, **kwargs):
        nonlocal published
        result = original(ctx, *args, **kwargs)
        if not published:
            published = True
            path = "private/hidden.md" if denied else "readable.md"
            a.write(path, "apple fresh content")
            a.index(incremental=True)
        return result

    monkeypatch.setattr(search_query, "_rank_vault", publish)
    result = await find([a])
    if denied:
        assert result == before
    else:
        assert result["code"] == "INCOMPLETE_SEARCH"


@pytest.mark.asyncio
async def test_stalled_vault_leaves_healthy_vault_and_publication_available(tmp_path, monkeypatch):
    provider = Provider()
    a, b = [View(tmp_path, name, provider) for name in ("a", "b")]
    for view in (a, b):
        view.write("note.md", "apple old")
        view.index()
    started, release = threading.Event(), threading.Event()
    original = search_query._rank_vault

    def hold(ctx, cancelled, *args, **kwargs):
        if ctx.vault == "b" and not release.is_set():
            with generations.shared_generation_reader(ctx.config.db_path, ctx.provider):
                started.set()
                assert release.wait(10)
        return original(ctx, cancelled, *args, **kwargs)

    monkeypatch.setattr(search_query, "_rank_vault", hold)
    task = asyncio.create_task(find([a, b]))
    try:
        assert await asyncio.to_thread(started.wait, 8)
        a.write("note.md", "apple updated")
        await asyncio.wait_for(asyncio.to_thread(a.index, incremental=True), 8)
        fresh = await asyncio.wait_for(find([a]), 8)
        assert fresh["hits"][0]["snippet"] == "apple updated"
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    completed = await asyncio.wait_for(find([b]), 8)
    assert completed["hits"][0]["snippet"] == "apple old"



@pytest.mark.asyncio
async def test_close_drains_cancelled_search_and_prevents_lease_reopening(tmp_path, monkeypatch):
    provider = Provider()
    view = View(tmp_path, "drain", provider)
    view.write("note.md", "apple")
    view.index()
    root = view.config.vault_path
    entered, release, exited = threading.Event(), threading.Event(), threading.Event()
    reader = pooled.shared_generation_reader

    @contextmanager
    def hold(*args):
        try:
            with reader(*args) as generation:
                entered.set()
                assert release.wait(10)
                yield generation
        finally:
            exited.set()

    monkeypatch.setattr(pooled, "shared_generation_reader", hold)
    search_task = asyncio.create_task(find([view]))
    closing = None
    try:
        assert await asyncio.to_thread(entered.wait, 8)
        search_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await search_task

        shutting_down = threading.Event()
        executor = search_query._workers[root]
        shutdown = executor.shutdown

        def observed_shutdown(*args, **kwargs):
            shutting_down.set()
            return shutdown(*args, **kwargs)

        monkeypatch.setattr(executor, "shutdown", observed_shutdown)
        view.runtime.ready = False
        closing = asyncio.create_task(asyncio.to_thread(search_query.drain_search, root))
        assert await asyncio.to_thread(shutting_down.wait, 8)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(closing), 0.05)
        assert not exited.is_set()
        assert (await asyncio.wait_for(find([view]), 8))["code"] == "SEARCH_UNAVAILABLE"
    finally:
        release.set()
        if closing is not None:
            await asyncio.wait_for(closing, 8)
        if not search_task.done():
            search_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await search_task

    assert exited.is_set()
    assert (await asyncio.wait_for(find([view]), 8))["code"] == "SEARCH_UNAVAILABLE"
    assert root not in search_query._workers

    reopened = View(tmp_path, "drain", provider)
    assert (await asyncio.wait_for(find([reopened]), 8))["hits"][0]["snippet"] == "apple"
    reopened.runtime.ready = False
    await asyncio.to_thread(search_query.drain_search, root)
