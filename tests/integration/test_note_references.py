import json

from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.server import build_server
from some_vault_some_mcp.tools import index


async def test_reference_resolution(tmp_path):
    folder = tmp_path / "project"
    folder.mkdir()
    literal = '{"kind":"note_page"}\r\n[[other]]'
    (folder / "task.md").write_bytes(literal.encode())
    (tmp_path / "other.md").write_text("body")
    config = VaultMcpConfig(vault_path=str(tmp_path), enable_note_editing=True)
    async with Client(build_server(config, None)) as client:
        result = await client.call_tool("get_note", {"path": "task"})
        first = json.loads(result.content[0].text)
        assert first["resolved_path"] == "project/task.md" and first["content"] == literal
        result = await client.call_tool("find_in_note", {"path": "task", "query": "other"})
        assert json.loads(result.content[0].text)["resolved_path"] == first["resolved_path"]
        result = await client.call_tool("get_graph_neighbors", {"path": "task"})
        assert "other.md" in result.content[0].text
        for tool, args in (("get_note", {"path": "wrong/task"}),
                           ("find_in_note", {"path": "wrong/task", "query": "other"}),
                           ("get_note", {"path": "task", "expected_revision": first["revision"]}),
                           ("edit_note", {"path": "task", "old_string": "other", "new_string": "new"})):
            result = await client.call_tool(tool, args, raise_on_error=False)
            assert result.is_error
        assert (folder / "task.md").read_bytes() == literal.encode()

        (tmp_path / "archive").mkdir()
        (tmp_path / "archive/task.md").write_text("second")
        for name in ("get_note", "get_note_outline", "find_in_note", "get_graph_neighbors",
                     "get_backlinks", "get_outlinks", "vault_reindex"):
            args = {"path": "task"}
            if name == "find_in_note":
                args["query"] = "other"
            result = await client.call_tool(name, args, raise_on_error=False)
            assert result.is_error and "archive/task.md" in result.content[0].text
        result = await client.call_tool("get_note", {"path": "archive/task"})
        assert result.content[0].text == "second"


def test_targeted_reindex_handles_missing_notes(tmp_path, monkeypatch):
    (tmp_path / "project").mkdir()
    (tmp_path / "project/task.md").write_text("body")
    calls = []

    def incremental(**kwargs):
        calls.append(kwargs["single_file"])
        return dict(files_indexed=1, chunks_created=1, files_removed=0, files_skipped=0, duration_seconds=0)

    monkeypatch.setattr(index, "incremental_index", incremental)
    for path in ("task", "project/task", "deleted/task", "task.md"):
        index.vault_reindex(str(tmp_path), "db", None, path)
    assert calls == ["project/task.md", "project/task.md", "deleted/task.md", "task.md"]
