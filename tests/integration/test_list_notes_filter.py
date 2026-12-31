"""Exercise list_files with live and indexed filters."""

from contextlib import ExitStack
from pathlib import Path

import pytest
from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.core.embeddings import MockProvider
from some_vault_some_mcp.core.indexer import full_index
from some_vault_some_mcp.server import IndexGate, build_server
from some_vault_some_mcp.mcp.server import build_shared_server
from tests.integration.test_file_discovery import listing
from tests.integration.test_shared_server import setup

FIXTURES = Path(__file__).parent.parent / "fixtures" / "vault"


async def test_indexed_fixture_filters(tmp_path):
    config = VaultMcpConfig(vault_path=str(FIXTURES), db_path=str(tmp_path / "db.lance"))
    full_index(config.vault_path, config.db_path, MockProvider())
    async with Client(build_server(config, None)) as client:
        await check_pages(client, ["linked-note.md", "simple.md"], tags=["reference"])
        await check_pages(client, ["projects/alpha/deep-note.md", "simple.md"], projects=["testproject"])
        await check_pages(client, ["projects/alpha/deep-note.md"], status="draft")
        await check_pages(client, ["simple.md"], area="Testing")
        await check_pages(client, [], tags=["nonexistent-tag-xyz"])


async def test_index_candidates_intersect_vault_walk_before_paging(tmp_path, monkeypatch):
    """Poisoned DB paths cannot escape the vault or consume a result slot."""
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "a.md").write_text("---\ntags: [picked]\n---\nA", encoding="utf-8")
    (vault / "b.md").write_text("---\ntags: [picked]\n---\nB", encoding="utf-8")
    (vault / ".hidden").mkdir()
    (vault / ".hidden" / "secret.md").write_text("secret", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("outside", encoding="utf-8")
    (vault / "escape.md").symlink_to(outside)

    poisoned = [
        "../outside.md", "/absolute-inside-vault.md", "C:\\windows.md", "\\\\server\\share.md",
        ".hidden/secret.md", "missing.md", "escape.md", 42, None, "b.md", "a.md", "b.md",
    ]
    monkeypatch.setattr("some_vault_some_mcp.tools.read._list_from_index", lambda *args, **kwargs: poisoned)

    cfg = VaultMcpConfig(vault_path=str(vault), db_path=str(tmp_path / "db"))
    async with Client(build_server(cfg, None)) as client:
        await check_pages(client, ["a.md", "b.md"], tags=["picked"])


async def check_pages(client, expected, **filters):
    for index, path in enumerate(expected or [None]):
        page = await listing(client, limit=1, **filters)
        assert "files" in page, page
        assert "total" not in page
        assert [(f["path"], f["type"]) for f in page["files"]] == ([(path, "markdown")] if path else [])
        if index + 1 < len(expected):
            assert page["next_cursor"]
            filters["cursor"] = page["next_cursor"]
        else:
            assert page["next_cursor"] is None


@pytest.mark.parametrize("mode", ["indexed", "tag-filtered", "shared"])
@pytest.mark.parametrize("variant", ["plain", "inline", "combined"])
async def test_client_filters(tmp_path, setup, mode, variant):
    root = tmp_path / "notes"
    root.mkdir()
    note = "---\ntags: [Art]\narea: Work\nstatus: Draft\nprojects: [demo]\n---\nbody"
    (root / "a.md").write_text(note)
    (root / "c.md").write_text(note.replace("Art", "art"))
    unrelated = "---\ntags: [smart]\narea: Homework\nprojects: [demonstration]\n---\nbody"
    (root / "b.md").write_text(unrelated + (" #art" if variant == "inline" else ""))
    if variant == "combined":
        (root / "d.md").write_text(note.replace("demo", "other"))
    for folder in ("team", "teamwork"):
        (root / folder).mkdir()
        (root / folder / "file.md").write_text("body")

    with ExitStack() as stack:
        if mode == "shared":
            _, _, data, start = setup
            data["vaults"]["work"]["path"] = str(root)
            service = stack.enter_context(start())
            server = build_shared_server(service, "user")
            gate = service.runtimes["work"].index.gate
        else:
            db = str(tmp_path / "db.lance")
            gate = IndexGate()
            if mode == "indexed":
                full_index(str(root), db, MockProvider())
                gate.set_ready()
            config = VaultMcpConfig(vault_path=str(root), db_path=db,
                                    excluded_tags=frozenset({"private"}) if mode == "tag-filtered" else frozenset())
            server = build_server(config, None, gate)
            stack.callback(server._local_runtime.close)
        async with Client(server) as client:
            matches = ["a.md", "c.md"]
            if variant == "combined":
                await check_pages(client, matches, tags=["art"], area="Work", status="Draft", projects=["demo"])
                return
            if variant == "inline":
                await check_pages(client, matches if mode == "indexed" else ["a.md", "b.md", "c.md"], tags=["art"])
                return
            await check_pages(client, matches, tags=["art"])
            await check_pages(client, matches, area="Work")
            await check_pages(client, matches, status="Draft")
            await check_pages(client, matches, projects=["demo"])
            await check_pages(client, [], projects=["absent"])
            await check_pages(client, ["team/file.md"], folder="team")
            folded = [] if mode == "indexed" else matches
            await check_pages(client, folded, area="work")
            await check_pages(client, folded, status="draft")
            if mode != "indexed":
                gate.set_failed("unavailable")
                await check_pages(client, matches, tags=["art"])


async def test_index_gate_only_blocks_index_filters(tmp_path):
    (tmp_path / "a.md").write_text("body")
    gate = IndexGate()
    async with Client(build_server(VaultMcpConfig(vault_path=str(tmp_path)), None, gate)) as client:
        for code in ("INDEX_BUSY", "INDEX_UNAVAILABLE"):
            if code == "INDEX_UNAVAILABLE":
                gate.set_failed("unavailable")
            assert (await listing(client, tags=["art"]))["code"] == code
            await check_pages(client, ["a.md"])
