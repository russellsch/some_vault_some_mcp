"""Corrections to the edit/read boundary and move bookkeeping."""

import asyncio
import json
import os

import anyio
import pytest

from some_vault_some_mcp.mcp import arguments as editing_tools
from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.core import atomic_write as atomic, note_navigation as nav
from some_vault_some_mcp.core.split_storage import Storage
from some_vault_some_mcp.core.note_source import EditError, NoteLimits
from some_vault_some_mcp.server import build_server
from some_vault_some_mcp.notes import edit
from some_vault_some_mcp.tools import write


@pytest.mark.parametrize("writer", ["edit_note", "patch_note"])
async def test_preview_replay_reserves_revision_once(tmp_path, monkeypatch, writer):
    note = tmp_path / "a.md"
    note.write_bytes(b"a")
    server = build_server(VaultMcpConfig(vault_path=str(tmp_path), enable_note_editing=True), None)
    args = dict(path="a")
    if writer == "edit_note":
        args.update(old_string="a", new_string="é")
    else:
        args.update(patch="@@\n-a\n+é")
    size = sum(len(v.encode()) for v in args.values()) + 25
    monkeypatch.setattr(editing_tools, "MAX_ARGUMENT_BYTES", size - 1)
    rejected = await server.call_tool(writer, {**args, "dry_run": True})
    assert json.loads(rejected.content[0].text)["code"] == "LIMIT_EXCEEDED"
    assert note.read_bytes() == b"a"
    monkeypatch.setattr(editing_tools, "MAX_ARGUMENT_BYTES", size)
    result = await server.call_tool(writer, {**args, "dry_run": True})
    preview = json.loads(result.content[0].text)
    assert preview["kind"] == "preview"
    applied = await server.call_tool(writer, dict(args, expected_revision=preview["source_revision"]))
    assert json.loads(applied.content[0].text)["result_revision"] == preview["result_revision"]
    assert note.read_bytes() == "é".encode()


async def test_same_excerpt_and_refusal_at_budget_boundary(tmp_path):
    folder = "d" * 130
    (tmp_path / folder).mkdir()
    path = f"{folder}/{'x' * 135}.md"
    (tmp_path / path).write_bytes(b"x")
    for dry_run in (False, True):
        with pytest.raises(EditError) as exc:
            await edit.edit_note(str(tmp_path), path, "x", "b", limits=NoteLimits(512), dry_run=dry_run)
        assert exc.value.code == "LIMIT_EXCEEDED"
        assert (tmp_path / path).read_bytes() == b"x"
    (tmp_path / "a.md").write_bytes(b"a"*105)
    preview, applied = [await edit.edit_note(str(tmp_path), "a", "a"*105, "b",
                                             limits=NoteLimits(512), dry_run=flag) for flag in (True, False)]
    assert {**preview, "kind": "edited"} == applied


@pytest.mark.parametrize("targeted", [True, False])
async def test_failed_write_does_not_invalidate_pending_rewrite(tmp_path, monkeypatch, targeted):
    vault = str(tmp_path)
    (tmp_path / "a.md").write_bytes(b"target")
    ref = tmp_path / "0.md"
    ref.write_bytes(b"[[a]]")
    before = write._scan_note(vault, "0.md")
    renamed = asyncio.Event()
    move = write.exclusive_move

    def notify(*args):
        move(*args)
        renamed.set()

    def fail(*args, **kwargs):
        raise OSError("injected")

    monkeypatch.setattr(write, "exclusive_move", notify)
    async with asyncio.timeout(5):
        async with atomic.file_locks(str(ref)):
            task = asyncio.create_task(write.move_note(vault, "a", "b"))
            await renamed.wait()
            with monkeypatch.context() as patch:
                patch.setattr(Storage, "move_at", fail)
                with pytest.raises(OSError, match="injected"):
                    if targeted:
                        await atomic.atomic_replace_bytes(str(ref), b"new", lambda: None)
                    else:
                        await atomic.atomic_write(str(ref), "new")
            assert before == write._scan_note(vault, "0.md")
        assert (await task)["updated_referrers"] == ["0.md"]
    assert ref.read_bytes() == b"[[b]]"


@pytest.mark.parametrize("action", ["create", "append"])
@pytest.mark.parametrize("fallback", [False, True])
async def test_move_aborts_if_reference_added_during_scan(tmp_path, monkeypatch, action, fallback):
    vault = str(tmp_path)
    original = tmp_path / "a.md"
    original.write_bytes(b"source")
    other = tmp_path / "other.md"
    if action == "append":
        other.write_bytes(b"other")
    if fallback:
        real_stat = os.stat

        def stat(path, *args, **kwargs):
            info = real_stat(path, *args, **kwargs)
            if path == str(original):
                monkeypatch.setattr(os, "stat", real_stat)
                return os.stat_result((info.st_mode, 0, *info[2:]))
            return info

        monkeypatch.setattr(os, "stat", stat)

    async def interleave(scan):
        scan()
        other.write_bytes(b"[[a]]")

    monkeypatch.setattr(anyio.to_thread, "run_sync", interleave)
    with pytest.raises(ValueError, match="Retry the move"):
        await write.move_note(vault, "a", "b")
    assert original.read_bytes() == b"source" and not (tmp_path / "b.md").exists()


def test_no_hint_for_crossing_or_ambiguous_body(tmp_path):
    path = tmp_path / "a.md"
    path.write_bytes(b"# A\nfoo\n# B\nbar\n")
    hit, = nav.find_in_note(str(tmp_path), "a", "foo\n# B")["matches"]
    assert "section_id" not in hit
    path.write_bytes(b"---\r# YAML\r---\rtext")
    hit, = nav.find_in_note(str(tmp_path), "a", "text")["matches"]
    assert "section_id" not in hit


@pytest.mark.parametrize("budget", [12288, 32768, 65536])
def test_overlapping_lookup_work(tmp_path, monkeypatch, budget):
    (tmp_path / "a.md").write_text("é" + "a"*400000, encoding="utf8")
    original = nav._matches
    consumed = 0

    def count(*args):
        nonlocal consumed
        for span in original(*args):
            consumed += 1
            yield span

    monkeypatch.setattr(nav, "_matches", count)
    cursor = None
    for i in range(3):
        result = nav.find_in_note(str(tmp_path), "a", "a"*(budget//2-500), cursor=cursor,
                                  limits=NoteLimits(budget))
        hit, = result["matches"]
        assert hit["match_range"]["start_byte"] == 2+i
        cursor = result["next_cursor"]
        assert cursor and consumed <= 3*(i+1)


@pytest.mark.parametrize("line", [b"#\n", b"x\n"])
def test_dense_heading_lookup_skips_optional_scan(tmp_path, monkeypatch, line):
    (tmp_path / "a.md").write_bytes(b"# Title\n" + line * 200000)
    monkeypatch.setattr(nav, "_headings", lambda _: pytest.fail("unbounded hint scan"))
    page = nav.find_in_note(str(tmp_path), "a", "\n", context_lines=0)
    assert page["next_cursor"] and all("section_id" not in hit for hit in page["matches"])


def test_incremental_match_measurement(tmp_path, monkeypatch):
    (tmp_path / "one.md").write_bytes(b'x\n'*10000)
    measured = 0
    dumps = nav.json_text

    def counted(data):
        nonlocal measured
        if isinstance(data, dict):
            measured += len(data.get("matches", ()))
        return dumps(data)

    monkeypatch.setattr(nav, "json_text", counted)
    result = nav.find_in_note(str(tmp_path), "one", "x", context_lines=0, limits=NoteLimits(65536))
    assert len(result["matches"]) > 100
    assert measured <= 2*len(result["matches"])
