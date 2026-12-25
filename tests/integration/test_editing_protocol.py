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
    assert "find_in_note" in names
    for tool in ("edit_note", "patch_note"):
        assert (tool in names) == enabled


async def test_single_vault_tool_overrides(tmp_path):
    cfg = VaultMcpConfig(vault_path=str(tmp_path), enable_note_editing=True,
                         tool_overrides={"edit_note": ToolOverride(name="replace")},
                         disabled_tools={"find_in_note"})
    server = build_server(cfg, None, IndexGate())
    tools = {t.name: t for t in await server.list_tools()}
    assert "edit_note" not in tools and "find_in_note" not in tools
    assert tools["replace"].annotations.destructive_hint and not tools["replace"].annotations.idempotent_hint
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
            assert result.is_error == error
            assert len(result.content) == 1 and result.structured_content is None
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


async def test_per_server_note_limits(tmp_path, monkeypatch):
    from mcp.types import CallToolResult

    monkeypatch.setenv("VAULT_PATH", str(tmp_path))
    monkeypatch.setenv("VAULT_ENABLE_NOTE_EDITING", "true")

    def server(response, source):
        monkeypatch.setenv("VAULT_MAX_READ_RESPONSE_BYTES", str(response))
        monkeypatch.setenv("VAULT_MAX_SOURCE_BYTES", str(source))
        return build_server(load_config(), None)

    small = server(512, 6)
    large = server(32768, 8388614)
    note = tmp_path / "a.md"

    async def call(mcp, name, **args):
        result = await mcp.call_tool(name, dict(path="a", **args))
        converted = result.to_mcp_result()
        if isinstance(converted, list):
            converted = CallToolResult(content=converted)
        size = len(converted.model_dump_json(by_alias=True, exclude_none=True).encode())
        limit = 512 if mcp is small else 32768
        assert size <= min(limit, args.get("max_bytes", limit))
        payload = json.loads(converted.content[0].text)
        assert converted.is_error == (payload["kind"] == "error")
        return payload

    note.write_bytes(b"x" * 8388608 + b"needle")
    for name, args in [("find_in_note", dict(query="needle")),
                       ("edit_note", dict(old_string="needle", new_string="change")),
                       ("patch_note", dict(patch="@@\n-x\n+y"))]:
        assert (await call(small, name, **args))["code"] == "LIMIT_EXCEEDED"
    page = await call(large, "find_in_note", query="needle")
    assert len(page["matches"][0]["snippet"]) > 12288
    await call(large, "find_in_note", query="needle", max_bytes=1024)
    assert (await call(large, "find_in_note", query="needle", max_bytes=32769))["code"] == "INVALID_PAGE_BUDGET"
    assert (await call(large, "edit_note", old_string="needle", new_string="change"))["kind"] == "edited"
    assert note.read_bytes().endswith(b"change")

    original = "é\r\nab".encode()
    note.write_bytes(original)
    assert (await call(small, "find_in_note", query="é"))["matches"]
    assert (await call(small, "edit_note", old_string="ab", new_string="a\nb"))["code"] == "LIMIT_EXCEEDED"
    assert (await call(small, "patch_note", patch="@@\n-ab\n+abc"))["code"] == "LIMIT_EXCEEDED"
    assert note.read_bytes() == original
    assert (await call(small, "patch_note", patch="@@\n-ab\n+cd"))["kind"] == "edited"
    assert note.read_bytes() == "é\r\ncd".encode()


async def test_small_response_limits_before_writes(tmp_path):
    server = build_server(VaultMcpConfig(vault_path=str(tmp_path), enable_note_editing=True,
                                         max_read_response_bytes=512), None)
    note = tmp_path / "a.md"
    note.write_text("a" * 250)
    for preview in (True, False):
        result = await server.call_tool("edit_note", dict(path="a", old_string="a" * 250,
                                                           new_string="b" * 250, dry_run=preview))
        data = json.loads(result.content[0].text)
        assert data["truncated"] and data["count"] == 1 and data["changes"] == []
        assert note.read_text() == ("a" if preview else "b") * 250
    error = await server.call_tool("edit_note", dict(path="a", old_string="b", new_string="c"))
    assert json.loads(error.content[0].text)["code"] == "AMBIGUOUS_MATCH"
    assert len(error.to_mcp_result().model_dump_json(by_alias=True, exclude_none=True).encode()) <= 512


async def test_small_errors_keep_recovery_coordinates(tmp_path):
    server = build_server(VaultMcpConfig(vault_path=str(tmp_path), enable_note_editing=True,
                                         max_read_response_bytes=512), None)
    title = "H" * 150
    body = "x" * 300
    (tmp_path / "a.md").write_text(f"# {title}\n{body}\n" * 2)
    async with fastmcp.Client(server) as client:
        for name, args in [("patch_note", dict(patch=f"@@\n-{body}\n+y")),
                           ("edit_note", dict(section=title, old_string=body, new_string="y"))]:
            result = await client.call_tool_mcp(name, dict(path="a", **args))
            assert result.is_error and len(result.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 512
            data = json.loads(result.content[0].text)
            assert data["code"] == "AMBIGUOUS_MATCH"
            if name == "patch_note":
                assert data["hunk"] == 1 and data["candidates"] == [{"line": 2}, {"line": 4}]
            else:
                assert data["current_revision"].startswith("sha256:")
                assert data["candidates"] == [{"line": 1, "section_id": "s-0001"},
                                               {"line": 3, "section_id": "s-0002"}]
