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
    async with legacy(root) as client:
        (root / "Open.md").write_text("public")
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
