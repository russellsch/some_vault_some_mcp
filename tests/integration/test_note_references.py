import json

from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.core.embeddings import MockProvider
from some_vault_some_mcp.server import build_server
from some_vault_some_mcp.tools import index


async def test_reference_resolution(tmp_path):
    folder = tmp_path / "project"
    folder.mkdir()
    literal = '{"kind":"note_page"}\r\n[[other]]'
    (folder / "task.md").write_bytes(literal.encode())
    (tmp_path / "other.md").write_text("body")
    config = VaultMcpConfig(vault_path=str(tmp_path), enable_note_editing=True, db_path=str(tmp_path / ".index"))
    async with Client(build_server(config, MockProvider())) as client:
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
        assert json.loads(result.content[0].text)["content"] == "second"


def test_targeted_reindex_handles_missing_notes(tmp_path, monkeypatch):
    (tmp_path / "project").mkdir()
    (tmp_path / "project/task.MD").write_text("body")
    calls = []

    def incremental(**kwargs):
        calls.append(kwargs["single_file"])
        return dict(files_indexed=1, chunks_created=1, files_removed=0, files_skipped=0, duration_seconds=0)

    monkeypatch.setattr(index, "incremental_index", incremental)
    for path in ("task", "project/task", "PROJECT/Task", "deleted/task", "task.md"):
        index.vault_reindex(str(tmp_path), "db", None, path)
    assert calls == ["project/task.MD"] * 3 + ["deleted/task.md", "task.md"]
    (tmp_path / "Task.MD").write_text("root")
    index.vault_reindex(str(tmp_path), "db", None, "task")
    assert calls[-1] == "Task.MD"


async def test_lookup_continues_with_resolved_path(tmp_path, monkeypatch):
    (tmp_path / "project").mkdir()
    (tmp_path / "project/task.md").write_text("word\n" * 50)
    async with Client(build_server(VaultMcpConfig(vault_path=str(tmp_path)), None)) as client:
        args = dict(path="task", query="word", max_bytes=1200)
        result = await client.call_tool("find_in_note", args)
        page = json.loads(result.content[0].text)
        assert page["next_cursor"]

        def fail(*args):
            raise AssertionError("Literal reads should not walk the vault")

        monkeypatch.setattr("some_vault_some_mcp.vault.paths.walk_vault", fail)
        args.update(path=page["resolved_path"], cursor=page["next_cursor"])
        result = await client.call_tool("find_in_note", args)
        assert json.loads(result.content[0].text)["matches"]
        await client.call_tool("get_note", {"path": "project/task"})


async def test_read_and_graph_include_mixed_case_markdown(tmp_path):
    for folder, name in (("a", "task.md"), ("b", "task.MD")):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / name).write_text("nested")
    async with Client(build_server(VaultMcpConfig(vault_path=str(tmp_path)), None)) as client:
        for tool in ("get_note", "get_outlinks"):
            result = await client.call_tool_mcp(tool, {"path": "task"})
            assert result.is_error and "Ambiguous" in result.content[0].text
        (tmp_path / "Task.MD").write_text("root")
        result = await client.call_tool_mcp("get_note", {"path": "task"})
        assert not result.is_error and "root" in result.content[0].text
