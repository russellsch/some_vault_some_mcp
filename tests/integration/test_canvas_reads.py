"""Local canvas discovery and reads through MCP."""

from pathlib import Path

import pytest
from fastmcp import Client

from tests.integration.test_paged_reads import call, server


async def test_canvas_listing_and_read(tmp_path):
    fixture = Path(__file__).parents[1] / "fixtures/vault/test-canvas.canvas"
    (tmp_path / fixture.name).write_bytes(fixture.read_bytes())
    async with Client(server(tmp_path)) as client:
        page = await call(client, "list_files", kinds=["canvas"])
        assert page == {"files": [{"path": fixture.name, "type": "canvas"}], "next_cursor": None}
        assert (await call(client, "list_files", kinds=["canvas"], folder="nonexistent"))["files"] == []
        for path in ("test-canvas", fixture.name):
            canvas = (await call(client, "read_canvas", path=path))["canvas"]
            assert len(canvas["nodes"]) == 3 and len(canvas["edges"]) == 1
            assert canvas["nodes"][0]["text"] == "Hello world"
            assert canvas["nodes"][1]["file"] == "simple.md"
            assert canvas["nodes"][2]["url"] == "https://example.com"
            assert "viewport" in canvas["extra"]


@pytest.mark.parametrize("path", ["missing", "../outside"])
async def test_canvas_not_found(tmp_path, path):
    root = tmp_path / "vault"
    root.mkdir()
    (tmp_path / "outside.canvas").write_text('{"nodes": [], "edges": []}')
    async with Client(server(root)) as client:
        await call(client, "read_canvas", path=path, error="NOT_FOUND")

async def test_canvas_discovery_excludes_links_and_hidden_folders(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    async with Client(server(root, excluded_dirs=["templates"])) as client:
        assert (await call(client, "list_files", kinds=["canvas"]))["files"] == []
        (root / "real.canvas").write_text("{}")
        for folder in ("sub", ".obsidian", ".trash", ".hidden", "templates"):
            (root / folder).mkdir()
            (root / folder / "board.canvas").write_text("{}")
        (tmp_path / "outside.canvas").write_text("{}")
        (root / "secret.env").write_text("secret")
        for i, target in enumerate((root / "real.canvas", root / ".hidden/board.canvas",
                                    tmp_path / "outside.canvas", root / "secret.env")):
            (root / f"link-{i}.canvas").symlink_to(target)
        page = await call(client, "list_files", kinds=["canvas"])
        assert [row["path"] for row in page["files"]] == ["real.canvas", "sub/board.canvas"]
        assert page["next_cursor"] is None
