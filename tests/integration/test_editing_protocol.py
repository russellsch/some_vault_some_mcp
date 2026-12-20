"""Exercise raw argument validation and converted MCP results."""

import json
import os
import sys

import fastmcp
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from some_vault_some_mcp.config import ToolOverride, VaultMcpConfig, load_config
from some_vault_some_mcp.server import IndexGate, build_server


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("strict", [True, False])
async def test_opt_in_and_sdk_guard(tmp_path, monkeypatch, enabled, strict):
    monkeypatch.setattr(fastmcp.settings, "strict_input_validation", strict)
    monkeypatch.setenv("VAULT_ENABLE_NOTE_EDITING", str(enabled))
    monkeypatch.setenv("VAULT_PATH", str(tmp_path))
    cfg = load_config()
    if enabled and strict:
        with pytest.raises(ValueError, match="STRICT_INPUT_VALIDATION"):
            build_server(cfg, None)
        return
    server = build_server(cfg, None)
    names = {t.name for t in await server.list_tools()}
    for tool in ("edit_note", "patch_note", "find_in_note"):
        assert (tool in names) == enabled


async def test_renamed_disabled_and_legacy(tmp_path):
    cfg = VaultMcpConfig(vault_path=str(tmp_path), enable_note_editing=True,
                         tool_overrides={"edit_note": ToolOverride(name="replace")},
                         disabled_tools={"find_in_note"})
    server = build_server(cfg, None, IndexGate())
    tools = {t.name: t for t in await server.list_tools()}
    assert "edit_note" not in tools and "find_in_note" not in tools
    assert tools["replace"].annotations.destructiveHint and not tools["replace"].annotations.idempotentHint
    assert tools["replace"].output_schema is None
    result = await server.call_tool("replace", dict(path="note", old_string="o", new_string="n", line=True))
    assert result.is_error and json.loads(result.content[0].text)["code"] == "INVALID_ARGUMENT"
    cfg.tool_overrides["edit_note"] = ToolOverride(name="get_note")
    with pytest.raises(ValueError, match="Duplicate tool name"):
        build_server(cfg, None)


async def test_wire_lookup_preview_apply_patch_and_stale_retry(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    note = vault / "goals.md"
    note.write_bytes(b"# Work\r\n- [ ] Review\r\n# Home\r\n- [ ] Review")
    params = StdioServerParameters(
        command=sys.executable, args=["-B", "-m", "some_vault_some_mcp.cli", "serve", "--transport", "stdio"],
        env=dict(VAULT_PATH=str(vault), VAULT_ENABLE_NOTE_EDITING="true", EMBEDDING_PROVIDER="mock",
                 LANCE_DB_PATH=str(tmp_path / "index"), PATH=os.environ["PATH"]),
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await client.initialize()

        async def call(name, error=False, **kwargs):
            result = await client.call_tool(name, {"path":"goals", **kwargs})
            assert result.isError == error
            assert len(result.content) == 1 and result.structuredContent is None
            assert len(result.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 12288
            return json.loads(result.content[0].text)

        page = await call("find_in_note", query="review")
        assert page["matches"][1]["line"] == 4
        args = dict(old_string="- [ ] Review", new_string="- [x] Review")
        for extra in [dict(dry_run="false"), dict(line=True), dict(replace_all="true"),
                      dict(section=None, replace_all=True), dict(line=None), {"x"*13000:1}]:
            bad = await call("edit_note", error=True, **args, **extra)
            assert bad["code"] == "INVALID_ARGUMENT"
        ambiguous = await call("edit_note", error=True, **args)
        assert [m["line"] for m in ambiguous["candidates"]] == [2, 4]
        args.update(section_id=page["matches"][1]["section_id"], expected_revision=page["revision"])
        preview = await call("edit_note", dry_run=True, **args)
        edited = await call("edit_note", **args)
        assert preview["result_revision"] == edited["result_revision"]
        assert note.read_bytes() == b"# Work\r\n- [ ] Review\r\n# Home\r\n- [x] Review"
        stale = await call("edit_note", error=True, **args)
        assert stale["code"] == "STALE_REVISION" and stale["current_revision"] == edited["result_revision"]
        patch = "@@\n # Work\n-- [ ] Review\n+- [x] Review\n@@\n # Home\n+Tomorrow"
        applied = await call("patch_note", patch=patch, expected_revision=edited["result_revision"])
        assert applied["count"] == 2
        assert note.read_bytes() == b"# Work\r\n- [x] Review\r\n# Home\r\nTomorrow\r\n- [x] Review"
