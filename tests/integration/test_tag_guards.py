"""Regression checks for opt-in privacy at existing tool boundaries."""

import json
from types import SimpleNamespace

import pytest
from fastmcp import Client

from some_vault_some_mcp import cli, server
from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.core import embeddings, indexer, watcher
from some_vault_some_mcp.core.note_source import revision
from some_vault_some_mcp.shared_server import build_shared_server
from tests.integration.test_shared_search import Provider
from tests.integration.test_shared_server import call, setup
from tests.integration.test_tag_server import PRIVATE, legacy, refuse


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
    assert note.read_bytes() == reordered
    await call(client, "edit_note", **args, expected_revision=revision(reordered))
    assert note.read_bytes() == b"# B\nx\n# A\ny\n"
    await refuse(client, "edit_note", path=note.name, old_string="y", new_string="#private", dry_run=True)


@pytest.mark.asyncio
async def test_legacy_section_requires_callers_revision(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    async with legacy(root) as client:
        await check_edits(client, root / "Open.md")


@pytest.mark.asyncio
async def test_malformed_siblings_are_hidden(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    for n, value in enumerate(['!!timestamp private', '!!bool private', '!!int ""']):
        (root / f"Malformed{n}.md").write_text(f"---\ntags: {value}\n---\nhidden")
    (root / "Open.md").write_text("public")
    async with legacy(root, provider=Provider()) as client:
        search = await client.call_tool_mcp("search", {"mode": "hybrid", "query": "public"})
        text = search.content[0].text
        assert not search.is_error and "Open.md" in text and "Malformed" not in text and "Partial" not in text
        listing = str(await call(client, "list_notes"))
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
    monkeypatch.setattr(cli, "_run_legacy_transport", lambda *a: None)
    cli._serve_legacy(SimpleNamespace(), config)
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
        assert mcp._filtered_runtime.config.db_path == str(home.resolve() / "index")
    finally:
        mcp._filtered_runtime.close()
    monkeypatch.setattr(embeddings, "get_provider", Provider)
    monkeypatch.setattr(watcher, "start_watcher", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_run_legacy_transport", lambda *a: None)
    cli._serve_legacy(SimpleNamespace(), config)
    assert (home / "index").is_dir()
    assert not (root / "~").exists()


@pytest.mark.asyncio
async def test_daily_resource_falls_back_to_enabled_note_reader(tmp_path):
    from datetime import date

    root = tmp_path / "vault"
    root.mkdir()
    note = root / f"{date.today()}.md"
    note.write_text("abc " * 1500)
    async with legacy(root, disabled_tools={"get_daily_note"}, max_read_response_bytes=1024) as client:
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
        cli._serve_legacy(SimpleNamespace(), config)
    assert not index.exists()
