import json

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.core.note_source import wire_size
from some_vault_some_mcp.server import build_server


async def test_complete_canvas_details(tmp_path):
    node = dict(id="n", type="text", x=1, y=2, width=3, height=4,
                text='中"\n' * 200, color="3", style={"border": True})
    edge = dict(id="e", fromNode="n", toNode="n", fromSide="left", toEnd="arrow", label="hi", custom=None, vault="custom data")
    path = tmp_path / "a.canvas"
    path.write_text(json.dumps(dict(nodes=[node], edges=[edge])))
    server = build_server(VaultMcpConfig(vault_path=str(tmp_path), max_read_response_bytes=512), None)

    async def read(error=False, **args):
        result = await server.call_tool("read_canvas", {"path": "a", **args})
        assert bool(result.is_error) == error
        text = result.content[0].text
        assert wire_size(text) <= 512
        return text

    assert json.loads(await read())["next_cursor"]
    assert json.loads(await read(edge_id="e")) == {"edge": edge}
    assert json.loads(await read(error=True, node_id="n", edge_id="e"))["code"] == "INVALID_ARGUMENT"
    assert json.loads(await read(error=True, node_id="missing"))["code"] == "NOT_FOUND"
    page = json.loads(await read(node_id="n"))
    first = page["next_cursor"]
    assert first
    parts = [page["text"]]
    while page["next_cursor"]:
        page = json.loads(await read(node_id="n", cursor=page["next_cursor"]))
        assert page["text"]
        parts.append(page["text"])
    assert json.loads("".join(parts)) == {"node": node}
    assert json.loads(await read(error=True, edge_id="e", cursor=first))["code"] == "INVALID_CURSOR"
    path.write_text(json.dumps(dict(nodes=[dict(node, text="changed")])))
    assert json.loads(await read(error=True, node_id="n", cursor=first))["code"] == "INVALID_CURSOR"


async def test_canvas_pages_and_schema(tmp_path):
    nodes = [dict(id=str(i), type="text", x=i, y=2, width=3, height=4, text="中" * 80) for i in range(8)]
    (tmp_path / "a.canvas").write_text(json.dumps(dict(nodes=nodes)))
    server = build_server(VaultMcpConfig(vault_path=str(tmp_path), max_read_response_bytes=512), None)
    tool = await server.get_tool("read_canvas")
    for key in ("node_id", "edge_id", "cursor"):
        assert tool.parameters["properties"][key]["type"] == "string"
        assert key not in tool.parameters["required"]
        assert (await server.call_tool("read_canvas", {"path": "a", key: None})).is_error
    args = {"path": "a"}
    parts = []
    for _ in range(30):
        result = await server.call_tool("read_canvas", args)
        text = result.content[0].text
        assert not result.is_error and wire_size(text) <= 512
        page = json.loads(text)
        parts.append(page["text"])
        if page["next_cursor"] is None:
            break
        args["cursor"] = page["next_cursor"]
    assert len(parts) > 1
    assert json.loads("".join(parts))["canvas"]["nodes"] == nodes
