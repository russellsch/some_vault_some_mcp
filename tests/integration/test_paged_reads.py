"""Exercise the converted MCP wire, not just the raw page formatter."""

import json
import os
from datetime import datetime
from urllib.parse import quote

import fastmcp
import pytest
from fastmcp import Client
from mcp.shared.exceptions import MCPError

from some_vault_some_mcp.config import ToolOverride, VaultMcpConfig
from some_vault_some_mcp.core.note_source import FORMAT
from some_vault_some_mcp.server import build_server


def server(path, **opts):
    return build_server(VaultMcpConfig(vault_path=str(path), **opts), None)


def result_size(result):
    # SDK 2 fills in defaults such as resultType when parsing a legacy reply.
    return len(result.model_dump_json(by_alias=True, exclude_none=True, exclude_unset=True).encode())


def check_size(result, budget):
    assert result_size(result) <= budget


async def call(client, name, budget=12288, *, error=None, **kwargs):
    result = await client.call_tool_mcp(name, kwargs)
    check_size(result, budget)
    assert result.is_error == bool(error), result
    assert len(result.content) == 1 and result.structured_content is None
    data = json.loads(result.content[0].text)
    if error:
        assert data["code"] == error, data
    return data


async def test_created_note_lookup_and_resource(tmp_path):
    async with Client(server(tmp_path)) as client:
        for path, body, refs in (
            ("todo.md", "Things.", ("todo.md", "todo")),
            ("projects/alpha/deep-note.md", "Nested.", ("projects/alpha/deep-note", "deep-note")),
        ):
            await client.call_tool("create_note", {"path": path, "content": body})
            for ref in refs:
                note = await call(client, "get_note", path=ref)
                assert note["resolved_path"] == path and note["content"] == body
            resource, = await client.read_resource("obsidian://note/" + quote(path, safe=""))
            assert resource.text == body
        await call(client, "get_note", path="phantom", error="NOT_FOUND")
        await call(client, "get_note", path="../secret", error="INVALID_PATH")


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_strict_errors_renames_and_literal_json(tmp_path, monkeypatch, strict, mode):
    monkeypatch.setattr(fastmcp.settings, "strict_input_validation", strict)
    note = tmp_path / "a.md"
    literal = '{"kind":"note_page","content":"a","next_cursor":"guess"}'
    note.write_text(literal)
    app = server(tmp_path, max_read_response_bytes=512,
                 tool_overrides={"get_note": ToolOverride(name="recall")})
    async with Client(app, mode=mode) as client:
        resource, = await client.read_resource("obsidian://note/a.md")
        assert not resource.meta and resource.text == literal
        page = await call(client, "recall", 512, path="./a", vault="other")
        assert page["resolved_path"] == "a.md" and page["content"] == literal
        assert "kind" not in page and "vault" not in page and "revision" not in page and "next_cursor" not in page
        if mode == "auto":
            # A paged note with a long path and modern serverInfo stamp leaves too little room at 512 bytes.
            long_name = "b" * 100 + ".md"
            (tmp_path / long_name).write_text("x" * 600)
            await call(client, "recall", 512, path=long_name, max_bytes=512, error="INVALID_PAGE_BUDGET")
        await call(client, "recall", 512, path="missing", vault="*", error="NOT_FOUND")
        await call(client, "recall", 512, path="a", vault="other", typo=True, error="INVALID_ARGUMENT")
        invalid = await client.call_tool_mcp("recall", {"path": "a", "cursor": None})
        check_size(invalid, 512)
        assert invalid.is_error and FORMAT not in (invalid.meta or {})
        assert json.loads(invalid.content[0].text)["code"] == "INVALID_ARGUMENT"
        await call(client, "find_in_note", 512, error="INVALID_ARGUMENT", path="a", query="a", max_bytes=None)
        for name, args in [("recall", {"path": "a", "start_byte": "x"*15000}),
                           ("get_daily_note", {"cursor": [("x"*15000)]}),
                           ("find_in_note", {"path": "a", "query": ["x"*15000]}),
                           ("search", {"query": "hi", "top_k": "x"*15000})]:
            await call(client, name, 512, error="INVALID_ARGUMENT", **args)
        for path in ("中"*60+".md", "folder/" + "z"*10000):
            with pytest.raises(MCPError) as exc:
                await client.read_resource("obsidian://note/" + quote(path))
            assert len(str(exc.value).encode()) < 512


async def test_paging_keeps_bytes_and_requires_same_path(tmp_path):
    folder = tmp_path / "A"
    folder.mkdir()
    note = folder / "n.md"
    raw = b"\xef\xbb\xbf---\r\ntags: [abc]\r\n---\r\n" + ('🦊"\t\\' * 400 + '\r\n').encode() * 3
    note.write_bytes(raw)
    (tmp_path / "B").mkdir()
    (tmp_path / "B/n.md").write_bytes(raw)
    async with Client(server(tmp_path, max_read_response_bytes=1024,
                             tool_overrides={"get_note": ToolOverride(name="recall")})) as client:
        first = await call(client, "recall", 1024, path="A//n")
        assert "kind" not in first and "read_tools" not in first and first["revision"].startswith("r1.")
        page = first
        rebuilt = bytearray()
        while True:
            assert page["range"]["start_byte"] == len(rebuilt)
            rebuilt.extend(page["content"].encode())
            assert page["range"]["end_byte"] == len(rebuilt)
            if "next_cursor" not in page:
                break
            page = await call(client, "recall", 1024, path=page["resolved_path"], cursor=page["next_cursor"])
            assert "revision" not in page and "kind" not in page
        assert rebuilt == raw
        cur = first["next_cursor"]
        for opts in [dict(path="B/n.md"), dict(path="A/n.md", max_bytes=768),
                     dict(path="A/n.md", start_byte=0)]:
            await call(client, "recall", 1024, cursor=cur, error="INVALID_CURSOR", **opts)
        await call(client, "recall", path="A/n.md", start_byte=1,
                   expected_revision=first["revision"], error="INVALID_ARGUMENT")
        last = await call(client, "recall", path="A/n.md", start_byte=len(raw), expected_revision=first["revision"])
        assert not last["content"] and "next_cursor" not in last
        for method in (client.read_resource, client.read_resource_mcp):
            r = await method("obsidian://note/A%2Fn.md")
            if hasattr(r, "contents"):
                check_size(r, 1024)
                r = r.contents
            assert r[0].meta[FORMAT] == "note_page"
            data = json.loads(r[0].text)
            assert data["read_tools"] == ["recall", "find_in_note"]
            following = await call(client, "recall", path="A/n.md", cursor=data["next_cursor"])
            assert following["range"]["start_byte"] == data["range"]["end_byte"]
        note.write_text("changed")
        await call(client, "recall", path="A/n.md", cursor=cur, error="STALE_REVISION")
        note.unlink()
        await call(client, "recall", path="A/n.md", cursor=cur, error="NOT_FOUND")


async def test_lookup_seek_outline_edit(tmp_path):
    note = tmp_path / "one.md"
    note.write_text("Intro\n# Parent\nfoo\n## Child\nfoo\n# Sibling\nbar\n" + "x"*5000, newline="\n")
    async with Client(server(tmp_path, enable_note_editing=True, max_read_response_bytes=1024)) as client:
        lookup = await call(client, "find_in_note", path="one", query="foo", context_lines=0)
        hit = lookup["matches"][0]
        rev = lookup["revision"]
        page = await call(client, "get_note", path="one.md", expected_revision=rev,
                          start_byte=hit["match_range"]["start_byte"])
        assert page["content"].startswith("foo")
        outline = await call(client, "get_note_outline", path="one")
        assert outline["sections"][0]["section_id"] == "preamble"
        assert hit["section_id"] == outline["sections"][1]["section_id"] == "s-0001"
        args = dict(path="one.md", section_id=hit["section_id"], expected_revision=rev)
        direct = await call(client, "get_note_section", **args)
        assert direct["content"] == "# Parent\nfoo\n"
        tree = await call(client, "get_note_section", include_descendants=True, **args)
        assert tree["content"] == "# Parent\nfoo\n## Child\nfoo\n"
        args.update(old_string="foo", new_string="changed")
        await call(client, "edit_note", **args, error="AMBIGUOUS_MATCH")
        before = await call(client, "edit_note", **args, line=3, dry_run=True)
        after = await call(client, "edit_note", **args, line=3)
        assert before["result_revision"] == after["result_revision"]
        await call(client, "get_note", path="one.md", cursor=page["next_cursor"], error="STALE_REVISION")


async def test_daily_continuation_uses_original_clock_and_checks_remap(tmp_path, monkeypatch):
    from some_vault_some_mcp.tools import daily

    class Clock(datetime):
        now_value = datetime(2026, 1, 1, 23, 59, 59)

        @classmethod
        def now(cls):
            return cls.now_value

    monkeypatch.setattr(daily, "datetime", Clock)
    (tmp_path / ".obsidian").mkdir()
    settings = tmp_path / ".obsidian/daily-notes.json"

    def select(folder):
        settings.write_text(json.dumps(dict(folder=folder, format="YYYY/MM/DD HH-mm-ss")))

    for folder in ("A", "B"):
        p = tmp_path / folder / "2026/01/01 23-59-59.md"
        p.parent.mkdir(parents=True)
        p.write_bytes(b"a"*5000)
    select("A")
    async with Client(server(tmp_path, max_read_response_bytes=1024)) as client:
        first = await call(client, "get_daily_note", date=None)
        cur = first["next_cursor"]
        resource, = await client.read_resource("obsidian://daily")
        assert resource.meta[FORMAT] == "note_page"
        Clock.now_value = datetime(2026, 1, 2)
        page = await call(client, "get_daily_note", cursor=cur)
        assert page["resolved_path"] == first["resolved_path"]
        select("B")
        await call(client, "get_daily_note", cursor=cur, error="INVALID_CURSOR")
        await call(client, "get_note", path=first["resolved_path"], expected_revision=first["revision"], start_byte=10)


async def test_large_outline_uses_stable_ids(tmp_path):
    (tmp_path / "a.md").write_text("# " + "a"*100000 + "\n## Child\n# Another\n" + "# Same\n"*30)
    async with Client(server(tmp_path, max_read_response_bytes=1024)) as client:
        all_items, cursor = [], {}
        while True:
            page = await call(client, "get_note_outline", 1024, path="a.md", **cursor)
            all_items.extend(page["sections"])
            if not page["next_cursor"]:
                break
            cursor = dict(cursor=page["next_cursor"])
        assert all_items[0]["clipped"] and all_items[1]["clipped"]
        assert [i["section_id"] for i in all_items] == [f"s-{i:04d}" for i in range(1,34)]


async def test_outline_refuses_dead_cursor_and_early_year_continues(tmp_path):
    path = "a"*34 + ".md"
    (tmp_path / path).write_bytes(b"# A\n# B\n" + b"b"*10005 + b"\n# C\nz")
    async with Client(server(tmp_path, max_read_response_bytes=512)) as client:
        await call(client, "get_note_outline", 512, path=path, error="INVALID_PAGE_BUDGET")
    (tmp_path / "999-01-01.md").write_bytes(b"a"*5000)
    async with Client(server(tmp_path, max_read_response_bytes=1024)) as client:
        first = await call(client, "get_daily_note", 1024, date="0999-01-01")
        following = await call(client, "get_daily_note", 1024, cursor=first["next_cursor"])
        assert following["range"]["start_byte"] == first["range"]["end_byte"]


async def test_fitting_single_vault_and_disabled_reader(tmp_path):
    path = tmp_path / "2026-01-02.md"
    path.write_bytes(b"---\r\ntags: [work]\r\n---\r\n\r\nbody\r\n")
    async with Client(server(tmp_path)) as client:
        note = await call(client, "get_note", path=path.name)
        daily = await call(client, "get_daily_note", date="2026-01-02")
        assert note["content"] == daily["content"] == path.read_bytes().decode()
        assert "kind" not in note and "kind" not in daily
        assert "vault" not in note and "vault" not in daily
        assert "revision" not in note and "revision" not in daily
        assert "next_cursor" not in note and "next_cursor" not in daily
        assert daily["date"] == "2026-01-02"
        note_res, = await client.read_resource("obsidian://note/" + path.name)
        assert note_res.text == "body\n" and not note_res.meta
    path.write_bytes(b"x"*10000)
    async with Client(server(tmp_path, disabled_tools={"get_note"}, max_read_response_bytes=1024)) as client:
        response, = await client.read_resource("obsidian://note/" + path.name)
        assert json.loads(response.text)["code"] == "NAVIGATION_DISABLED"
        (tmp_path / "nested").mkdir()
        (tmp_path / "nested/short.md").write_text("short")
        response, = await client.read_resource("obsidian://note/short")
        page = json.loads(response.text)
        assert page["content"] == "short" and page["next_cursor"] is None


@pytest.mark.parametrize(("mode", "budget"), [("legacy", 600), ("auto", 720)])
async def test_outline_cursor_preserves_smaller_budget_after_restart(tmp_path, mode, budget):
    (tmp_path / "a.md").write_text("# Heading\n" * 100)
    async with Client(server(tmp_path, max_read_response_bytes=budget), mode=mode) as client:
        page = await call(client, "get_note_outline", budget, path="a.md")
        assert page["next_cursor"]
    async with Client(server(tmp_path), mode=mode) as client:
        next_page = await call(client, "get_note_outline", budget, path="a.md", cursor=page["next_cursor"])
        assert next_page["next_cursor"] and next_page["next_cursor"] != page["next_cursor"]


async def test_nullable_inputs_and_single_vault_tags_resource(tmp_path):
    async with Client(server(tmp_path)) as client:
        await call(client, "create_note", path="a", content="#example", frontmatter=None)
        notes = await call(client, "list_files", status=None)
        assert notes["files"][0]["path"] == "a.md"
        await call(client, "get_note", path="a", cursor=None, error="INVALID_ARGUMENT")
        await call(client, "create_note", path="b", content="#example #Example #alpha",
                   frontmatter='{"tags":["Example"]}')
        tags = await call(client, "get_tags")
        resource, = await client.read_resource("obsidian://tags")
        assert json.loads(resource.text) == tags["tags"] == [
            {"tag": "example", "count": 2}, {"tag": "alpha", "count": 1}]
        assert (await call(client, "get_tags", sort_by="name"))["tags"] == tags["tags"][::-1]


async def test_single_vault_file_alias_read_only(tmp_path):
    target = tmp_path / "folder" / "target.md"
    target.parent.mkdir()
    body = "pad line\n" * 300 + "needle"
    target.write_bytes(body.encode())
    (tmp_path / "Aliases").mkdir()
    (tmp_path / "Aliases/alias.md").symlink_to(target)
    async with Client(server(tmp_path, enable_note_editing=True, max_read_response_bytes=1024)) as client:
        page = await call(client, "get_note", path="Aliases/alias")
        assert page["resolved_path"] == "folder/target.md" and page["content"].startswith("pad line\n")
        lookup = await call(client, "find_in_note", path="Aliases/alias", query="needle")
        assert not lookup["matches"][0]["editable"]
        direct = await call(client, "search", mode="exact", query="needle", folder="folder")
        assert "start_byte" in direct["hits"][0]["matches"][0] and "revision" in direct["hits"][0]
        search = await call(client, "search", mode="exact", query="needle", folder="Aliases")
        hit, = search["hits"]
        assert hit["path"] == "Aliases/alias.md"
        assert "start_byte" not in hit["matches"][0] and "revision" not in hit
        edit = await client.call_tool_mcp("edit_note", dict(path="Aliases/alias", old_string="needle", new_string="bad"))
        assert edit.is_error
        assert target.read_bytes() == body.encode() and (tmp_path / "Aliases/alias.md").is_symlink()


@pytest.mark.skipif(os.name == "nt", reason="POSIX filename characters")
@pytest.mark.parametrize("path", ["Meeting 12:30.md", r"Project\Notes/notes\one.md"])
async def test_single_vault_local_filename_round_trip(tmp_path, path):
    (tmp_path / path).parent.mkdir(exist_ok=True)
    (tmp_path / path).write_text("needle")
    async with Client(server(tmp_path)) as client:
        assert (await call(client, "list_files"))["files"][0]["path"] == path
        assert (await call(client, "get_note", path=path))["content"] == "needle"
        folder = path.rpartition("/")[0] or None
        hits = (await call(client, "search", query="needle", mode="exact", folder=folder))["hits"]
        assert hits[0]["path"] == path
        assert (await call(client, "append_to_note", path=path, content="later"))["appended"]
        assert (tmp_path / path).read_text().endswith("later")
