import json

import pytest
from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.server import build_server


async def test_native_and_legacy_schemas(tmp_path):
    async with Client(build_server(VaultMcpConfig(vault_path=str(tmp_path)), None)) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        for name, key, kind in (
            ("create_note", "frontmatter", "object"), ("update_frontmatter", "properties", "object"),
            ("create_canvas", "nodes", "array"), ("create_canvas", "edges", "array"),
            ("remove_canvas_nodes", "node_ids", "array"), ("remove_canvas_edges", "edge_ids", "array"),
        ):
            schema = tools[name].input_schema["properties"][key]
            assert {kind, "string"} <= {option["type"] for option in schema["anyOf"]}


@pytest.mark.parametrize("legacy", [False, True])
async def test_json_arguments(tmp_path, legacy):
    def encode(value):
        return json.dumps(value) if legacy else value

    async with Client(build_server(VaultMcpConfig(vault_path=str(tmp_path)), None)) as client:
        await client.call_tool("create_note", dict(path="note", content="body", frontmatter=encode({"title": "Hi"})))
        await client.call_tool("update_frontmatter", dict(path="note", properties=encode({"status": "done"})))
        note = (tmp_path / "note.md").read_text()
        assert "title: Hi" in note and "status: done" in note
        nodes = [{"type": "text", "id": key, "text": key} for key in ("a", "b")]
        edges = [{"id": "e", "fromNode": "a", "toNode": "b"}]
        await client.call_tool("create_canvas", dict(path="board", nodes=encode(nodes), edges=encode(edges)))
        board = tmp_path / "board.canvas"
        original = board.read_bytes()
        assert json.loads(original)["edges"] == edges

        for tool, args in (
            ("create_note", dict(path="bad", content="body", frontmatter=encode([]))),
            ("update_frontmatter", dict(path="note", properties=encode([]))),
            ("create_canvas", dict(path="bad", nodes=encode([nodes[0], 1]))),
            ("create_canvas", dict(path="bad", edges=encode({}))),
            ("remove_canvas_nodes", dict(canvas_path="board", node_ids=encode(["a", 1]))),
            ("remove_canvas_edges", dict(canvas_path="board", edge_ids=encode(["e", ""]))),
        ):
            assert (await client.call_tool(tool, args, raise_on_error=False)).is_error
        assert not (tmp_path / "bad.md").exists()
        assert not (tmp_path / "bad.canvas").exists()
        assert (tmp_path / "note.md").read_text() == note
        assert board.read_bytes() == original

        await client.call_tool("remove_canvas_edges", dict(canvas_path="board", edge_ids=encode(["e"])))
        assert not json.loads(board.read_bytes())["edges"]
        await client.call_tool("remove_canvas_nodes", dict(canvas_path="board", node_ids=encode(["a"])))
        assert [n["id"] for n in json.loads(board.read_bytes())["nodes"]] == ["b"]


@pytest.mark.parametrize("kind", ["nodes", "edges"])
async def test_create_rejects_blank_ids(tmp_path, kind):
    from some_vault_some_mcp.tools.canvas import create_canvas

    with pytest.raises(ValueError, match="non-blank"):
        await create_canvas(str(tmp_path), "blank", **{kind: [{"id": " "}]})
    assert not (tmp_path / "blank.canvas").exists()
