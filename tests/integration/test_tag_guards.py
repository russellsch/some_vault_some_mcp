"""Regression checks for opt-in privacy at existing tool boundaries."""

import json
from types import SimpleNamespace
from contextlib import closing

from some_vault_some_mcp.vault.ownership import RootLock

import pytest
from fastmcp import Client

from some_vault_some_mcp import cli, server
from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.core import embeddings, indexer, watcher
from some_vault_some_mcp.core.note_source import wire_revision
from some_vault_some_mcp.mcp.server import build_shared_server
from tests.integration.test_shared_search import Provider
from tests.integration.test_shared_server import call, setup
from tests.integration.test_tag_server import PRIVATE, single_vault, refuse


async def check_edits(client, note):
    original = b"# A\nx\n# B\nx\n"
    reordered = b"# B\nx\n# A\nx\n"
    note.write_bytes(original)
    outline = await call(client, "get_note_outline", path=note.name)
    args = dict(path=note.name, old_string="x", new_string="y", section_id=outline["sections"][-1]["section_id"])
    note.write_bytes(reordered)
    assert json.loads(await refuse(client, "edit_note", **args))["code"] == "INVALID_ARGUMENT"
    stale = await refuse(client, "edit_note", **args, expected_revision=outline["revision"])
    assert json.loads(stale)["code"] == "STALE_REVISION"
    assert json.loads(stale)["current_revision"] == wire_revision(reordered)
    assert note.read_bytes() == reordered
    await call(client, "edit_note", **args, expected_revision=wire_revision(reordered))
    assert note.read_bytes() == b"# B\nx\n# A\ny\n"
    await refuse(client, "edit_note", path=note.name, old_string="y", new_string="#private", dry_run=True)


@pytest.mark.asyncio
async def test_single_vault_section_requires_callers_revision(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    async with single_vault(root) as client:
        await check_edits(client, root / "Open.md")


@pytest.mark.asyncio
async def test_malformed_siblings_are_hidden(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    for n, value in enumerate(['!!timestamp private', '!!bool private', '!!int ""']):
        (root / f"Malformed{n}.md").write_text(f"---\ntags: {value}\n---\nhidden")
    (root / "Open.md").write_text("public")
    async with single_vault(root, provider=Provider()) as client:
        search = await client.call_tool_mcp("search", {"mode": "hybrid", "query": "public"})
        text = search.content[0].text
        assert not search.is_error and "Open.md" in text and "Malformed" not in text and "Partial" not in text
        listing = str(await call(client, "list_files"))
        assert "Open.md" in listing and "Malformed" not in listing
        for n in range(3):
            assert await refuse(client, "get_note", path=f"Malformed{n}") == await refuse(
                client, "get_note", path="Missing")


@pytest.mark.asyncio
async def test_shared_section_requires_callers_revision(setup):
    work, _, data, start = setup
    data["privacy"] = {"excluded_tags": ["private"]}
    with start() as service:
        async with Client(build_shared_server(service, "user")) as client:
            await check_edits(client, work / "Open.md")


def test_failed_upgrade_does_not_mark_old_index_ready(tmp_path, monkeypatch):
    root = tmp_path / "vault"
    root.mkdir()
    (root / "Open.md").write_text("apple")
    config = VaultMcpConfig(vault_path=str(root), db_path=str(tmp_path / "index"),
                            excluded_tags=PRIVATE, protected_tags=PRIVATE)
    provider = Provider()
    indexer.full_index(config.vault_path, config.db_path, provider)
    assert indexer.has_compatible_index(config.db_path, provider)
    assert not indexer.has_compatible_index(config.db_path, provider, shared=True)
    monkeypatch.setenv("EMBEDDING_PROVIDER", "fastembed")
    monkeypatch.setattr(embeddings, "get_provider", lambda: provider)
    monkeypatch.setattr(watcher, "start_watcher", lambda *a, **kw: None)
    gates = []
    monkeypatch.setattr(server, "build_server", lambda cfg, provider, gate: gates.append(gate))
    monkeypatch.setattr(cli, "_run_single_vault_transport", lambda *a: None)
    monkeypatch.setenv("VAULT_LOCK_DIR", str(tmp_path / "locks"))
    with closing(RootLock(root, shared=False)) as config.active.lock:
        cli._serve_single_vault(SimpleNamespace(), config)
    assert gates[0].error and not gates[0].is_ready


def test_filtered_index_uses_the_validated_location(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    root = tmp_path / "vault"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("EMBEDDING_PROVIDER", "fastembed")
    config = VaultMcpConfig(vault_path=str(root), db_path="~/index", excluded_tags=PRIVATE)
    mcp = server.build_server(config, None)
    try:
        assert mcp._local_runtime.config.db_path == str(home.resolve() / "index")
    finally:
        mcp._local_runtime.close()
    monkeypatch.setattr(embeddings, "get_provider", Provider)
    monkeypatch.setattr(watcher, "start_watcher", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_run_single_vault_transport", lambda *a: None)
    monkeypatch.setenv("VAULT_LOCK_DIR", str(tmp_path / "locks"))
    with closing(RootLock(root, shared=False)) as config.active.lock:
        cli._serve_single_vault(SimpleNamespace(), config)
    assert (home / "index").is_dir()
    assert not (root / "~").exists()


@pytest.mark.asyncio
async def test_daily_resource_falls_back_to_enabled_note_reader(tmp_path):
    from datetime import date

    root = tmp_path / "vault"
    root.mkdir()
    note = root / f"{date.today()}.md"
    note.write_text("abc " * 1500)
    async with single_vault(root, disabled_tools={"get_daily_note"}, max_read_response_bytes=1024) as client:
        resource, = await client.read_resource("obsidian://daily")
        page = json.loads(resource.text)
        second = await call(client, "get_note", path=page["resolved_path"], cursor=page["next_cursor"])
        assert second["resolved_path"] == note.name and second["content"]


def test_filtered_server_refuses_index_uri_before_open(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    index = root / "private.lance"
    config = VaultMcpConfig(vault_path=str(root), db_path=index.as_uri(), excluded_tags=PRIVATE)
    with pytest.raises(ValueError, match="local filesystem path"):
        server.build_server(config, None)
    with pytest.raises(SystemExit, match="local filesystem path"):
        cli._serve_single_vault(SimpleNamespace(), config)
    assert not index.exists()


def test_index_refuses_another_spelling_of_same_vault(tmp_path, monkeypatch):
    from pathlib import Path

    vault = tmp_path / "Vault"
    alias = tmp_path / "vault"
    vault.mkdir()
    original = Path.samefile

    def samefile(path, other):
        return path == alias and other == vault or original(path, other)

    monkeypatch.setattr(Path, "samefile", samefile)
    cfg = VaultMcpConfig(vault_path=str(vault), db_path=str(alias / "index"), excluded_tags=PRIVATE)
    with pytest.raises(ValueError, match="outside"):
        server.build_server(cfg, None)
    assert not (alias / "index").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("final_read", [False, True])
async def test_recheck_discovery_after_tag_change(tmp_path, monkeypatch, final_read):
    from some_vault_some_mcp.vault.view import VaultView

    root = tmp_path / "vault"
    root.mkdir()
    (root / "Open.md").write_text("[[Changed]]")
    changed = root / "Changed.md"
    paths = VaultView.paths

    def retag(view, *args, **kwargs):
        for rel in paths(view, *args, **kwargs):
            if rel == changed.name:
                changed.write_text("#private [[End]]")
            yield rel

    read = VaultView.read

    def retag_before_read(view, rel):
        if rel == changed.name:
            changed.write_text("#private [[End]]")
        return read(view, rel)

    if final_read:
        monkeypatch.setattr(VaultView, "read", retag_before_read)
    else:
        monkeypatch.setattr(VaultView, "paths", retag)
    async with single_vault(root) as client:
        changed.write_text("public")
        listing = await call(client, "list_files")
        assert len(listing["files"]) == 1 and listing["files"][0]["path"] == "Open.md"
        changed.write_text("public")
        assert (await call(client, "get_tags"))["total"] == 0
        changed.write_text("public")
        graph = await call(client, "get_outlinks", path="Open")
        assert graph["broken"][0]["target"] == "Changed"
        changed.write_text("public")
        assert "NOT_FOUND" in await refuse(client, "get_outlinks", path="Changed")
        (root / "End.md").write_text("public")
        changed.write_text("[[End]]")
        traversal = await call(client, "get_graph_neighbors", path="Open", depth=2)
        assert traversal["results"] == []


@pytest.mark.asyncio
async def test_filtered_canvas_read_returns_full_canvas(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    detail = "a" * 100 + "tail"
    node = dict(id="n", type="text", text=detail, x=0, y=0, width=100, height=100)
    (root / "Board.canvas").write_text(json.dumps(dict(nodes=[node], edges=[])))
    async with single_vault(root) as client:
        result = await client.call_tool_mcp("read_canvas", {"path": "Board"})
        assert not result.is_error
        assert json.loads(result.content[0].text)["canvas"]["nodes"] == [node]
        assert (await call(client, "read_canvas", path="Board", node_id="n"))["node"]["text"] == detail


def test_missing_scan_entries_do_not_change_filtered_search_coverage(setup, monkeypatch):
    import threading
    from some_vault_some_mcp import shared_search
    from some_vault_some_mcp.vault.runtime import Runtime
    from some_vault_some_mcp.vault.view import VaultView

    root, _, data, start = setup
    data["privacy"] = {"excluded_tags": ["private"]}
    scan = indexer.VaultScan(skipped={"Gone.md", "Inbox.md"}, uncertain_prefixes={"Folder"})
    monkeypatch.setattr(shared_search, "_scan_vault_complete", lambda *a, **kw: scan)
    filters = shared_search._Filters("", frozenset())
    config = VaultMcpConfig(vault_path=str(root), excluded_tags=PRIVATE, protected_tags=PRIVATE)
    local = Runtime(None, "local", config, None, True)
    try:
        with start() as service:
            for runtime in (local, service.runtimes["work"]):
                view = VaultView(runtime, "user", {})
                _, uncertain, skipped = filters.inventory(view, threading.Event())
                assert skipped == {"Inbox.md"}
                assert uncertain == {"Folder"}
    finally:
        local.close()
