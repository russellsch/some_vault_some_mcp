"""Unit tests for wikilink extractor and resolver."""

import pytest

from some_vault_some_mcp.core.wikilinks import build_canvas_index, extract_wikilinks, resolve_wikilink


def test_extract_simple():
    content = "See [[note-a]] and [[note-b]]."
    links = extract_wikilinks(content)
    targets = [l["target"] for l in links]
    assert "note-a" in targets
    assert "note-b" in targets


def test_extract_embed():
    content = "![[image.png]]"
    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0]["is_embed"] is True
    assert links[0]["target"] == "image.png"


def test_extract_with_display_text():
    content = "[[note|Display Text]]"
    links = extract_wikilinks(content)
    assert links[0]["target"] == "note"
    assert links[0]["display_text"] == "Display Text"


def test_extract_skips_code_block():
    content = "```\n[[in-code-block]]\n```\n[[outside]]"
    links = extract_wikilinks(content)
    targets = [l["target"] for l in links]
    assert "in-code-block" not in targets
    assert "outside" in targets


def test_extract_skips_inline_code():
    content = "`[[inline-code]]` and [[real-link]]"
    links = extract_wikilinks(content)
    targets = [l["target"] for l in links]
    assert "real-link" in targets


def test_resolve_exact_match():
    notes = ["folder/note.md", "other.md"]
    result = resolve_wikilink("folder/note", "source.md", notes)
    assert result == "folder/note.md"


def test_resolve_basename():
    notes = ["folder/note.md", "other.md"]
    result = resolve_wikilink("note", "source.md", notes)
    assert result == "folder/note.md"


def test_resolve_case_insensitive():
    notes = ["Folder/Note.md"]
    result = resolve_wikilink("note", "source.md", notes)
    assert result == "Folder/Note.md"


def test_resolve_alias():
    alias_map = {"my alias": "folder/note.md"}
    result = resolve_wikilink("my alias", "source.md", ["folder/note.md"], alias_map)
    assert result == "folder/note.md"


def test_resolve_not_found():
    result = resolve_wikilink("nonexistent", "source.md", ["other.md"])
    assert result is None


def test_resolve_strips_heading():
    notes = ["note.md"]
    result = resolve_wikilink("note#heading", "source.md", notes)
    assert result == "note.md"


def test_resolve_proximity_tiebreak():
    """Nearest note (by shared path prefix) wins when basename is ambiguous."""
    notes = ["a/b/note.md", "x/y/note.md"]
    # Source is in a/b/ — should prefer a/b/note.md
    result = resolve_wikilink("note", "a/b/source.md", notes)
    assert result == "a/b/note.md"


def test_literal_spelling_breaks_ties_for_nested_paths():
    notes = ["root/folder/Task.MD", "root/folder/task.md"]
    for target in ("task.md", "folder/task.md", "root/folder/task.md"):
        assert resolve_wikilink(target, "root/ref.md", notes) == "root/folder/task.md"


def test_resolve_canvas_paths_unicode_and_anchors():
    canvases = [
        "knowledge/infra/Home Network.canvas",
        "docs/ΟΣ.canvas",
        "STRASSE/Board.canvas",
        "a/Board.canvas",
    ]
    idx = build_canvas_index(canvases)
    assert resolve_wikilink("Home Network.canvas", "note.md", [], all_canvas_paths=idx) == "knowledge/infra/Home Network.canvas"
    assert resolve_wikilink("knowledge/infra/Home Network.canvas", "note.md", [], all_canvas_paths=idx) == "knowledge/infra/Home Network.canvas"
    assert resolve_wikilink("infra/Home Network.canvas", "note.md", [], all_canvas_paths=idx) == "knowledge/infra/Home Network.canvas"
    assert resolve_wikilink("home network.CANVAS", "note.md", [], all_canvas_paths=idx) == "knowledge/infra/Home Network.canvas"
    assert resolve_wikilink("Home Network.canvas#node-1", "note.md", [], all_canvas_paths=idx) == "knowledge/infra/Home Network.canvas"
    assert resolve_wikilink("Home Network.canvas^blk", "note.md", [], all_canvas_paths=idx) == "knowledge/infra/Home Network.canvas"
    # Greek final sigma casefolding & Unicode folder proximity tie-break
    assert resolve_wikilink("ος.canvas", "note.md", [], all_canvas_paths=idx) == "docs/ΟΣ.canvas"
    assert resolve_wikilink("Board.canvas", "straße/note.md", [], all_canvas_paths=idx) == "STRASSE/Board.canvas"
    # Extensionless and Unicode long-s must not resolve as .canvas
    assert resolve_wikilink("Home Network", "note.md", [], all_canvas_paths=idx) is None
    assert resolve_wikilink("Board.canvaſ", "note.md", [], all_canvas_paths=idx) is None


def test_resolve_canvas_root_anchored_wrong_folder_and_tiebreaks():
    canvases = [
        "Root.canvas",
        "sub/Nested.canvas",
        "a/sub/board.canvas",
        "b/sub/Board.canvas",
        "B/Case.canvas",
        "b/Case.canvas",
    ]
    notes = ["sub/Nested.canvas.md", "sub/Board.canvas.md", "sub/.canvas.md"]
    idx = build_canvas_index(canvases, notes)

    # Root-anchored links match from vault root only and never fall through to nested .md
    assert resolve_wikilink("/Root.canvas", "sub/note.md", notes, all_canvas_paths=idx) == "Root.canvas"
    assert resolve_wikilink("/sub/Nested.canvas", "note.md", notes, all_canvas_paths=idx) == "sub/Nested.canvas"
    assert resolve_wikilink("/Nested.canvas", "note.md", notes, all_canvas_paths=idx) is None
    assert resolve_wikilink("//Root.canvas", "note.md", notes, all_canvas_paths=idx) is None
    assert resolve_wikilink("/.canvas", "note.md", notes, all_canvas_paths=idx) is None

    # Wrong folder prefix never falls back to basename (neither .canvas nor .canvas.md)
    assert resolve_wikilink("wrong/Board.canvas", "note.md", notes, all_canvas_paths=idx) is None

    # Exact-case wins over lexicographically smaller casefold match; casefold tie is order-independent
    assert resolve_wikilink("b/Case.canvas", "note.md", [], all_canvas_paths=canvases) == "b/Case.canvas"
    assert resolve_wikilink("c/Case.canvas", "note.md", [], all_canvas_paths=canvases) is None
    rev = list(reversed(["B/Case.canvas", "b/Case.canvas"]))
    assert resolve_wikilink("B/CASE.CANVAS", "note.md", [], all_canvas_paths=["B/Case.canvas", "b/Case.canvas"]) == "B/Case.canvas"
    assert resolve_wikilink("B/CASE.CANVAS", "note.md", [], all_canvas_paths=rev) == "B/Case.canvas"

    # Equidistant suffix tie-break prefers exact filename casing over alphabetical path
    assert resolve_wikilink("SUB/Board.canvas", "note.md", [], all_canvas_paths=idx) == "b/sub/Board.canvas"
    # Proximity beats casing
    assert resolve_wikilink("SUB/Board.canvas", "a/sub/note.md", [], all_canvas_paths=idx) == "a/sub/board.canvas"


def test_resolve_canvas_md_and_alias_fallthrough():
    notes = ["sub/Board.canvas.MD", "other.md"]
    aliases = {"aliased.canvas": "other.md"}
    for idx in (build_canvas_index(["Present.canvas"], notes), build_canvas_index([], notes)):
        assert resolve_wikilink("Board.canvas", "note.md", notes, aliases, idx) == "sub/Board.canvas.MD"
        assert resolve_wikilink("Aliased.canvas", "note.md", notes, aliases, idx) == "other.md"
        assert resolve_wikilink("/Board.canvas", "note.md", notes, aliases, idx) is None
        assert resolve_wikilink("wrong/Board.canvas", "note.md", notes, aliases, idx) is None
    # Explicit .canvas.md goes straight to .md even when Present.canvas exists
    idx = build_canvas_index(["Present.canvas"], notes)
    assert resolve_wikilink("Present.canvas.md", "note.md", ["Present.canvas.md"], None, idx) == "Present.canvas.md"
