from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.server import build_server


async def test_list_notes_contract(tmp_path, monkeypatch):
    (tmp_path / "empty.md").write_text('---\nkey: ""\n---\nsecret body')
    (tmp_path / "other.md").write_text("no metadata")
    config = VaultMcpConfig(vault_path=str(tmp_path), db_path=str(tmp_path / "db"))
    async with Client(build_server(config, None)) as client:
        tool = next(t for t in await client.list_tools() if t.name == "list_files")
        assert "include_content" in tool.description
        for args in ({"frontmatter_property": "key"}, {"frontmatter_value": ""},
                     {"frontmatter_property": "", "frontmatter_value": "x"},
                     {"limit": 0}, {"limit": -1}, {"limit": True}):
            result = await client.call_tool("list_files", args, raise_on_error=False)
            assert result.is_error
        result = await client.call_tool("list_files", dict(
            frontmatter_property="key", frontmatter_value="", include_content=True))
        text = result.content[0].text
        assert "empty.md" in text and "other.md" not in text and "secret body" not in text

        def fail(*args):
            raise OSError("disk error")

        monkeypatch.setattr("some_vault_some_mcp.search.generations.active_table_reader", fail)
        result = await client.call_tool("list_files", {"tags": ["x"]}, raise_on_error=False)
        assert result.is_error and "Index filter failed" in result.content[0].text


async def test_listing_without_configured_index(tmp_path):
    (tmp_path / "plain.md").write_text("body")
    config = VaultMcpConfig(vault_path=str(tmp_path), db_path="")
    async with Client(build_server(config, None)) as client:
        result = await client.call_tool("list_files", {})
        assert "plain.md" in result.content[0].text
        for args in ({"tags": ["x"]}, {"projects": ["x"]}, {"status": "x"}, {"area": "x"}):
            result = await client.call_tool("list_files", args, raise_on_error=False)
            assert result.is_error and "configured index path" in result.content[0].text


async def test_listing_read_failure_respects_privacy(tmp_path, monkeypatch):
    from some_vault_some_mcp.vault import view as shared_view
    from tests.integration.test_file_discovery import listing

    root = tmp_path / "notes"
    root.mkdir()
    for name in ("a.md", "b.md"):
        (root / name).write_text("body")
    read = shared_view.read_bytes

    def unreadable(config, path):
        if path == "a.md":
            raise OSError("unreadable")
        return read(config, path)

    monkeypatch.setattr(shared_view, "read_bytes", unreadable)
    for exclusions in (frozenset(), frozenset({"private"})):
        config = VaultMcpConfig(vault_path=str(root), db_path=str(tmp_path / "db"), excluded_tags=exclusions)
        async with Client(build_server(config, None)) as client:
            result = await listing(client)
            assert result["next_cursor"] is None
            rows = result["files"]
            assert rows[-1]["path"] == "b.md"
            if exclusions:
                assert len(rows) == 1 and "a.md" not in str(result)
            else:
                assert result["partial"] and rows[:-1] == [{"path": "a.md", "type": "markdown"}]
