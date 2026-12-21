from fastmcp import Client

from some_vault_some_mcp.config import ToolOverride, VaultMcpConfig, load_config
from some_vault_some_mcp.server import build_server


async def test_permanent_only_requires_explicit_consent(tmp_path, monkeypatch):
    monkeypatch.setenv("VAULT_SOFT_DELETE_IS_PERMANENT", "true")
    monkeypatch.setenv("VAULT_PATH", str(tmp_path))
    config = load_config()
    config.tool_overrides["delete_note"] = ToolOverride(name="erase")
    note = tmp_path / "note.md"
    note.write_text("keep")
    async with Client(build_server(config, None)) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        assert "permanent=true" in tools["erase"].description
        assert ".trash" not in tools["erase"].description
        assert "delete_note" not in tools["move_note"].description
        for args in ({}, {"permanent": False}, {"permanent": "true"}, {"permanent": 1}):
            result = await client.call_tool("erase", {"path": "note", **args}, raise_on_error=False)
            assert result.is_error
            assert note.read_text() == "keep"
        await client.call_tool("erase", {"path": "note", "permanent": True})
        assert not note.exists()
        assert not (tmp_path / ".trash/note.md").exists()


async def test_default_delete_uses_trash(tmp_path):
    (tmp_path / "note.md").write_text("restore")
    async with Client(build_server(VaultMcpConfig(vault_path=str(tmp_path)), None)) as client:
        await client.call_tool("delete_note", {"path": "note"})
    assert (tmp_path / ".trash/note.md").read_text() == "restore"
