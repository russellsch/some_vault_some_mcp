import json

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.core.note_source import wire_size
from some_vault_some_mcp.server import build_server


async def test_complete_canvas_details(tmp_path):
    node = dict(id="n", type="text", x=1, y=2, width=3, height=4,
                text='中"\n' * 200, color="3", style={"border": True})
    edge = dict(id="e", fromNode="n", toNode="n", fromSide="left", toEnd="arrow", label="hi", custom=None)
    path = tmp_path / "a.canvas"
    path.write_text(json.dumps(dict(nodes=[node], edges=[edge])))
    server = build_server(VaultMcpConfig(vault_path=str(tmp_path), max_read_response_bytes=512), None)

    async def read(error=False, **args):
        result = await server.call_tool("read_canvas", {"path": "a", **args})
        assert bool(result.is_error) == error
        text = result.content[0].text
        assert wire_size(text) <= 512
        return text

    assert "[n] text" in await read()
    assert json.loads(await read(edge_id="e")) == {"edge": edge}
    assert "only one" in await read(error=True, node_id="n", edge_id="e")
    assert "not found" in await read(error=True, node_id="missing")
    page = json.loads(await read(node_id="n"))
    first = page["next_cursor"]
    assert first
    parts = [page["text"]]
    while page["next_cursor"]:
        page = json.loads(await read(node_id="n", cursor=page["next_cursor"]))
        assert page["text"]
        parts.append(page["text"])
    assert json.loads("".join(parts)) == {"node": node}
    assert "stale" in await read(error=True, edge_id="e", cursor=first)
    path.write_text(json.dumps(dict(nodes=[dict(node, text="changed")])))
    assert "stale" in await read(error=True, node_id="n", cursor=first)
