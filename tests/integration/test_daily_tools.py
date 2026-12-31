"""Daily note paths, content and writes through the local MCP server."""

import json
from datetime import datetime

import pytest
from fastmcp import Client

from some_vault_some_mcp.notes import daily
from tests.integration.test_paged_reads import call, server


@pytest.fixture
def root(tmp_path):
    vault = tmp_path / "vault"
    (vault / ".obsidian").mkdir(parents=True)
    return vault


async def test_daily_read_and_create(root):
    (root / ".obsidian/daily-notes.json").write_text('{"folder": "journal"}')
    body = "---\ndate: 2026-05-08\n---\nToday's thoughts"
    async with Client(server(root)) as client:
        date = "2026-05-08"
        await call(client, "get_daily_note", date=date, error="NOT_FOUND")
        created = await call(client, "create_daily_note", date=date, content=body)
        assert created == {"kind": "created", "path": "journal/2026-05-08.md"}
        note = await call(client, "get_daily_note", date=date)
        assert note["date"] == date and note["resolved_path"] == created["path"]
        assert note["content"] == body
        await call(client, "create_daily_note", date=date, content="duplicate", error="NOT_FOUND")
        assert (root / created["path"]).read_bytes() == body.encode()


@pytest.mark.parametrize("config", ["missing", "malformed", "loop"])
async def test_daily_defaults(root, config):
    path = root / ".obsidian/daily-notes.json"
    if config == "malformed":
        path.write_text("[]")
    elif config == "loop":
        path.symlink_to(path)
    (root / "2026-05-08.md").write_text("fallback")
    async with Client(server(root)) as client:
        note = await call(client, "get_daily_note", date="2026-05-08")
        assert note["resolved_path"] == "2026-05-08.md" and note["content"] == "fallback"


@pytest.mark.parametrize("folder", [
    "/absolute-inside-vault", r"C:\absolute-inside-vault", "C:drive-relative", r"\\server\share",
    "journal/../outside", r"journal\..\outside", ".obsidian/daily", ".git/daily", ".trash/daily",
    "absolute", "loop",
])
async def test_unsafe_daily_folder(root, folder):
    if folder == "absolute":
        folder = str(root / "journal")
    elif folder == "loop":
        (root / "loop").symlink_to(root / "loop", target_is_directory=True)
    (root / ".obsidian/daily-notes.json").write_text(json.dumps({"folder": folder}))
    async with Client(server(root)) as client:
        for tool in ("get_daily_note", "create_daily_note"):
            error = await call(client, tool, date="2026-05-08", error="INVALID_ARGUMENT")
            assert str(root) not in error["message"] and folder not in error["message"]
    assert not list(root.rglob("*.md"))


async def test_daily_template_uses_configured_date_and_clock(root, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls):
            return cls(2026, 7, 4)

    monkeypatch.setattr(daily, "datetime", Clock)
    (root / ".obsidian/daily-notes.json").write_text('{"folder": ".config", "format": "DD-MM-YYYY"}')
    (root / "template.md").write_bytes(b"# {{date}}\n\nTemplate content.")
    async with Client(server(root)) as client:
        created = await call(client, "create_daily_note", template_path="template.md")
        assert created["path"] == ".config/04-07-2026.md"
        note = await call(client, "get_daily_note", date="2026-07-04")
        assert note["resolved_path"] == created["path"]
        assert note["content"] == "# 04-07-2026\n\nTemplate content."


async def test_daily_template_traversal_blocked(root):
    (root.parent / "secret.md").write_text("TOP SECRET")
    async with Client(server(root)) as client:
        error = await call(client, "create_daily_note", date="2025-01-02", template_path="../secret",
                           error="NOT_FOUND")
        assert "TOP SECRET" not in str(error)
    assert not list(root.rglob("*.md"))
