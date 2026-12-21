import json

import pytest
from fastmcp import Client
from mcp.shared.exceptions import MCPError

from some_vault_some_mcp.config import ToolOverride, VaultMcpConfig
from some_vault_some_mcp.server import build_server


async def test_final_bytes_checked_before_mutation(tmp_path):
    note = tmp_path / "note.md"
    note.write_bytes(b"a\r\nb")
    (tmp_path / "template.md").write_text("{{date}}")
    server = build_server(VaultMcpConfig(vault_path=str(tmp_path), max_source_bytes=8), None)
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    for name, args in [
        ("create_note", dict(path="dir/new", content="a", frontmatter='{"a":1}')),
        ("create_daily_note", dict(date="2026-01-01", template_path="template")),
        ("prepend_to_note", dict(path="note", content="中")),
        ("append_to_note", dict(path="note", content="中")),
        ("update_frontmatter", dict(path="note", properties='{"a":1}')),
    ]:
        result = await server.call_tool(name, args)
        assert result.is_error and "8 bytes" in result.content[0].text
        assert {p: p.read_bytes() for p in tmp_path.iterdir()} == before
    result = await server.call_tool("append_to_note", dict(path="note", content="é"))
    assert not result.is_error and note.read_bytes() == b"a\r\nb\r\n\xc3\xa9"


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_report_pages_on_wire(tmp_path, mode):
    for i in range(24):
        stem = f"long-name-of-note-{i:02d}"
        (tmp_path / f"{stem}.md").write_text(f"[[root]] [[missing{i}]] #tag-with-long-name-{i}")
        (tmp_path / f"{stem}.canvas").write_text("{}")
    (tmp_path / "root.md").write_text("[[missing]] " * 50)
    overrides = {"get_tags": ToolOverride(name="labels"), "list_notes": ToolOverride(name="notes")}
    config = VaultMcpConfig(vault_path=str(tmp_path), max_read_response_bytes=512, tool_overrides=overrides)
    app = build_server(config, None)
    large = build_server(VaultMcpConfig(vault_path=str(tmp_path), tool_overrides=overrides), None)
    async with Client(app, mode=mode) as client:
        invalid = await client.call_tool_mcp("notes", {"tags": [4] * 25})
        assert invalid.is_error
        assert len(invalid.model_dump_json(by_alias=True, exclude_none=True, exclude_unset=True).encode()) <= 512
        for name in ("notes", "labels", "get_backlinks", "get_outlinks", "find_orphans",
                     "find_broken_links", "get_graph_neighbors", "list_canvases"):
            args = {"path": "root"} if name.startswith("get_") else {}
            expected = (await large.call_tool(name, args)).content[0].text
            pieces = []
            for _ in range(100):
                result = await client.call_tool_mcp(name, args)
                assert not result.is_error, result
                assert len(result.model_dump_json(by_alias=True, exclude_none=True, exclude_unset=True).encode()) <= 512
                page = json.loads(result.content[0].text)
                pieces.append(page["text"])
                if page["next_cursor"] is None:
                    break
                args["cursor"] = page["next_cursor"]
            assert len(pieces) > 1 and "".join(pieces) == expected
            stale = await client.call_tool_mcp(name, dict(args, cursor="bad"))
            assert stale.is_error
        uri = "obsidian://tags"
        pieces = []
        for _ in range(100):
            response = await client.read_resource_mcp(uri)
            assert len(response.model_dump_json(by_alias=True, exclude_none=True, exclude_unset=True).encode()) <= 512
            resource, = response.contents
            page = json.loads(resource.text)
            pieces.append(page["text"])
            if page["next_cursor"] is None:
                break
            if len(pieces) == 1:
                encoded = "".join(f"%{ord(char):02X}" for char in page["next_cursor"])
                for suffix in (encoded, "x" * 1000, page["next_cursor"] + "?filter=abc", page["next_cursor"] + "#fragment"):
                    with pytest.raises(MCPError, match="exactly as returned"):
                        await client.read_resource_mcp(f"obsidian://tags/{suffix}")
            uri = f"obsidian://tags/{page['next_cursor']}"
        assert len(json.loads("".join(pieces))) == 24


async def test_move_checks_rewritten_links_before_rename(tmp_path):
    (tmp_path / "a.md").write_text("body")
    (tmp_path / "ref.md").write_text("[[a]]")
    app = build_server(VaultMcpConfig(vault_path=str(tmp_path), max_source_bytes=8), None)
    result = await app.call_tool("move_note", {"old_path": "a", "new_path": "long-name"})
    assert result.is_error and "8 bytes" in result.content[0].text
    assert (tmp_path / "a.md").read_text() == "body"
    assert not (tmp_path / "long-name.md").exists()
    assert (tmp_path / "ref.md").read_text() == "[[a]]"
