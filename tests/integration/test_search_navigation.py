"""Search responses and compatibility are checked across the converted MCP boundary."""

import asyncio
import json
import sys
import threading
from datetime import date

import pytest
from fastmcp import Client

from some_vault_some_mcp import cli
from some_vault_some_mcp.search import generations
from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.core import embeddings, indexer, watcher
from some_vault_some_mcp.core.embeddings import MockProvider
from some_vault_some_mcp.vault.paths import configure_excluded_dirs
from some_vault_some_mcp.server import IndexGate, build_server


@pytest.fixture
def settings(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    return vault, VaultMcpConfig(vault_path=str(vault), db_path=str(tmp_path / "db"))


async def _search(client, mode, query="needle", budget=12288, **kwargs):
    result = await client.call_tool_mcp("search", dict(mode=mode, query=query, **kwargs))
    assert result.structured_content is None
    assert len(result.model_dump_json(by_alias=True, exclude_none=True).encode()) <= budget
    data = json.loads(result.content[0].text)
    assert result.is_error == (data.get("kind") == "error")
    if "hits" in data:
        assert "vault" not in data and "unavailable" not in data
        assert all("vault" not in hit for hit in data["hits"])
    return data


def _locators(data):
    out = []
    for hit in data["hits"]:
        if "matches" in hit:
            for match in hit["matches"]:
                if "start_byte" in match:
                    out.append({"path": hit["path"], "revision": hit["revision"], "start_byte": match["start_byte"]})
        elif "start_byte" in hit:
            out.append({"path": hit["path"], "revision": hit["revision"], "start_byte": hit["start_byte"]})
    return out


async def _open(client, loc):
    start = loc["start_byte"]
    result = await client.call_tool_mcp("get_note", dict(
        path=loc["path"], start_byte=start, expected_revision=loc["revision"]))
    page = json.loads(result.content[0].text)
    assert page["revision"] == loc["revision"]
    assert page["range"]["start_byte"] == start
    return page["content"].encode()


async def test_exact_search_folder_no_prefix_collision(settings):
    vault, config = settings
    for folder in ("notes", "notes-archive"):
        (vault / folder).mkdir()
        (vault / folder / "a.md").write_text("hello world", encoding="utf-8")
    async with Client(build_server(config, None)) as client:
        data = await _search(client, "exact", "hello", folder="notes")
        assert [hit["path"] for hit in data["hits"]] == ["notes/a.md"]


async def test_exact_unicode_caps_and_long_line(settings):
    vault, config = settings
    config.max_read_response_bytes = 1024
    note = vault / "note.md"
    note.write_bytes("  Straße\r\nİHIT\r\n".encode())
    async with Client(build_server(config, None, IndexGate())) as client:
        data = await _search(client, "exact", "hit", 1024)
        assert not _locators(data)
        assert data["hits"][0]["matches"] == [{"line": 2, "preview": "İHIT"}]
        assert not _locators(await _search(client, "exact", "strasse", 1024))
        lookup = await client.call_tool_mcp("find_in_note", {"path": "note.md", "query": "strasse"})
        assert json.loads(lookup.content[0].text)["matches"]
        note.write_bytes(b"x" * 400_000 + b"needle")
        data = await _search(client, "exact", budget=1024)
        match = data["hits"][0]["matches"][0]
        assert "needle" in match["preview"] and match["clipped"] and "truncated" not in data
        loc, = _locators(data)
        assert loc["start_byte"] == 400_000
        assert await _open(client, loc) == b"needle"
        note.write_bytes(b"needle\n" * 21)
        data = await _search(client, "exact", budget=1024)
        assert "truncated" not in data and data["hits"][0]["matching_lines"] == 21
        (vault / "b.md").write_bytes(b"needle")
        note.write_bytes(b"needle")
        data = await _search(client, "exact", top_k=1, budget=1024)
        assert data["truncated"] and len(data["hits"]) == 1


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
async def test_live_ranked_anchors_and_reused_database(settings, tmp_path, mode):
    vault, config = settings
    provider = MockProvider()
    folder = vault / "notes"
    folder.mkdir()
    note = folder / "live.md"
    raw = ("# A\r\n<b>needle</b>\r\n~~~\r\n# code\r\n~~~\r\n# B\r\nneedle\r\n" +
           " ".join(["repeat😀"] * 650)).encode()
    note.write_bytes(raw)
    indexer.full_index(str(vault), config.db_path, provider)
    config.max_read_response_bytes = 4096
    async with Client(build_server(config, provider)) as client:
        data = await _search(client, mode, budget=4096)
        assert len(data["hits"]) >= 3
        anchors = _locators(data)
        assert anchors
        for loc in anchors:
            opened = await _open(client, loc)
            assert raw[loc["start_byte"]:].startswith(opened)
        configure_excluded_dirs(["notes"])
        assert (await _search(client, mode))["hits"] == []
        configure_excluded_dirs([])
        note.write_bytes(b"new needle")
        assert (await _search(client, mode))["hits"] == []
        indexer.incremental_index(str(vault), config.db_path, provider, single_file="notes/live.md")
        short = await _search(client, mode)
        assert short["hits"] and not _locators(short)
        note.write_bytes(b"needle\xff")
        indexer.incremental_index(str(vault), config.db_path, provider)
        assert not _locators(await _search(client, mode))
    other = tmp_path / "other"
    (other / "notes").mkdir(parents=True)
    (other / "notes/live.md").write_bytes(b"other")
    config.vault_path = str(other)
    async with Client(build_server(config, provider)) as client:
        assert (await _search(client, mode))["hits"] == []


async def test_legacy_active_during_failed_migration_and_previous_fallback(settings, monkeypatch):
    vault, config = settings
    provider = MockProvider()
    note = vault / "note.md"
    note.write_bytes(b"needle in old schema")
    db = config.db_path
    indexer.full_index(str(vault), db, provider)
    connection, active, name, _ = generations.resolve_active_table(db)
    old = active.to_arrow().drop(["source_start_byte", "source_end_byte", "section_id"])
    connection.create_table(name, data=old, mode="overwrite")
    assert generations.check_and_maybe_migrate(connection, db)
    assert generations._read_manifest(db)["previous"] is None
    gate = IndexGate()
    entered, resume = threading.Event(), threading.Event()

    def pause(*args):
        entered.set()
        assert resume.wait(timeout=15)
        raise RuntimeError("injected migration failure")

    async def check(client):
        for mode in ("semantic", "hybrid"):
            data = await _search(client, mode)
            assert "needle in old schema" in data["hits"][0]["snippet"] and not _locators(data)

    async with Client(build_server(config, provider, gate)) as client:
        with monkeypatch.context() as patch:
            patch.setattr(indexer, "_validate_candidate", pause)
            task = asyncio.create_task(asyncio.to_thread(indexer.full_index, str(vault), db, provider))
            try:
                assert await asyncio.to_thread(entered.wait, 10)
                await check(client)
                result = await client.call_tool_mcp("vault_reindex", {})
                assert json.loads(result.content[0].text)["code"] == "INDEX_BUSY"
            finally:
                resume.set()
                with pytest.raises(RuntimeError, match="injected"):
                    await task
        gate.set_failed("migration failed")
        await check(client)
        indexer.full_index(str(vault), db, provider)
        connection.drop_table(generations._read_manifest(db)["active"])
        await check(client)
        note.write_bytes(b"changed")
        for mode in ("semantic", "hybrid"):
            assert (await _search(client, mode))["hits"] == []


async def test_missing_or_changed_identity_requires_fresh_vectors(settings, monkeypatch):
    vault, config = settings
    (vault / "live.md").write_bytes(b"needle")
    provider = MockProvider()
    db = config.db_path
    indexer.full_index(str(vault), db, provider)
    for changed in ("missing", "other-model"):
        if changed == "missing":
            manifest = generations._read_manifest(db)
            del manifest["embeddings"]
            generations._publish_manifest(db, manifest)
        else:
            provider.model = changed
        with monkeypatch.context() as patch:
            patch.setattr(provider, "embed_query", lambda *_: pytest.fail("incompatible vectors"))
            async with Client(build_server(config, provider)) as client:
                for mode in ("semantic", "hybrid"):
                    assert (await _search(client, mode))["code"] == "SEARCH_UNAVAILABLE"
                assert (await _search(client, "exact"))["hits"][0]["path"] == "live.md"
        result = indexer.incremental_index(str(vault), db, provider, single_file="unrelated.md")
        assert result["files_indexed"] == 1
        assert generations.has_compatible_index(db, provider)
    generations._get_db(db).drop_table(generations._read_manifest(db)["active"])
    assert not generations.has_compatible_index(db, provider)


async def test_cli_navigation_only_skips_setup_and_exposes_only_readers(settings, monkeypatch):
    vault, config = settings
    (vault / "note.md").write_bytes(b"needle")
    (vault / f"{date.today()}.md").write_bytes(b"today")
    monkeypatch.setenv("VAULT_PATH", config.vault_path)
    monkeypatch.setenv("LANCE_DB_PATH", config.db_path)
    monkeypatch.setenv("VAULT_ENABLE_NOTE_EDITING", "true")
    monkeypatch.setenv("EMBEDDING_PROVIDER", "ollama")

    def forbidden(*args, **kwargs):
        pytest.fail("navigation-only startup touched index, recovery or provider")

    for module, name in ((embeddings, "get_provider"), (generations, "_get_db"),
                         (generations, "cleanup_inactive_generations"), (watcher, "start_watcher"),
                         (cli, "_wait_for_ollama")):
        monkeypatch.setattr(module, name, forbidden)
    monkeypatch.setattr("some_vault_some_mcp.tools.split.recover_note_splits", forbidden)
    async def inspect(server):
        async with Client(server) as client:
            assert {tool.name for tool in await client.list_tools()} == {
                "get_note", "get_daily_note", "find_in_note", "get_note_outline", "get_note_section"}
            for name, args, expected in (("get_note", {"path": "note.md"}, "needle"),
                                         ("get_daily_note", {}, "today"),
                                         ("find_in_note", {"path": "note.md", "query": "needle"}, "needle")):
                result = await client.call_tool_mcp(name, args)
                assert expected in result.content[0].text
            for uri, expected in (("obsidian://daily", "today"), ("obsidian://note/note.md", "needle")):
                assert expected in (await client.read_resource_mcp(uri)).contents[0].text

    monkeypatch.setattr(cli, "_run_transport", lambda cfg, server: asyncio.run(inspect(server)))
    monkeypatch.setattr(sys, "argv", ["some-vault-some-mcp", "serve", "--navigation-only"])
    await asyncio.to_thread(cli.main)
    sys.argv.append("--reindex-force")
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2


async def test_minimum_budget_disabled_advice_and_line_cap(settings):
    vault, config = settings
    provider = MockProvider()
    note = vault / "sample.md"
    note.write_text("# " + "😄" * 500 + "\n" + "\\" * 800 + "needle" + '"' * 400, encoding="utf8")
    config.max_read_response_bytes = 512
    config.disabled_tools = {"find_in_note", "get_note"}
    indexer.full_index(str(vault), config.db_path, provider)
    async with Client(build_server(config, provider)) as client:
        for mode in ("exact", "semantic", "hybrid"):
            data = await _search(client, mode, budget=512)
            assert data["hits"][0]["path"] == "sample.md"
            assert not _locators(data) and "find_in_note" not in str(data) and "get_note" not in str(data)
            if mode == "exact":
                match = data["hits"][0]["matches"][0]
                assert match["line"] == 2 and "needle" in match["preview"] and match["clipped"]
        for invalid in (0, -1, 101):
            result = await client.call_tool_mcp("search", dict(query="needle", mode="exact", top_k=invalid))
            assert result.is_error and "top_k" in result.content[0].text
            assert len(result.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 512
    config.max_read_response_bytes = 12288
    config.disabled_tools.clear()
    note.write_bytes(b"needle\n" * 21)
    async with Client(build_server(config, provider)) as client:
        data = await _search(client, "exact")
        assert len(data["hits"][0]["matches"]) == 20 and not _locators(data)
        assert "truncated" not in data and data["hits"][0]["matching_lines"] == 21


def test_embedding_configuration_does_not_copy_credentials(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "example-secret")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://user:example-secret@example.invalid")
    identity = embeddings.embedding_identity(embeddings.OpenAIProvider())
    assert "example-secret" not in json.dumps(identity)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://other.invalid")
    assert identity != embeddings.embedding_identity(embeddings.OpenAIProvider())
    provider = embeddings.OllamaProvider()
    original = embeddings.embedding_identity(provider)
    provider.query_prefix = ""
    assert original != embeddings.embedding_identity(provider)


@pytest.mark.parametrize("changed", [False, True])
def test_startup_locks_watcher_only_after_selecting_index_mode(settings, monkeypatch, changed):
    vault, config = settings
    note = vault / "a.md"
    note.write_text("sample")
    provider = MockProvider()
    prior = MockProvider()
    if changed:
        prior.model = "other"
    indexer.full_index(str(vault), config.db_path, prior)
    handler = watcher._VaultEventHandler(str(vault), config.db_path, provider, buffering=True)
    handler._on_event(str(note))
    monkeypatch.setattr(watcher, "get_watcher", lambda db: handler)
    begin = handler.begin_buffering

    def check_lock():
        assert not handler._lock.locked()
        begin()

    monkeypatch.setattr(handler, "begin_buffering", check_lock)
    indexer.incremental_index(str(vault), config.db_path, provider, startup=True)
    assert not handler._lock.locked()
    assert not handler.is_buffering and handler.journal_size == 0
    assert generations.has_compatible_index(config.db_path, provider)


async def test_partial_exact_search_warns_without_disclosing_rejected_paths(settings):
    vault, config = settings
    config.max_read_response_bytes = 512
    config.max_source_bytes = 3000
    (vault / "oversize.md").write_bytes(b"x" * 3000 + b"needle")
    (vault / "invalid.md").write_bytes(b"\xffneedle")
    async with Client(build_server(config, None, IndexGate())) as client:
        for hit in (False, True):
            if hit:
                (vault / "ok.md").write_text("needle")
            data = await _search(client, "exact", budget=512)
            assert data["partial"]
            assert "oversize.md" not in str(data) and "invalid.md" not in str(data)
            assert [row["path"] for row in data["hits"]] == (["ok.md"] if hit else [])


@pytest.mark.parametrize(("mode", "budget"), [("legacy", 512), ("auto", 632)])
async def test_small_budget_prioritizes_hit_and_omits_unusable_line_locator(settings, mode, budget):
    vault, config = settings
    config.max_read_response_bytes = budget
    note = vault / "long-line-navigation-test-with-a-long-filename.md"
    async with Client(build_server(config, None, IndexGate()), mode=mode) as client:
        query = "😃" * 64
        note.write_text(query + "word", encoding="utf8")
        data = await _search(client, "exact", query, budget)
        assert data["hits"][0]["path"] == "long-line-navigation-test-with-a-long-filename.md" and "😃" in data["hits"][0]["matches"][0]["preview"]
        note.write_bytes(b"x" * 400_000 + b"needle")
        loc, = _locators(await _search(client, "exact", budget=budget))
        assert loc["start_byte"] == 400_000
        assert await _open(client, loc) == b"needle"


async def test_ranked_search_warns_when_stale_candidates_hide_live_results(settings):
    vault, config = settings
    provider = MockProvider()
    for i in range(5):
        (vault / f"note{i}.md").write_text("needle")
    indexer.full_index(str(vault), config.db_path, provider)
    async with Client(build_server(config, provider)) as client:
        initial = await _search(client, "semantic", top_k=5)
        ranked = [hit["path"] for hit in initial["hits"]]
        assert ranked == [f"note{i}.md" for i in range(5)]
    for path in ranked[:4]:
        (vault / path).unlink()
    config.max_read_response_bytes = 512
    async with Client(build_server(config, provider)) as client:
        for mode in ("semantic", "hybrid"):
            data = await _search(client, mode, top_k=1, budget=512)
            assert data["partial"]
            assert all(path not in str(data) for path in ranked[:4])
            data = await _search(client, mode, top_k=2, budget=512)
            assert data["hits"][0]["path"] == ranked[-1]


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
async def test_index_identity_changes_during_query(settings, monkeypatch, mode):
    vault, config = settings
    (vault / "a.md").write_text("needle")
    provider, other = MockProvider(), MockProvider()
    other.model = "changed"
    indexer.full_index(str(vault), config.db_path, provider)
    embed = provider.embed_query

    def publish_during_query(query):
        indexer.full_index(str(vault), config.db_path, other)
        return embed(query)

    monkeypatch.setattr(provider, "embed_query", publish_during_query)
    async with Client(build_server(config, provider)) as client:
        assert (await _search(client, mode))["code"] == "SEARCH_UNAVAILABLE"
