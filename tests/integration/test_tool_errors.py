import json

from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.server import IndexGate, build_server
from some_vault_some_mcp.tools import index, search


async def test_failures_and_empty_results_over_mcp(tmp_path):
    (tmp_path / "exists.md").write_text("Error: this is real note content")
    config = VaultMcpConfig(vault_path=str(tmp_path), max_read_response_bytes=512)
    async with Client(build_server(config, None, IndexGate())) as client:
        for name, args, code in (
            ("create_note", dict(path="exists", content="overwrite"), "ALREADY_EXISTS"),
            ("append_to_note", dict(path="missing", content="x"), "NOT_FOUND"),
            ("delete_note", dict(path="missing"), "NOT_FOUND"),
            ("get_outlinks", dict(path="missing"), "NOT_FOUND"),
            ("get_backlinks", dict(path="missing"), "NOT_FOUND"),
            ("get_graph_neighbors", dict(path="missing"), "NOT_FOUND"),
            ("read_canvas", dict(path="missing"), "NOT_FOUND"),
            ("add_canvas_node", dict(canvas_path="missing", node_type="text"), "NOT_FOUND"),
            ("create_canvas", dict(path="../bad"), "INVALID_ARGUMENT"),
            ("create_canvas", dict(path="bad", nodes=[{"type": "text"}, {"type": "text", "width": "wide"}]),
             "INVALID_ARGUMENT"),
            ("create_canvas", dict(path="bad", nodes=[{"type": "file", "file": 1}]), "INVALID_ARGUMENT"),
            ("search", dict(query="needle", mode="unknown"), "INVALID_ARGUMENT"),
            ("search", dict(query="needle"), "INDEX_UNAVAILABLE"),
            ("list_notes", dict(tags=["test"]), "INDEX_UNAVAILABLE"),
            ("vault_reindex", {}, "INDEX_UNAVAILABLE"),
        ):
            result = await client.call_tool_mcp(name, args)
            assert result.is_error, name
            assert len(result.model_dump_json(by_alias=True, exclude_none=True, exclude_unset=True).encode()) <= 512, name
            data = json.loads(result.content[0].text)
            assert data["kind"] == "error" and data["code"] == code and data["message"], name

        for name, args in (
            ("create_canvas", dict(path="bad", nodes="[")),
            ("update_frontmatter", dict(path="exists", properties="{")),
        ):
            assert (await client.call_tool_mcp(name, args)).is_error

        for name, args in (
            ("search", dict(query="absent", mode="exact")),
            ("get_backlinks", dict(path="exists")),
            ("get_note", dict(path="exists")),
            ("list_canvases", {}),
        ):
            assert not (await client.call_tool_mcp(name, args)).is_error
        assert not (tmp_path / "bad.canvas").exists()
        assert (tmp_path / "exists.md").read_text() == "Error: this is real note content"


async def test_canvas_partial_removal_succeeds(tmp_path):
    board = tmp_path / "board.canvas"
    board.write_text('{"nodes":[], "edges":[{"id":"a","fromNode":"b","toNode":"c"}]}')
    async with Client(build_server(VaultMcpConfig(vault_path=str(tmp_path)), None)) as client:
        original = board.read_bytes()
        result = await client.call_tool_mcp("remove_canvas_edges", dict(canvas_path="board", edge_ids='["x"]'))
        assert result.is_error and json.loads(result.content[0].text)["code"] == "NOT_FOUND"
        assert board.read_bytes() == original
        result = await client.call_tool_mcp("remove_canvas_edges", dict(canvas_path="board", edge_ids='["a","x"]'))
        assert not result.is_error and "Not found: x" in result.content[0].text


async def test_provider_and_reindex_failures(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise search.EmbeddingError()

    monkeypatch.setattr(search, "_ranked", fail)
    monkeypatch.setattr(index, "vault_reindex", fail)
    config = VaultMcpConfig(vault_path=str(tmp_path), db_path=str(tmp_path / "db"), max_read_response_bytes=512)
    monkeypatch.setattr("some_vault_some_mcp.core.indexer.has_compatible_index", fail)
    gate = IndexGate()
    gate.set_ready()
    async with Client(build_server(config, object(), gate)) as client:
        for name, args, code in (("search", {"query": "abc"}, "EMBEDDING_FAILED"),
                                 ("vault_reindex", {}, "REINDEX_FAILED")):
            result = await client.call_tool_mcp(name, args)
            assert result.is_error and json.loads(result.content[0].text)["code"] == code
            assert len(result.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 512
        assert not gate.is_ready
        result = await client.call_tool_mcp("list_notes", {"tags": ["test"]})
        assert result.is_error and "initial indexing failed" in result.content[0].text
        result = await client.call_tool_mcp("vault_reindex", {})
        assert result.is_error and json.loads(result.content[0].text)["code"] == "REINDEX_FAILED"


async def test_canvas_io_errors(tmp_path, monkeypatch):
    from some_vault_some_mcp.tools import canvas

    (tmp_path / "bad.canvas").write_text("{")

    async def denied(*args, **kwargs):
        raise PermissionError("read only")

    monkeypatch.setattr(canvas, "create_canvas", denied)
    async with Client(build_server(VaultMcpConfig(vault_path=str(tmp_path)), None)) as client:
        for name, code in (("read_canvas", "READ_FAILED"), ("create_canvas", "WRITE_FAILED")):
            result = await client.call_tool_mcp(name, {"path": "bad"})
            assert result.is_error and json.loads(result.content[0].text)["code"] == code
        for malformed in ('{"nodes":null}', '{"edges":[null]}'):
            (tmp_path / "bad.canvas").write_text(malformed)
            result = await client.call_tool_mcp("read_canvas", {"path": "bad"})
            assert result.is_error and json.loads(result.content[0].text)["code"] == "READ_FAILED"
