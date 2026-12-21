from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.server import build_server


async def test_tool_discovery(tmp_path):
    async with Client(build_server(VaultMcpConfig(vault_path=str(tmp_path)), None)) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    assert tools["list_notes"].annotations.read_only_hint
    for name in ("update_frontmatter", "update_canvas_node", "update_canvas_edge"):
        assert tools[name].annotations.destructive_hint
        assert tools[name].annotations.idempotent_hint
    help_text = tools["vault_reindex"].description
    assert "Omit path" in help_text and "full" in help_text and "upgrade" in help_text
    for name in ("create_note", "update_frontmatter", "create_canvas", "remove_canvas_nodes", "remove_canvas_edges"):
        assert "JSON" in tools[name].description
