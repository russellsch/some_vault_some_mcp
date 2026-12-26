"""MCP-level split opt-in, serialisation and cross-tool checks."""

import asyncio
import json
import threading

import pytest
from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig, load_config
from some_vault_some_mcp.server import build_server
from some_vault_some_mcp import shared_mutations


@pytest.mark.parametrize("key, value", [
    ("VAULT_SPLIT_SCAN_MAX_FILE_BYTES", "0"), ("VAULT_SPLIT_SCAN_MAX_TOTAL_BYTES", "4294967297"),
    ("VAULT_SPLIT_SCAN_MAX_FILES", "1000001"), ("VAULT_SPLIT_SCAN_MAX_TOTAL_BYTES", "1"),
])
def test_scan_config(monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match="VAULT_SPLIT_SCAN"):
        load_config()


@pytest.mark.parametrize("enabled, grammar", [(False, "basic-v1"), (True, ""), (True, "basic-v1")])
async def test_apply_registration(tmp_path, enabled, grammar):
    config = VaultMcpConfig(vault_path=str(tmp_path), enable_note_split_apply=enabled, note_split_grammar=grammar)
    tools = {tool.name: tool for tool in await build_server(config, None).list_tools()}
    assert ("apply_note_split" in tools) == (enabled and grammar == "basic-v1")
    for name in ("get_note_split_status", "plan_note_split"):
        assert tools[name].annotations.read_only_hint
    for name in ("undo_note_split", "finalize_note_split", "apply_note_split"):
        if name in tools:
            assert tools[name].annotations.destructive_hint


async def test_gate_covers_all_writer_classes(tmp_path, monkeypatch):
    config = VaultMcpConfig(vault_path=str(tmp_path), enable_note_editing=True,
                            enable_note_split_apply=True, note_split_grammar="basic-v1")
    app = build_server(config, None)
    (tmp_path / "note.md").write_text("old")
    entered = threading.Event()
    proceed = threading.Event()

    mutate = shared_mutations.mutate

    async def pause(ctx, name, args):
        if name == "apply_note_split":
            entered.set()
            assert proceed.wait(7)
            return dict(kind="note_split_receipt", state="HUB_COMMITTED")
        return await mutate(ctx, name, args)

    monkeypatch.setattr(shared_mutations, "mutate", pause)
    async with asyncio.timeout(10):
        pending = asyncio.create_task(app.call_tool("apply_note_split", dict(
            path="note", plan_id="x", expected_revision="x")))
        assert await asyncio.to_thread(entered.wait, 5)
        writers = [
            ("create_note", dict(path="one", content="a")),
            ("edit_note", dict(path="note", old_string="old", new_string="new")),
            ("patch_note", dict(path="note", patch="@@\n-new\n+after")),
            ("create_daily_note", dict(date="2026-12-20")),
            ("create_canvas", dict(path="demo")),
            ("move_note", dict(old_path="one", new_path="two")),
            ("undo_note_split", dict(split_id="unavailable")),
            ("finalize_note_split", dict(split_id="unavailable")),
        ]
        reader = asyncio.create_task(app.call_tool("get_note", {"path": "note"}))
        tasks = [asyncio.create_task(app.call_tool(name, args)) for name, args in writers]
        await asyncio.sleep(0.1)
        assert not any(t.done() for t in tasks)
        proceed.set()
        await asyncio.gather(pending, *tasks)
        assert json.loads((await reader).content[0].text)["resolved_path"] == "note.md"
        assert (tmp_path / "2026-12-20.md").exists()


async def test_split_edit_detach_finalize(tmp_path):
    config = VaultMcpConfig(vault_path=str(tmp_path), enable_note_editing=True,
                            enable_note_split_apply=True, note_split_grammar="basic-v1")
    (tmp_path / "A.md").write_bytes(b"# Heading\n\nBody.\n\n# Section\n\nNext.\n")

    async with Client(build_server(config, None)) as client:
        async def invoke(name, **opts):
            result = await client.call_tool_mcp(name, opts)
            return json.loads(result.content[0].text)

        args = dict(path="A.md", max_bytes=19)
        plan = await invoke("plan_note_split", **args)
        assert plan["applicable"] and len(plan["children"]) == 2
        receipt = await invoke("apply_note_split", **args, plan_id=plan["plan_id"],
                               expected_revision=plan["revision"])
        sid = receipt["split_id"]
        status = await invoke("get_note_split_status", split_id=sid)
        assert status["state"] == "HUB_COMMITTED"
        assert status["source_path"] == "A.md" and status["child_count"] == 2
        assert status["advice"] and "paths" not in status and "next_cursor" not in status
        tools = {tool.name: tool for tool in await client.list_tools()}
        assert set(tools["get_note_split_status"].input_schema["properties"]) == {"split_id"}
        assert "cursor" in tools["plan_note_split"].input_schema["properties"]
        assert (await invoke("get_note_split_status", cursor="*"))["code"] == "INVALID_ARGUMENT"
        assert "next_cursor" not in await invoke("get_note_split_status")
        child = plan["children"][0]["filename"]
        edit = dict(path=child, old_string="Body.", new_string="Edited.", dry_run=True)
        assert (await invoke("edit_note", **edit))["code"] == "INVALID_PATH"
        await client.call_tool("append_to_note", dict(path=child, content="Appended"))
        assert (await invoke("edit_note", **edit))["kind"] == "preview"
        assert (await invoke("undo_note_split", split_id=sid))["code"] == "OUTPUT_CHANGED"
        assert (await invoke("finalize_note_split", split_id=sid))["state"] == "FINALIZED"
        assert "Appended" in (tmp_path / child).read_text()
        assert (await invoke("get_note_split_status"))["splits"] == []


@pytest.mark.parametrize("destination", [None, "", "folder", "elsewhere"])
async def test_split_destination_is_rejected_before_writes(tmp_path, destination):
    config = VaultMcpConfig(vault_path=str(tmp_path), enable_note_split_apply=True, note_split_grammar="basic-v1")
    (tmp_path / "folder").mkdir()
    source = tmp_path / "folder" / "A.md"
    source.write_text("# Title\n\nBody.\n")
    args = {"path": "folder/A.md"}
    async with Client(build_server(config, None)) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        for tool in ("plan_note_split", "apply_note_split"):
            assert "destination_folder" not in tools[tool].input_schema["properties"]
        result = await client.call_tool_mcp("plan_note_split", args)
        plan = json.loads(result.content[0].text)
        assert plan["resolved_path"] == "folder/A.md"
        assert "/" not in plan["children"][0]["filename"]
        review = {"plan_id": plan["plan_id"], "expected_revision": plan["revision"]}
        for tool, extra in (("plan_note_split", {}), ("apply_note_split", review)):
            result = await client.call_tool_mcp(tool, {**args, **extra, "destination_folder": destination})
            assert result.is_error and json.loads(result.content[0].text)["code"] == "INVALID_ARGUMENT"
    assert list(source.parent.iterdir()) == [source]
    assert not (tmp_path / ".vault-mcp-transactions").exists()


async def test_single_vault_split_requires_registered_status_before_publication(tmp_path):
    config = VaultMcpConfig(vault_path=str(tmp_path), enable_note_split_apply=True,
                            note_split_grammar="basic-v1", disabled_tools={"get_note_split_status"})
    source = tmp_path / "A.md"
    source.write_text("original")
    async with Client(build_server(config, None)) as client:
        assert "apply_note_split" in {tool.name for tool in await client.list_tools()}
        result = await client.call_tool_mcp("plan_note_split", {"path": "A"})
        plan = json.loads(result.content[0].text)
        result = await client.call_tool_mcp("apply_note_split", {
            "path": "A", "plan_id": plan["plan_id"], "expected_revision": plan["revision"],
        })
        assert result.is_error and json.loads(result.content[0].text)["code"] == "DISABLED"
    assert source.read_text() == "original" and list(tmp_path.iterdir()) == [source]
