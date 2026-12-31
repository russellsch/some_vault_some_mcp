import pytest

from some_vault_some_mcp.core.note_navigation import find_in_note, section_range
from some_vault_some_mcp.core.note_source import EditError, read_snapshot
from some_vault_some_mcp.mcp.responses import fits


def test_clipped_folded_matches_preserve_bytes(tmp_path):
    raw = ("中" * 70000 + "Straße😃STRASSE" + ' "\t' * 100000).encode()
    (tmp_path / "giant.md").write_bytes(raw)
    cursor = None
    spellings = []
    while True:
        page = find_in_note(str(tmp_path), "giant", "strasse", cursor=cursor, max_bytes=1600)
        assert fits(page, 1600) and not page["truncated"]
        for hit in page["matches"]:
            assert hit["line"] == 1 and hit["page_start_byte"] == 0 and hit["editable"]
            assert hit["clipped"] and "section_id" not in hit
            a, b = hit["match_range"]["start_byte"], hit["match_range"]["end_byte"]
            base = hit["snippet_start_byte"]
            assert base > 0
            assert hit["snippet"].encode()[a-base:b-base] == raw[a:b]
            spellings.append(raw[a:b].decode())
        cursor = page["next_cursor"]
        if cursor is None:
            break
        assert len(spellings) < 3
    assert spellings == ["Straße", "STRASSE"]


def test_context_and_eligibility(tmp_path):
    raw = b"\xef\xbb\xbf---\r\nx: Word\r\n---\r\n# Head\r\n  word \t\r\nlast"
    note = tmp_path / "one.md"
    note.write_bytes(raw)
    meta, body = find_in_note(str(tmp_path), "one", "word", context_lines=1)["matches"]
    assert not meta["editable"] and "section_id" not in meta
    assert body["editable"] and body["line"] == 5 and body["section_id"] == "s-0001"
    assert body["snippet"] == "# Head\r\n  word \t\r\nlast"
    assert body["page_start_byte"] == raw.index(b"  word")
    assert not body["clipped"]
    note.write_bytes(raw + b"\n")
    hit, = find_in_note(str(tmp_path), "one", "word", context_lines=0, case_sensitive=True)["matches"]
    assert not hit["editable"] and hit["snippet"] == "  word \t\r\n"


def test_lookup_symlink(tmp_path):
    (tmp_path / "one.md").write_bytes(b"word")
    (tmp_path / "alias.md").symlink_to("one.md")
    result = find_in_note(str(tmp_path), "alias", "word")
    assert result["resolved_path"] == "one.md" and not result["matches"][0]["editable"]


def test_paged_overlaps_and_replay(tmp_path):
    for name in ("one.md", "two.md"):
        (tmp_path / name).write_bytes(b"a" * 36)
    opts = dict(vault_path=str(tmp_path), path="one", query="aa", max_bytes=1200)
    cursor = None
    starts = []
    for _ in range(36):
        page = find_in_note(**opts, cursor=cursor)
        assert fits(page, 1200)
        starts.extend(m["match_range"]["start_byte"] for m in page["matches"])
        if page["next_cursor"] is None:
            break
        assert cursor != page["next_cursor"]
        cursor = page["next_cursor"]
    assert cursor and starts == list(range(35))
    for changes in (dict(path="two"), dict(query="a"), dict(case_sensitive=True),
                    dict(context_lines=2), dict(max_bytes=1201), dict(cursor="bad"),
                    dict(cursor=cursor.rsplit(".", 1)[0] + ".36")):
        with pytest.raises(EditError) as exc:
            find_in_note(**{**opts, "cursor": cursor, **changes})
        assert exc.value.code == "INVALID_CURSOR"
    (tmp_path / "one.md").write_bytes(b"")
    with pytest.raises(EditError) as exc:
        find_in_note(**opts, cursor=cursor)
    assert exc.value.code == "STALE_REVISION"


def test_sections_and_ties(tmp_path):
    raw = (b"preamble\n   # Root ##\n    # ignored\n#ignored\n"
           b"~~~language\n# hidden\n~~~~ \t\n## Child\n### Leaf\nbody\n"
           b"# Other\n## Child\ntext\n# Root > Child\n")
    (tmp_path / "one.md").write_bytes(raw)
    snap = read_snapshot(str(tmp_path), "one")
    assert section_range(snap, "Root", None, None) == (raw.index(b"   #"), raw.index(b"# Other"))
    hit, = find_in_note(str(tmp_path), "one", "body")["matches"]
    assert hit["breadcrumb"] == "Root > Child > Leaf" and hit["section_id"] == "s-0003"
    assert section_range(snap, None, "s-0002", snap.revision) == (raw.index(b"## Child"), raw.index(b"# Other"))
    for selector in ("Child", "Root > Child"):
        with pytest.raises(EditError) as exc:
            section_range(snap, selector, None, None)
        assert exc.value.code == "AMBIGUOUS_MATCH"
        assert len(exc.value.extras["candidates"]) == 2
    for selector, ordinal, code in (("Root", "s-0001", "INVALID_ARGUMENT"),
                                    (None, "s-0001", "INVALID_ARGUMENT"),
                                    ("hidden", None, "NO_MATCH")):
        with pytest.raises(EditError) as exc:
            section_range(snap, selector, ordinal, None)
        assert exc.value.code == code


@pytest.mark.parametrize("structure", [
    "    ```\n# Sibling\n    ```", "\t~~~", "```oops`\n```", "```", "> ```", "- ~~~",
    "- task\ncontinued\n  ~~~\n# Sibling\nbody\n  ~~~",
    "- task\n  ```\n# Sibling\n  ```", "possible title\n---", "title\n===",
])
def test_ambiguous_structure_never_broadens_scope(tmp_path, structure):
    (tmp_path / "one.md").write_text(f"# Root\n{structure}\nbody")
    snap = read_snapshot(str(tmp_path), "one")
    for title, ordinal in (("Root", None), (None, "s-0001")):
        with pytest.raises(EditError) as exc:
            section_range(snap, title, ordinal, snap.revision)
        assert exc.value.code == "UNSUPPORTED_STRUCTURE"
    hits = find_in_note(str(tmp_path), "one", "body")["matches"]
    assert hits and all("section_id" not in hit and hit["editable"] for hit in hits)


def test_lookup_limits(tmp_path):
    (tmp_path / "one.md").write_bytes(b"a" * 100)
    for opts in (dict(max_bytes=511), dict(max_bytes=12289), dict(context_lines=-1),
                 dict(context_lines=True), dict(case_sensitive=1), dict(query="")):
        with pytest.raises(EditError):
            find_in_note(str(tmp_path), "one", **{"query": "a", **opts})


def test_partial_fold_returns_complete_original_characters(tmp_path):
    (tmp_path / "one.md").write_bytes("ßa ß".encode())
    hits = find_in_note(str(tmp_path), "one", "s")["matches"]
    assert [m["match_range"] for m in hits] == [
        {"start_byte": 0, "end_byte": 2}, {"start_byte": 4, "end_byte": 6}
    ]
    hit, = find_in_note(str(tmp_path), "one", "sa")["matches"]
    assert hit["match_range"] == {"start_byte": 0, "end_byte": 3}



def test_long_parent_prefix_and_nested_siblings(tmp_path):
    parent = "a" * 100_000
    raw = ("# " + parent + "\n" + "## other\n" * 2000 + "## match\nbody\n# next").encode()
    (tmp_path / "one.md").write_bytes(raw)
    snap = read_snapshot(str(tmp_path), "one")
    a, b = section_range(snap, parent + " > match", None, None)
    assert raw[a:b] == b"## match\nbody\n"


def test_cursor_reserves_space_for_wider_offsets(tmp_path):
    name = "a" * 35 + ".md"
    (tmp_path / name).write_bytes(b"a" * 12)
    with pytest.raises(EditError) as exc:
        find_in_note(str(tmp_path), name, "a", max_bytes=555)
    assert exc.value.code == "INVALID_PAGE_BUDGET"

    cursor = None
    seen = []
    while True:
        result = find_in_note(str(tmp_path), name, "a", max_bytes=600, cursor=cursor)
        assert fits(result, 600)
        seen.extend(m["match_range"]["start_byte"] for m in result["matches"])
        cursor = result["next_cursor"]
        if cursor is None:
            break
    assert seen == list(range(12))


@pytest.mark.parametrize("budget", [4000, 12288])
def test_long_literal_with_unrelated_unicode(tmp_path, budget):
    query = "a" * 1500
    (tmp_path / "a.md").write_text(query + "\né\n" + query)
    page = find_in_note(str(tmp_path), "a", query, max_bytes=budget)
    if budget == 12288:
        assert len(page["matches"]) == 2 and page["next_cursor"] is None
    else:
        assert page["next_cursor"]
        last = find_in_note(str(tmp_path), "a", query, max_bytes=budget, cursor=page["next_cursor"])
        assert last["matches"][0]["line"] == 3 and last["next_cursor"] is None


def test_continuation_must_fit_request_limit(tmp_path, monkeypatch):
    from some_vault_some_mcp.core import note_navigation

    monkeypatch.setattr(note_navigation, "MAX_ARGUMENT_BYTES", 100)
    (tmp_path / "a.md").write_bytes(b"a" * 12)
    with pytest.raises(EditError) as exc:
        find_in_note(str(tmp_path), "a", "a", max_bytes=600)
    assert exc.value.code == "LIMIT_EXCEEDED"


def test_folded_lookup_beyond_lookahead(tmp_path):
    (tmp_path / "a.md").write_text("é" + "a" * 1623)
    page = find_in_note(str(tmp_path), "a", "a" * 1500)
    assert page["next_cursor"] and fits(page)
