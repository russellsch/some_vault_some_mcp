from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.server import build_server


async def test_argument_constraints(tmp_path):
    async with Client(build_server(VaultMcpConfig(vault_path=str(tmp_path)), None)) as client:
        schemas = {t.name: t.input_schema["properties"] for t in await client.list_tools()}
        for name, field, maximum in (("search", "top_k", 100), ("get_graph_neighbors", "depth", 5)):
            assert schemas[name][field]["minimum"] == 1
            assert schemas[name][field]["maximum"] == maximum
        for name, field in (("get_graph_neighbors", "direction"), ("get_tags", "sort_by"),
                            ("add_canvas_node", "node_type"), ("search", "mode")):
            assert "enum" in schemas[name][field]
        for name in ("add_canvas_edge", "update_canvas_edge"):
            for key in ("from_side", "to_side", "from_end", "to_end"):
                assert any("enum" in item for item in schemas[name][key]["anyOf"])
        for name, args, field in (
            ("search", {"query": "a", "mode": "approx"}, "mode"),
            ("search", {"query": "a", "top_k": 101}, "top_k"),
            ("search", {"query": "a", "top_k": True}, "top_k"),
            ("get_graph_neighbors", {"path": "a", "depth": 6}, "depth"),
            ("get_graph_neighbors", {"path": "a", "direction": "out"}, "direction"),
            ("find_orphans", {"max_results": 0}, "max_results"),
            ("find_broken_links", {"max_results": -1}, "max_results"),
            ("get_tags", {"sort_by": "wrong"}, "sort_by"),
            ("add_canvas_node", {"canvas_path": "a", "node_type": "other"}, "node_type"),
            ("update_canvas_edge", {"canvas_path": "a", "edge_id": "x", "to_end": "x"}, "to_end"),
        ):
            result = await client.call_tool(name, args, raise_on_error=False)
            assert result.is_error and field in result.content[0].text
