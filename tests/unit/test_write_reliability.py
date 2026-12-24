"""Regression checks for note mutation and reference preservation."""

import os
import stat
import sys
from types import SimpleNamespace

import pytest

from some_vault_some_mcp.core import atomic_write, indexer, note_navigation
from some_vault_some_mcp.core.embeddings import MockProvider
from some_vault_some_mcp.core.frontmatter import parse_frontmatter
from some_vault_some_mcp.core.note_source import EditError, read_snapshot
from some_vault_some_mcp.core.split_storage import Storage
from some_vault_some_mcp.tools import edit, links, write


async def test_trash_never_replaces_a_previous_copy(tmp_path, monkeypatch):
    vault = str(tmp_path)
    for content in ("one", "two", "three"):
        await write.create_note(vault, "dir/a", content)
        await write.delete_note(vault, "dir/a")
    trash = tmp_path / ".trash/dir"
    assert sorted(p.read_text() for p in trash.iterdir()) == ["one", "three", "two"]

    await write.create_note(vault, "dir/b", "four")
    native = Storage.move_at

    def race(store, src, name, dst, leaf, **options):
        (trash / leaf).write_bytes(b"concurrent")
        native(store, src, name, dst, leaf, **options)

    monkeypatch.setattr(Storage, "move_at", race)
    with pytest.raises(FileExistsError):
        await write.delete_note(vault, "dir/b")
    assert (tmp_path / "dir/b.md").read_bytes() == b"four"
    assert [p.read_bytes() for p in trash.glob("b*.md")] == [b"concurrent"] * 2


async def test_trash_refuses_reparse_parent(tmp_path, monkeypatch):
    note = tmp_path / "dir/a.md"
    note.parent.mkdir()
    note.write_bytes(b"keep")
    parent = tmp_path / ".trash/dir"
    parent.mkdir(parents=True)
    original = Storage.stat_at
    identity = parent.stat()

    def junction(store, directory, leaf):
        info = original(store, directory, leaf)
        if info is not None and os.path.samestat(info, identity):
            raise EditError("NEEDS_ATTENTION", "Preserve the journal and inspect the vault.")
        return info

    monkeypatch.setattr(Storage, "stat_at", junction)
    with pytest.raises(ValueError, match="INVALID_ARGUMENT"):
        await write.delete_note(str(tmp_path), "dir/a")
    assert note.read_bytes() == b"keep"


@pytest.mark.parametrize("bom", [b"", b"\xef\xbb\xbf"])
@pytest.mark.parametrize("nl", [b"\n", b"\r\n", b"\r"])
async def test_preserve_note_bytes(tmp_path, bom, nl):
    path = tmp_path / "x.md"
    header = bom + nl.join([b"---", b"tags: [keep] # comment", b"---", b""])
    body = nl + b"Body\r\nrest"
    path.write_bytes(header + body)
    args = str(tmp_path), "x"
    await write.append_to_note(*args, "new\nline")
    body += nl + b"new" + nl + b"line"
    assert path.read_bytes() == header + body
    await write.prepend_to_note(*args, "start")
    body = b"start" + nl + body
    assert path.read_bytes() == header + body
    await write.update_note_frontmatter(*args, {"status": "done"})
    raw = path.read_bytes()
    assert raw == header[:-3-len(nl)] + b"status: done" + nl + b"---" + nl + body
    assert parse_frontmatter(raw.decode())[0] == {"tags": ["keep"], "status": "done"}
    from some_vault_some_mcp.core.chunker import chunk_markdown
    row = chunk_markdown("x.md", raw.decode())[0]
    assert row["tags"] == ["keep"] and row["status"] == "done"
    assert raw[row["source_start_byte"]:].startswith(b"start")


async def test_mixed_header_and_unterminated_last_line(tmp_path):
    path = tmp_path / "x.md"
    path.write_bytes(b"---\rx: 1\r---\r\n\nBody")
    await write.update_note_frontmatter(str(tmp_path), "x", {"x": 2})
    assert path.read_bytes() == b"---\rx: 2\r---\r\n\nBody"
    path.write_bytes(b"---\r\nx: 1\r\n---")
    await write.prepend_to_note(str(tmp_path), "x", "new")
    assert path.read_bytes() == b"---\r\nx: 1\r\n---\r\nnew\r\n"


@pytest.mark.parametrize("fn,arg", [(write.prepend_to_note, "x"), (write.append_to_note, "x"),
                                    (write.update_note_frontmatter, {"x": 1})])
async def test_legacy_write_refuses_invalid_utf8_and_changed_file(tmp_path, monkeypatch, fn, arg):
    path = tmp_path / "x.md"
    path.write_bytes(b"broken \xff")
    with pytest.raises(ValueError, match="UTF-8"):
        await fn(str(tmp_path), "x", arg)
    assert path.read_bytes() == b"broken \xff"
    path.write_bytes(b"old")

    async def interleave(target, data, verify):
        path.write_bytes(b"concurrent")
        await atomic_write.atomic_replace_bytes(target, data, verify)

    monkeypatch.setattr(write, "atomic_replace_bytes", interleave)
    with pytest.raises(ValueError, match="changed"):
        await fn(str(tmp_path), "x", arg)
    assert path.read_bytes() == b"concurrent"


@pytest.mark.parametrize("original", [
    b"\xef\xbb\xbf---\rtitle: X\rBody",
    b"---\ntags: [keep]\n--- \nOriginal body\n---\nFooter\n",
    b"---\ntags: [keep]\n---\t\nOriginal body\n---\nFooter\n",
    b"\xef\xbb\xbf---\ntitle: Work\n...\n# Important notes\n## Tasks\n---\nKeep me\n",
    b"---\rtitle: Work\r... # end\r# Important notes\r---\rKeep me\r",
])
async def test_ambiguous_metadata_refused(tmp_path, original):
    path = tmp_path / "x.md"
    path.write_bytes(original)
    with pytest.raises(ValueError):
        await write.prepend_to_note(str(tmp_path), "x", "text")
    with pytest.raises(ValueError):
        await write.update_note_frontmatter(str(tmp_path), "x", {"x": 1})
    assert path.read_bytes() == original


@pytest.mark.parametrize("block", [
    "<!--\n# Archived\n-->", "<!--\n# Archived", "<pre>\n# Archived\n</pre>",
    "- <!--\n  # Archived\n  -->", "> 1. <!--\n  # Archived\n  -->",
])
async def test_html_never_authorizes_a_section_edit(tmp_path, block):
    from some_vault_some_mcp.core.note_pages import page

    path = tmp_path / "x.md"
    raw = ("# Work\n" + block + "\nLive task\n# Next\n").replace("\n", "\r\n").encode()
    path.write_bytes(raw)
    snap = read_snapshot(str(tmp_path), "x")
    with pytest.raises(EditError, match="sections"):
        page(snap, mode="outline")
    hit, = note_navigation.find_in_note(str(tmp_path), "x", "Live task")["matches"]
    assert "section_id" not in hit
    for selector in [dict(section="Archived"), dict(section_id="s-0002", expected_revision=snap.revision)]:
        with pytest.raises(EditError) as exc:
            await edit.edit_note(str(tmp_path), "x", "Live task", "Done", **selector)
        assert exc.value.code == "UNSUPPORTED_STRUCTURE"
        assert path.read_bytes() == raw
    await edit.edit_note(str(tmp_path), "x", "Live task", "Done")
    assert path.read_bytes() == raw.replace(b"Live task", b"Done")


def test_section_hints_follow_markdownit_nul_normalization(tmp_path):
    path = tmp_path / "x.md"
    path.write_bytes(b"# Work\n<custom title=test\0>\n# Archived\n\nLive task\n# Next\n")
    hit, = note_navigation.find_in_note(str(tmp_path), "x", "Live task")["matches"]
    assert "section_id" not in hit


def test_html_in_code_and_inline_tags_allow_real_sections(tmp_path):
    path = tmp_path / "x.md"
    path.write_bytes(b"# Work\n~~~\n<!--\n# Archived\n~~~\n<b>text</b>\n1 < 2\n" + b"# Work\n" * 4000)
    assert sum(1 for h in note_navigation._headings(read_snapshot(str(tmp_path), "x"))) == 4001


def test_rebuilding_html_note_drops_unsafe_section_ids(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "x.md").write_bytes(b"# Work\n<!--\n# Archived\n-->\nLive task\n")
    db = str(tmp_path / "db")
    indexer.full_index(str(vault), db, MockProvider())
    rows = indexer.resolve_active_table(db)[1].to_arrow().to_pylist()
    assert rows and all(r["section_id"] is None for r in rows)


@pytest.mark.parametrize("existing,content", [
    ("Archive/Work.md", b"original"),
    ("Archive/other.md", b"---\naliases: [Work]\n---\ninvalid \xff"),
    ("Archive/other.md", b"---\r\naliases: [Work]\r\n#" + b"x" * 65513 + b"\r\n---\r\nbody"),
], ids=["basename", "invalid-body-alias", "long-crlf-alias"])
async def test_move_refuses_capture_before_rename(tmp_path, existing, content):
    vault = str(tmp_path)
    (tmp_path / "Archive").mkdir()
    (tmp_path / existing).write_bytes(content)
    await write.create_note(vault, "inbox/idea", "mine")
    await write.create_note(vault, "inbox/ref", "[[Work]]")
    assert links.get_outlinks(vault, "inbox/ref")["valid"][0]["resolved_path"] == existing
    with pytest.raises(ValueError, match="redirect"):
        await write.move_note(vault, "inbox/idea", "Work")
    assert (tmp_path / "inbox/idea.md").read_bytes() == b"mine"
    assert (tmp_path / "inbox/ref.md").read_bytes() == b"[[Work]]"
    assert (tmp_path / existing).read_bytes() == content
    assert not (tmp_path / "Work.md").exists()
    await write.move_note(vault, "inbox/idea", "Work", update_links=False)
    assert (tmp_path / "Work.md").read_bytes() == b"mine"


async def test_moved_note_cannot_switch_its_own_outlinks(tmp_path):
    vault = str(tmp_path)
    for folder in ("A", "B"):
        await write.create_note(vault, folder + "/Doc", folder)
    await write.create_note(vault, "A/Readme", "[[Doc]]")
    with pytest.raises(ValueError, match="redirect"):
        await write.move_note(vault, "A/Readme", "B/Readme")
    assert (tmp_path / "A/Readme.md").read_bytes() == b"[[Doc]]"


@pytest.mark.parametrize("dest", ["new", "Old"])
async def test_move_updates_self_last_with_anchors_and_code(tmp_path, dest):
    source = tmp_path / "old.md"
    original = b"\xef\xbb\xbf# Section\r\n![[ old#Section | here ]] [[old^block]] [[#Section]] \x60[[old]]\x60"
    source.write_bytes(original)
    (tmp_path / "ref.md").write_bytes(b"[[old]]")
    result = await write.move_note(str(tmp_path), "old", dest)
    assert result["updated_referrers"] == ["ref.md", dest + ".md"]
    assert not result["failed_referrers"]
    assert (tmp_path / (dest + ".md")).read_bytes() == original.replace(b"old", dest.encode(), 2)
    assert (tmp_path / "ref.md").read_bytes() == f"[[{dest}]]".encode()


async def test_move_reports_concurrent_change_before_self_rewrite(tmp_path, monkeypatch):
    (tmp_path / "old.md").write_bytes(b"[[old]]")
    new = tmp_path / "new.md"

    async def interleave(target, data, verify):
        new.write_bytes(b"changed")
        await atomic_write.atomic_replace_bytes(target, data, verify)

    monkeypatch.setattr(write, "atomic_replace_bytes", interleave)
    result = await write.move_note(str(tmp_path), "old", "new")
    assert [f["path"] for f in result["failed_referrers"]] == ["new.md"]
    assert new.read_bytes() == b"changed"


@pytest.mark.parametrize("shared", ["old", "ref"])
async def test_move_rejects_shared_file_paths(tmp_path, shared):
    vault = str(tmp_path)
    for folder in ("A", "B"):
        await write.create_note(vault, folder + "/old", folder)
    await write.create_note(vault, "B/ref", "[[old]]")
    link = tmp_path / "A" / (shared + ".md")
    if shared == "old":
        link = tmp_path / "A/alias.md"
    try:
        link.symlink_to(tmp_path / ("A/old.md" if shared == "old" else "B/ref.md"))
    except OSError as exc:
        pytest.skip(f"symlink unavailable: {exc}")
    with pytest.raises(ValueError, match="shared|source"):
        await write.move_note(vault, "A/old", "A/new")
    assert (tmp_path / "A/old.md").read_bytes() == b"A"
    assert (tmp_path / "B/ref.md").read_bytes() == b"[[old]]"
    assert link.is_symlink()


async def test_move_refuses_incomplete_scan(tmp_path, monkeypatch):
    (tmp_path / "old.md").write_bytes(b"target")
    directory = tmp_path / "unreadable"
    directory.mkdir()
    (directory / "ref.md").write_bytes(b"[[old]]")
    scandir = os.scandir

    def deny(path):
        if str(path) == str(directory):
            raise PermissionError
        return scandir(path)

    monkeypatch.setattr(os, "scandir", deny)
    with pytest.raises(ValueError, match="scan"):
        await write.move_note(str(tmp_path), "old", "new")
    assert (tmp_path / "old.md").exists()


@pytest.mark.parametrize("linked", [False, True])
async def test_move_same_timestamp_reloads_aliases(tmp_path, monkeypatch, linked):
    root = tmp_path / "vault"
    root.mkdir()
    vault = str(root)
    if linked:
        link = tmp_path / "linked"
        try:
            link.symlink_to(root, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"symlink unavailable: {exc}")
        vault = str(link)
    for name, alias in [("B", "Alpha"), ("A", "Beta")]:
        await write.create_note(vault, name, "body", {"aliases": [alias]})
        os.utime(root / (name + ".md"), (123456, 123456))
    await write.create_note(vault, "ref", "[[Alpha]] [[Beta]]")

    real_stat = type(root).stat

    def same_stamp(path, *args, **kwargs):
        info = real_stat(path, *args, **kwargs)
        if path.suffix != ".md" or not kwargs.get("follow_symlinks", True):
            return info
        return SimpleNamespace(st_mode=info.st_mode, st_dev=info.st_dev, st_ino=0, st_nlink=info.st_nlink,
                               st_mtime_ns=0, st_ctime_ns=0)

    def targets():
        with monkeypatch.context() as context:
            if linked:
                context.setattr(type(root), "stat", same_stamp)
            return [r["resolved_path"] for r in links.get_outlinks(vault, "ref")["valid"]]

    assert targets() == ["B.md", "A.md"]
    await write.move_note(vault, "B", "0")
    await write.move_note(vault, "A", "B")
    assert targets() == ["0.md", "B.md"]

    if linked:
        # A linked note can point to a target outside the discoverable graph.
        await write.create_note(vault, ".hidden/data", "body", {"aliases": ["Alpha"]})
        (root / "Z.md").symlink_to(root / ".hidden/data.md")
        assert targets() == ["Z.md", "B.md"]
        with pytest.raises(ValueError, match="Unsafe|offline or redirected"):
            await write.update_note_frontmatter(vault, "Z", {"aliases": ["Other"]})
        await write.update_note_frontmatter(vault, ".hidden/data", {"aliases": ["Other"]})
        assert targets() == ["0.md", "B.md"]


async def test_trash_native_failure_leaves_source(tmp_path, monkeypatch):
    path = tmp_path / "file.md"
    path.write_bytes(b"original")
    generation = atomic_write.file_generation(str(path))

    def unavailable(*args, **kwargs):
        raise OSError("unsupported")

    monkeypatch.setattr(Storage, "move_at", unavailable)
    with pytest.raises(OSError, match="unsupported"):
        await write.delete_note(str(tmp_path), "file")
    assert path.read_bytes() == b"original"
    assert atomic_write.file_generation(str(path)) == generation


async def test_leading_blank_line_after_bare_cr(tmp_path):
    path = tmp_path / "x.md"
    path.write_bytes(b"one\ntwo\r")
    await write.append_to_note(str(tmp_path), "x", "\nnew")
    assert path.read_bytes() == b"one\ntwo\r\n\nnew"
    path.write_bytes(b"---\nx: 1\n---\rBody")
    await write.prepend_to_note(str(tmp_path), "x", "\nnew")
    assert path.read_bytes() == b"---\nx: 1\n---\r\n\nnew\nBody"


@pytest.mark.parametrize("fn", [write.append_to_note, write.prepend_to_note])
@pytest.mark.parametrize("last", [b"", b"\r"])
async def test_write_checks_final_fence_newline(tmp_path, fn, last):
    from some_vault_some_mcp.core.frontmatter import MAX_FRONTMATTER_BYTES

    path = tmp_path / "x.md"
    header = b"---\n#" + b"x" * (MAX_FRONTMATTER_BYTES - 9 - len(last)) + b"\n---" + last
    content = "\nmore" if last else "more"
    path.write_bytes(header)
    with pytest.raises(ValueError, match="boundary"):
        await fn(str(tmp_path), "x", content)
    assert path.read_bytes() == header
    path.write_bytes(header.replace(b"xx", b"x", 1))
    await fn(str(tmp_path), "x", content)
    assert write.body_offset(path.read_bytes()) == MAX_FRONTMATTER_BYTES
    assert path.read_bytes()[MAX_FRONTMATTER_BYTES:].startswith(content.encode())


@pytest.mark.parametrize("updates", [True, False])
@pytest.mark.parametrize("dest", ["dest", "missing/../dest"])
async def test_move_cannot_follow_a_destination_link(tmp_path, updates, dest):
    source = tmp_path / "old.md"
    source.write_bytes(b"old")
    other = tmp_path / "B/else.md"
    other.parent.mkdir()
    other.write_bytes(b"other")
    try:
        (tmp_path / "dest.md").symlink_to(other)
    except OSError as exc:
        pytest.skip(f"symlink unavailable: {exc}")
    with pytest.raises((FileExistsError, ValueError)):
        await write.move_note(str(tmp_path), "old", dest, update_links=updates)
    assert source.read_bytes() == b"old" and other.read_bytes() == b"other"
    assert not (other.parent / "dest.md").exists()


async def test_md_directory_cannot_capture_a_link(tmp_path):
    vault = str(tmp_path)
    await write.create_note(vault, "Archive/Work", "old")
    await write.create_note(vault, "idea", "new")
    await write.create_note(vault, "ref", "[[Work]]")
    await write.move_note(vault, "idea", "Work.md/idea")
    assert links.get_outlinks(vault, "ref")["valid"][0]["resolved_path"] == "Archive/Work.md"


async def test_self_rewrite_refuses_duplicate_yaml_keys(tmp_path):
    original = b"---\n'[[old]]': keep old\n'[[new]]': keep new\n---\nBody"
    (tmp_path / "old.md").write_bytes(original)
    result = await write.move_note(str(tmp_path), "old", "new")
    assert [entry["path"] for entry in result["failed_referrers"]] == ["new.md"]
    assert (tmp_path / "new.md").read_bytes() == original


@pytest.mark.parametrize(("alias", "actual", "inode"), [
    ("REF", "ref", 2),
    ("réf", "re\u0301f", 0),
])
def test_shared_target_with_different_spellings(alias, actual, inode):
    note = write._ScannedNote
    scanned = {
        "A/old.md": note("/v/A/old.md", b"A", (1, 1, 1, 1)),
        "A/ref.md": note(f"/v/B/{alias}.md", b"[[old]]", (1, inode, 1, 1)),
        "B/old.md": note("/v/B/old.md", b"B", (1, 3, 1, 1)),
        f"B/{actual}.md": note(f"/v/B/{actual}.md", b"[[old]]", (1, inode, 1, 1)),
    }
    with pytest.raises(ValueError, match="shared"):
        write._plan_links("/v", scanned, "B/old.md", "B/new.md", [], [])


async def test_move_refuses_unresolvable_note(tmp_path, monkeypatch):
    await write.create_note(str(tmp_path), "old", "target")
    ref = tmp_path / "ref.md"
    ref.write_bytes(b"[[old]]")
    resolve = type(ref).resolve

    def fail(path, *args, **kwargs):
        if path == ref:
            raise OSError("unavailable")
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(type(ref), "resolve", fail)
    with pytest.raises(ValueError, match="scan"):
        await write.move_note(str(tmp_path), "old", "new")
    assert (tmp_path / "old.md").exists()


async def test_move_checks_directory_spelling_before_projecting_aliases(tmp_path, monkeypatch):
    vault = str(tmp_path)
    for name in ("A/Source", "a2/Other"):
        await write.create_note(vault, name, "body", {"aliases": ["shared"]})
    await write.create_note(vault, "ref", "[[shared]]")
    (tmp_path / "Z").mkdir()
    listdir = os.listdir

    def actual_spelling(path):
        names = listdir(path)
        return ["z" if name == "Z" else name for name in names] if path == tmp_path else names

    monkeypatch.setattr(os, "listdir", actual_spelling)
    with pytest.raises(ValueError, match="exact spelling"):
        await write.move_note(vault, "A/Source", "Z/Source")
    assert (tmp_path / "A/Source.md").exists()
    assert links.get_outlinks(vault, "ref")["valid"][0]["resolved_path"] == "a2/Other.md"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX named pipes only")
def test_move_scan_ignores_nonregular_files(tmp_path):
    from some_vault_some_mcp.core.paths import walk_vault

    os.mkfifo(tmp_path / "pipe.md")
    (tmp_path / "folder").mkdir()
    (tmp_path / "dir.md").symlink_to(tmp_path / "folder")
    (tmp_path / "note.md").write_bytes(b"body")
    assert write._move_paths(str(tmp_path)) == walk_vault(str(tmp_path)) == ["note.md"]


async def test_trash_retains_extension_for_dot_md(tmp_path):
    for text in ("one", "two"):
        await write.create_note(str(tmp_path), "dir/.md", text)
        await write.delete_note(str(tmp_path), "dir/.md")
    assert sorted(p.read_text() for p in (tmp_path / ".trash/dir").glob("*.md")) == ["one", "two"]


async def test_move_compares_extensionless_names_like_the_resolver(tmp_path):
    vault = str(tmp_path)
    await write.create_note(vault, "ΟΣ", "other")
    await write.create_note(vault, "old", "original")
    await write.create_note(vault, "ref", "[[old]]")
    with pytest.raises(ValueError, match="wikilinks ambiguous"):
        await write.move_note(vault, "old", "ος")
    assert (tmp_path / "old.md").read_bytes() == b"original"
    assert (tmp_path / "ref.md").read_bytes() == b"[[old]]"
    assert links.get_outlinks(vault, "ref")["valid"][0]["resolved_path"] == "old.md"


async def test_self_rewrite_leaves_yaml_sequences_intact(tmp_path):
    raw = b"---\nyears: [[2025, 2026]]\n---\nBody"
    (tmp_path / "2025, 2026.md").write_bytes(raw)
    result = await write.move_note(str(tmp_path), "2025, 2026", "Archive")
    assert [item["path"] for item in result["failed_referrers"]] == ["Archive.md"]
    assert (tmp_path / "Archive.md").read_bytes() == raw


async def test_case_only_move_uses_discovered_source_spelling(tmp_path, monkeypatch):
    source = tmp_path / "Some.md"
    source.write_bytes(b"body")
    destination = tmp_path / "some.md"
    real_stat = os.stat

    def insensitive_stat(path, *args, **kwargs):
        if str(path) == str(destination) and kwargs.get("follow_symlinks", True):
            path = source
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", insensitive_stat)
    await write.move_note(str(tmp_path), "some", "some")
    assert [p.name for p in tmp_path.iterdir()] == ["some.md"]


async def test_move_cannot_substitute_a_discoverable_hard_link(tmp_path):
    requested = tmp_path / "Note.MD"
    other = tmp_path / "Note.md"
    requested.write_bytes(b"body")
    if other.exists():
        pytest.skip("requires distinct case-sensitive directory entries")
    other.hardlink_to(requested)
    with pytest.raises(ValueError, match="source"):
        await write.move_note(str(tmp_path), "Note.MD", "new")
    assert requested.read_bytes() == other.read_bytes() == b"body"
    assert not (tmp_path / "new.md").exists()


@pytest.mark.parametrize("tool,args", [
    ("append_to_note", {"content": "end"}),
    ("prepend_to_note", {"content": "start"}),
    ("update_frontmatter", {"properties": '{"title": "New"}'}),
])
async def test_public_write_reports_invalid_utf8(tmp_path, tool, args):
    from some_vault_some_mcp.config import VaultMcpConfig
    from some_vault_some_mcp.server import build_server

    path = tmp_path / "bad.md"
    path.write_bytes(b"keep\xff")
    server = build_server(VaultMcpConfig(vault_path=str(tmp_path)), None)
    result = await server.call_tool(tool, {"path": "bad", **args})
    assert "UTF-8" in result.content[0].text
    assert path.read_bytes() == b"keep\xff"


async def test_trash_refuses_source_without_file_id(tmp_path, monkeypatch):
    (tmp_path / ".trash").mkdir()
    old = tmp_path / ".trash/note.md"
    old.write_bytes(b"old")
    source = tmp_path / "note.md"
    source.write_bytes(b"current")
    original = Storage.stat_at

    def zero_inode(store, parent, leaf):
        info = original(store, parent, leaf)
        if leaf == "note.md" and info is not None:
            return os.stat_result((info.st_mode, 0, *info[2:]))
        return info

    monkeypatch.setattr(Storage, "stat_at", zero_inode)
    with pytest.raises(ValueError, match="regular"):
        await write.delete_note(str(tmp_path), "note")
    assert old.read_bytes() == b"old"
    assert source.read_bytes() == b"current"


def test_walk_keeps_readable_notes_on_stat_failure(tmp_path, monkeypatch):
    from some_vault_some_mcp.core.vault_cache import read_all

    note = tmp_path / "denied.md"
    note.write_bytes(b"unavailable")
    (tmp_path / "ok.md").write_bytes(b"hello")
    original = type(note).stat

    def denied(path, *args, **kwargs):
        if path == note:
            raise PermissionError
        return original(path, *args, **kwargs)

    monkeypatch.setattr(type(note), "stat", denied)
    assert read_all(str(tmp_path)) == (["ok.md"], {"ok.md": "hello"})


@pytest.mark.skipif(os.name == "nt", reason="requires symlink support")
def test_move_scan_refuses_unreadable_mixed_case_markdown(tmp_path):
    (tmp_path / "dangling.MD").symlink_to("missing")
    (tmp_path / "note.md").write_bytes(b"body")
    with pytest.raises(ValueError, match="Cannot scan"):
        write._move_paths(str(tmp_path))


@pytest.mark.parametrize("bom", [b"", b"\xef\xbb\xbf"])
@pytest.mark.parametrize(("fn", "arg", "expected"), [
    (write.append_to_note, "a", b"\na"),
    (write.prepend_to_note, "a", b"a\n"),
    (write.update_note_frontmatter, {"title": "Work"}, b"---\ntitle: Work\n---\n"),
])
async def test_empty_note_and_publication_failure(tmp_path, monkeypatch, bom, fn, arg, expected):
    path = tmp_path / "empty.md"
    path.write_bytes(bom)

    def fail(*args, **kwargs):
        raise OSError("publication failed")

    with monkeypatch.context() as context:
        context.setattr(Storage, "move_at", fail)
        with pytest.raises(OSError, match="publication failed"):
            await fn(str(tmp_path), "empty", arg)
    assert path.read_bytes() == bom
    await fn(str(tmp_path), "empty", arg)
    assert path.read_bytes() == bom + expected


async def test_zero_file_ids_cannot_turn_a_directory_collision_into_success(tmp_path, monkeypatch):
    from some_vault_some_mcp.core.exclusive_move import exclusive_move

    vault = str(tmp_path)
    await write.create_note(vault, "A/Foo", "source")
    await write.create_note(vault, "ref", "[[A/Foo]]")
    source = tmp_path / "A/Foo.md"
    dest = tmp_path / "B/Foo.md"
    dest.mkdir(parents=True)
    child = dest / "child.md"
    child.write_bytes(b"keep")

    def without_id(fn):
        def masked(*args, **kwargs):
            info = fn(*args, **kwargs)
            values, extra_fields = info.__reduce__()[1]
            return os.stat_result((values[0], 0, *values[2:]), extra_fields)
        return masked

    with monkeypatch.context() as context:
        for name in ("stat", "lstat", "fstat"):
            context.setattr(os, name, without_id(getattr(os, name)))
        with pytest.raises(OSError):
            exclusive_move(source, dest, tmp_path)
        # APFS spelling verification refuses a missing root ID before checking the leaf.
        missing = sys.platform == "darwin"
        with pytest.raises(ValueError if missing else FileExistsError,
                           match="identity is unavailable" if missing else None):
            await write.move_note(vault, "A/Foo", "B/Foo")
        reason = "identity is unavailable" if missing else "regular"
        with pytest.raises(ValueError, match=reason):
            await write.delete_note(vault, "B/Foo")
        with pytest.raises(ValueError, match=reason):
            await write.move_note(vault, "B/Foo", "C", update_links=False)
    assert source.read_bytes() == b"source"
    assert child.read_bytes() == b"keep"
    assert (tmp_path / "ref.md").read_bytes() == b"[[A/Foo]]"


async def test_move_respects_root_note_with_uppercase_extension(tmp_path):
    (tmp_path / "project").mkdir()
    (tmp_path / "old.MD").write_text("root")
    (tmp_path / "project/old.md").write_text("nested")
    referrer = tmp_path / "ref.md"
    referrer.write_text("[[old]]")
    assert links.get_outlinks(str(tmp_path), "ref")["valid"][0]["resolved_path"] == "old.MD"
    await write.move_note(str(tmp_path), "project/old.md", "new.md")
    assert referrer.read_text() == "[[old]]"


async def test_move_refuses_case_colliding_source_before_rewriting(tmp_path):
    (tmp_path / "Task.MD").write_text("upper")
    if (tmp_path / "Task.md").exists():
        pytest.skip("requires case-sensitive filenames")
    (tmp_path / "Task.md").write_text("lower")
    referrer = tmp_path / "ref.md"
    referrer.write_text("[[Task.md]]")
    with pytest.raises(ValueError, match="source"):
        await write.move_note(str(tmp_path), "Task.MD", "Archive.md")
    assert referrer.read_text() == "[[Task.md]]"
    assert (tmp_path / "Task.MD").read_text() == "upper"
    assert not (tmp_path / "Archive.md").exists()
    assert links.get_outlinks(str(tmp_path), "ref")["valid"][0]["resolved_path"] == "Task.md"
