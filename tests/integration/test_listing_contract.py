from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.server import build_server


async def test_list_notes_contract(tmp_path, monkeypatch):
    (tmp_path / "empty.md").write_text('---\nkey: ""\n---\nsecret body')
    (tmp_path / "other.md").write_text("no metadata")
    config = VaultMcpConfig(vault_path=str(tmp_path), db_path=str(tmp_path / "db"))
    async with Client(build_server(config, None)) as client:
        tool = next(t for t in await client.list_tools() if t.name == "list_notes")
        assert "include_content" in tool.description
        for args in ({"frontmatter_property": "key"}, {"frontmatter_value": ""},
                     {"frontmatter_property": "", "frontmatter_value": "x"},
                     {"limit": 0}, {"limit": -1}, {"limit": True}):
            result = await client.call_tool("list_notes", args, raise_on_error=False)
            assert result.is_error
        result = await client.call_tool("list_notes", dict(
            frontmatter_property="key", frontmatter_value="", include_content=True))
        text = result.content[0].text
        assert "empty.md" in text and "other.md" not in text and "secret body" not in text

        def fail(*args):
            raise OSError("disk error")

        monkeypatch.setattr("some_vault_some_mcp.core.indexer.active_table_reader", fail)
        result = await client.call_tool("list_notes", {"tags": ["x"]}, raise_on_error=False)
        assert result.is_error and "Index filter failed" in result.content[0].text


async def test_listing_without_configured_index(tmp_path):
    (tmp_path / "plain.md").write_text("body")
    config = VaultMcpConfig(vault_path=str(tmp_path), db_path="")
    async with Client(build_server(config, None)) as client:
        result = await client.call_tool("list_notes", {})
        assert "plain.md" in result.content[0].text
        for args in ({"tags": ["x"]}, {"projects": ["x"]}, {"status": "x"}, {"area": "x"}):
            result = await client.call_tool("list_notes", args, raise_on_error=False)
            assert result.is_error and "configured index path" in result.content[0].text
