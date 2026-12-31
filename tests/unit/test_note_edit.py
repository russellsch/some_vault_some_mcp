"""Exact edits, guarded writes and shared patch integration."""

import asyncio
import os
from pathlib import Path

import pytest

from some_vault_some_mcp.core.note_source import EditError, MAX_SOURCE, revision, wire_revision
from some_vault_some_mcp.mcp.responses import fits
from some_vault_some_mcp.notes import edit


@pytest.mark.parametrize("raw,old,new,options,expected", [
    (b"unchanged same same", "same", "yes", {"replace_all": True}, b"unchanged yes yes"),
    (b"aaa", "a", "aa", {"replace_all": True}, b"aaaaaa"),
    (b"a\nb\na\nb", "a\nb", "z", {"line": 3}, b"a\nb\nz"),
    (b"one\n\nthree", "\n", "!", {"line": 2}, b"one\n!three"),
    (b"\xef\xbb\xbf---\r\ntitle: Z\r\n---\r\n\r\n  Z\t\r\nend", "Z\t\nend", "Ω\n✓", {"line": 5},
     "\ufeff---\r\ntitle: Z\r\n---\r\n\r\n  Ω\r\n✓".encode()),
    (b"# A\nitem\n## Child\nitem\n# B\nitem", "item", "done", {"section": "A", "replace_all": True},
     b"# A\ndone\n## Child\ndone\n# B\nitem"),
    (b"first\nnext", "first", "first\nmore", {}, b"first\nmore\nnext"),
    (b"remove", "remove", "", {}, b""),
    (b"same", "same", "same", {}, b"same"),
    (b"```\n a \n```", " a ", " b ", {}, b"```\n b \n```"),
])
async def test_edit_bytes(tmp_path, raw, old, new, options, expected):
    path = tmp_path / "A.md"
    path.write_bytes(raw)
    args = str(tmp_path), "A", old, new
    before = path.stat()
    preview = await edit.edit_note(*args, dry_run=True, **options)
    assert preview["kind"] == ("preview" if expected != raw else "unchanged")
    assert preview["source_revision"] == wire_revision(raw)
    assert preview["result_revision"] == wire_revision(expected)
    assert path.read_bytes() == raw and before.st_ino == path.stat().st_ino
    outcome = await edit.edit_note(*args, expected_revision=preview["source_revision"], **options)
    assert outcome == {**preview, "kind": "edited" if expected != raw else "unchanged"}
    assert path.read_bytes() == expected
    if expected == raw:
        assert path.stat().st_ino == before.st_ino
    else:
        with pytest.raises(EditError) as exc:
            await edit.edit_note(*args, expected_revision=preview["source_revision"], dry_run=True, **options)
        assert exc.value.code == "STALE_REVISION"
        assert exc.value.extras["current_revision"] == wire_revision(expected)


@pytest.mark.parametrize("raw,old,new,options,code", [
    (b"aaa", "aa", "", {}, "AMBIGUOUS_MATCH"),
    (b"aaa", "aa", "", {"replace_all": True}, "OVERLAP"),
    (b"xx\nx", "x", "", {"line": 1}, "AMBIGUOUS_MATCH"),
    (b"x\ny", "y", "", {"line": 1}, "NO_MATCH"),
    (b"x", "x", "", {"line": 0}, "INVALID_ARGUMENT"),
    (b"x", "x", "", {"line": 1, "replace_all": True}, "INVALID_ARGUMENT"),
    (b"", "", "x", {}, "INVALID_ARGUMENT"),
    (b"x", "x", "y", {"section_id":"s-0001"}, "INVALID_ARGUMENT"),
    (b"# A\nx\n# B\ny", "x\n# B", "y", {"section":"A"}, "NO_MATCH"),
    (b"x\r\ny\n", "x", "y", {}, "UNSUPPORTED_SOURCE"),
    (b"x\x00", "x", "y", {}, "UNSUPPORTED_SOURCE"),
    (b"x\xff", "x", "y", {}, "INVALID_UTF8"),
    (b"---\nx\n---\nbody", "x", "y", {}, "NO_MATCH"),
    (b"---\nx", "x", "y", {}, "PROTECTED_FRONTMATTER"),
    (b"x---\nx\n---", "x---", "---", {}, "PROTECTED_FRONTMATTER"),
    (b"x", "x", "\ufeffx", {}, "PROTECTED_FRONTMATTER"),
    pytest.param(b"---\n" + b"t\n" * 510 + b"---\nx", "x", "y", {}, "PROTECTED_FRONTMATTER",
                 id="frontmatter-line-limit"),
    pytest.param(b"x" * 100001, "x", "y", {"replace_all": True}, "LIMIT_EXCEEDED",
                 id="match-count-limit"),
    pytest.param(b"abcd" * 4096, "a", "x" * 2048, {"replace_all": True}, "LIMIT_EXCEEDED",
                 id="replacement-size-limit"),
    pytest.param(b"x" * (MAX_SOURCE + 1), "x", "y", {}, "LIMIT_EXCEEDED",
                 id="source-size-limit"),
])
async def test_refusals_leave_original(tmp_path, raw, old, new, options, code):
    path = tmp_path / "A.md"
    path.write_bytes(raw)
    for dry in [True, False]:
        with pytest.raises(EditError) as exc:
            await edit.edit_note(str(tmp_path), "A", old, new, dry_run=dry, **options)
        assert exc.value.code == code
        assert path.read_bytes() == raw and list(tmp_path.iterdir()) == [path]


async def test_paths_are_literal_and_local(tmp_path):
    folder = tmp_path / "nested"
    folder.mkdir()
    target = folder / "note.md"
    target.write_bytes(b"one")
    alias = tmp_path / "alias.md"
    alias.symlink_to(target)
    (tmp_path / "link").symlink_to(folder, target_is_directory=True)
    for path in ["note", "alias", "link/note", "../note", "nested/../nested/note", str(target),
                 ".trash/note", ".git/note", ".obsidian/note", "X:/notes", "note\x00"]:
        with pytest.raises(EditError):
            await edit.edit_note(str(tmp_path), path, "one", "two")
    (tmp_path / "hard.md").hardlink_to(target)
    with pytest.raises(EditError):
        await edit.edit_note(str(tmp_path), "nested/note", "one", "two")
    assert target.read_bytes() == b"one"


async def test_patch_atomicity_and_conflicts(tmp_path, monkeypatch):
    path = tmp_path / "task.md"
    path.write_bytes(b"---\na: 1\n---\n\nA\nB\nC")
    real = edit.atomic_replace_bytes
    calls = []

    async def record(*args):
        calls.append(args[0])
        await real(*args)

    monkeypatch.setattr(edit, "atomic_replace_bytes", record)
    with pytest.raises(EditError) as exc:
        await edit.patch_note(str(tmp_path), "task", "@@\n-A\n+X\n@@\n-Z\n+Y")
    assert exc.value.extras["hunk"] == 2
    patch = "@@\n-A\n+X\n@@\n-C\n+Y"
    preview = await edit.patch_note(str(tmp_path), "task", patch, dry_run=True)
    assert not calls
    actual = await edit.patch_note(str(tmp_path), "task", patch, expected_revision=preview["source_revision"])
    assert calls == [str(path)]
    assert actual["result_revision"] == preview["result_revision"]
    assert path.read_bytes() == b"---\na: 1\n---\n\nX\nB\nY"

    async def interrupt(full_path, content, verify):
        Path(full_path).write_bytes(b"another writer")
        await real(full_path, content, verify)

    monkeypatch.setattr(edit, "atomic_replace_bytes", interrupt)
    with pytest.raises(EditError) as exc:
        await edit.edit_note(str(tmp_path), "task", "Y", "Z")
    assert exc.value.code == "STALE_REVISION"
    assert path.read_bytes() == b"another writer"
    assert list(tmp_path.iterdir()) == [path]


async def test_concurrent_and_bounded(tmp_path):
    path = tmp_path / "task.md"
    before = b"x" * 400
    path.write_bytes(before)
    results = await asyncio.gather(*(
        edit.edit_note(str(tmp_path), "task", "x", "\x01"*256, replace_all=True, expected_revision=revision(before))
        for _ in range(2)), return_exceptions=True)
    ok, = [r for r in results if isinstance(r, dict)]
    conflict, = [r for r in results if isinstance(r, EditError)]
    assert fits(ok) and ok["truncated"] and ok["count"] == 400
    assert conflict.code == "STALE_REVISION"



@pytest.mark.skipif(os.name == "nt", reason="Backslash is a path separator on Windows")
async def test_posix_literal_backslash_targets_only_one_note(tmp_path):
    literal = tmp_path / r"folder\A.md"
    nested = tmp_path / "folder" / "A.md"
    nested.parent.mkdir()
    literal.write_bytes(b"same")
    nested.write_bytes(b"same")
    result = await edit.edit_note(str(tmp_path), literal.name, "same", "changed")
    assert result["resolved_path"] == literal.name
    assert literal.read_bytes() == b"changed" and nested.read_bytes() == b"same"


async def test_ambiguous_patch_hints_include_metadata_lines(tmp_path):
    path = tmp_path / "note.md"
    path.write_bytes(b"---\nx: y\n---\nA\nB\nA")
    with pytest.raises(EditError) as exc:
        await edit.patch_note(str(tmp_path), "note", "@@\n-A\n+Z")
    assert exc.value.code == "AMBIGUOUS_MATCH"
    assert [item["line"] for item in exc.value.extras["candidates"]] == [4, 6]
