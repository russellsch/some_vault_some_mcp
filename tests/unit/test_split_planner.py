"""Read-only split planning and the same reference checks during recovery."""

import json
import os

import pytest

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.core import note_split
from some_vault_some_mcp.core.note_source import EditError
from some_vault_some_mcp.mcp.responses import fits
from some_vault_some_mcp.core.note_split import build_plan, check_restore, plan_note_split


def canvas_node(**fields):
    return {"id": "n", "x": 0, "y": 0, "width": 100, "height": 100, **fields}


@pytest.fixture
def vault(tmp_path):
    (tmp_path / "Long.md").write_text("# Topic\n\nOne\n\n# Next\n\nTwo\n")
    return VaultMcpConfig(vault_path=str(tmp_path))


def test_lossless_readonly_and_replay(vault, tmp_path, monkeypatch):
    raw = b"\xef\xbb\xbf---\r\ntags: [a, b]\r\naliases: [Longer]\r\nid: private\r\n---\r\n"
    body = "# 世界\r\n\r\n## Nested\r\n\r\n".encode() + b"- one\r\n- two\r\n\r\n> q\r\n> q\r\n\r\n```\r\n# X\r\n```\r\n"
    (tmp_path / "Long.md").write_bytes(raw + body)
    plan = build_plan(vault, "Long", max_bytes=10)
    assert not plan.blockers
    for output in (plan.hub, *plan.children.values()):
        assert b"\n" not in output.replace(b"\r\n", b"")
    assert plan.hub.startswith(raw) and plan.manifest["copied_fields"] == ["tags"]
    assert plan.plan_id == build_plan(vault, "Long.md", max_bytes=10).plan_id
    slices = []
    for child in plan.manifest["children"]:
        encoded = plan.children[child["path"]]
        piece = encoded[child["prefix_bytes"]:]
        assert piece == plan.original[child["start_byte"]:child["end_byte"]]
        assert b"aliases:" not in encoded and b"private" not in encoded
        assert child["above_target"]
        slices.append(piece)
    assert b"".join(slices) == body
    for protected in (b"- one\r\n- two", b"> q\r\n> q", b"```\r\n# X\r\n```"):
        assert any(protected in piece for piece in slices)
    assert list(tmp_path.iterdir()) == [tmp_path / "Long.md"]
    render = note_split._render_hub
    monkeypatch.setattr(note_split, "_render_hub", lambda *args: b"\n" + render(*args))
    assert plan.plan_id != build_plan(vault, "Long.md", max_bytes=10).plan_id


@pytest.mark.parametrize("body", [
    "> " * 25 + "[[Long#Topic]]", "A | B\n---|---\na|b", "Title\n===", "<div>raw</div>", "> [!NOTE] hi", "[a][ref]\n\n[ref]: x",
    "[^footnote]", "paragraph ^block", "%% hidden %%", "$x$", "```dataview\nLIST\n```",
    "`= this.title`", "~~strike~~", "==highlight==", "    indented", "[ref]: Target.md",
])
def test_unsupported(vault, tmp_path, body):
    (tmp_path / "Long.md").write_text(body)
    plan = build_plan(vault, "Long")
    assert "UNSUPPORTED_MARKDOWN" in plan.blockers
    assert plan.findings[0]["line"] >= 1


@pytest.mark.parametrize("raw", ["---\na: [\n---\n", "---\na: one\na: two\n---\n", "---\n- 3\n---\n"])
def test_invalid_yaml(vault, tmp_path, raw):
    (tmp_path / "Long.md").write_text(raw)
    with pytest.raises(EditError, match="YAML"):
        build_plan(vault, "Long")


def test_generated_yaml_and_source_ceiling(vault, tmp_path):
    plan = build_plan(vault, "Long")
    vault.max_source_bytes = max(map(len, [plan.hub, *plan.children.values()]))
    assert not build_plan(vault, "Long").blockers
    vault.max_source_bytes -= 1
    assert "LIMIT_EXCEEDED" in build_plan(vault, "Long").blockers
    vault.max_source_bytes = 100_000
    for text in ("tags:\n" + "- tag\n" * 496, "area: " + "a" * 65_450 + "\n"):
        (tmp_path / "Long.md").write_text("---\n" + text + "---\nbody")
        assert "INVALID_FRONTMATTER" in build_plan(vault, "Long").blockers


def test_replay_and_protected_findings(vault, tmp_path):
    vault.max_read_response_bytes = 1100
    folder = tmp_path / ".obsidian"
    folder.mkdir()
    hidden = folder / "secret-marker.md"
    hidden.write_text("[[Long#secret-marker]]")
    page = plan_note_split(vault, "Long", max_bytes=10)
    assert page["next_cursor"] and "UNSAFE_REFERENCE" in page["blockers"]
    first = page
    seen = []
    while True:
        assert fits(page, vault.max_read_response_bytes)
        assert "secret-marker" not in json.dumps(page) and ".obsidian" not in json.dumps(page)
        seen.extend(page["children"])
        if not page["next_cursor"]:
            break
        page = plan_note_split(vault, "Long", max_bytes=10, cursor=page["next_cursor"])
    assert len(seen) == first["child_count"]
    hidden.write_text("[[Long]]")
    with pytest.raises(EditError) as error:
        plan_note_split(vault, "Long", max_bytes=10, cursor=first["next_cursor"])
    assert error.value.code == "STALE_PLAN"


@pytest.mark.parametrize("node", [
    {"type": "text", "text": "[[Long#Topic]]"}, {"type": "text", "text": "[x](Long.md#Topic)"},
    {"type": "file", "file": "Long.md"}, {"type": "file", "file": "Long.md", "subpath": "#Topic"},
])
def test_canvas(vault, tmp_path, node):
    (tmp_path / "Board.canvas").write_text(json.dumps({"nodes": [canvas_node(**node)]}))
    plan = build_plan(vault, "Long")
    assert "UNSAFE_REFERENCE" in plan.blockers
    assert plan.findings[0]["node"] == "n"


def test_relative_attachments_and_local_links(vault, tmp_path):
    (tmp_path / "out").mkdir()
    (tmp_path / "pic.png").write_bytes(b"")
    (tmp_path / "Long.md").write_text("# A\n\n![pic](pic.png)\n\n[[#B]]\n\n# B\n")
    assert not build_plan(vault, "Long").blockers
    assert "UNSAFE_REFERENCE" in note_split._build_plan(vault, "Long", version=1, destination_folder="out").blockers
    assert "UNSAFE_REFERENCE" in build_plan(vault, "Long", max_bytes=12).blockers


def test_aliases_and_excluded_folders(vault, tmp_path):
    hidden = tmp_path / "excluded"
    hidden.mkdir()
    vault.excluded_dirs = ["excluded"]
    (hidden / "ref.md").write_text("[[Long]]")
    assert build_plan(vault, "Long").findings[0]["outcome"] == "hub"
    (tmp_path / "Alias.md").write_text("---\naliases: [Long]\n---\n")
    assert "UNSAFE_REFERENCE" in build_plan(vault, "Long").blockers
    with pytest.raises(EditError):
        note_split._build_plan(vault, "Long", version=1, destination_folder="excluded")


def test_occupancy_and_publication(vault, tmp_path):
    plan = build_plan(vault, "Long", max_bytes=12)
    published = set()
    for child, data in plan.children.items():
        (tmp_path / child).write_bytes(data)
        published.add(child)
        assert "DESTINATION_EXISTS" in build_plan(vault, "Long", max_bytes=12).blockers
        assert build_plan(vault, "Long", max_bytes=12, original=plan.original,
                          published=published).plan_id == plan.plan_id
    (tmp_path / "Long.md").unlink()
    assert build_plan(vault, "Long", max_bytes=12, original=plan.original,
                      published=published).plan_id == plan.plan_id


def test_budget_peaks_and_restore(vault, tmp_path):
    plan = build_plan(vault, "Long", max_bytes=12)
    peak = max(len(plan.hub), len(plan.original)) + sum(map(len, plan.children.values()))
    vault.split_scan_max_files = 1
    assert "SCAN_INCOMPLETE" in build_plan(vault, "Long").blockers
    with pytest.raises(EditError) as error:
        build_plan(vault, "Long", max_bytes=12)
    assert error.value.code == "SCAN_INCOMPLETE"
    vault.split_scan_max_files = 100
    vault.split_scan_max_total_bytes = peak - 1
    assert "SCAN_INCOMPLETE" in build_plan(vault, "Long", max_bytes=12).blockers
    vault.split_scan_max_total_bytes = peak
    assert not build_plan(vault, "Long", max_bytes=12).blockers
    (tmp_path / "Long.md").write_bytes(plan.hub)
    for path, data in plan.children.items():
        (tmp_path / path).write_bytes(data)
    check_restore(vault, plan.path, plan.original, plan.children, hub=plan.hub)
    other = tmp_path / "Other.md"
    other.write_text("x")
    with pytest.raises(EditError) as error:
        check_restore(vault, plan.path, plan.original, plan.children, hub=plan.hub)
    assert error.value.code == "SCAN_INCOMPLETE"
    vault.split_scan_max_total_bytes += 1000
    check_restore(vault, plan.path, plan.original, plan.children, hub=plan.hub)
    child = next(iter(plan.children))
    other.write_text(f"[x]({child})")
    with pytest.raises(EditError) as error:
        check_restore(vault, plan.path, plan.original, plan.children, hub=plan.hub)
    assert error.value.code == "UNSAFE_REFERENCE"
    other.write_text("unrelated edit")
    canvas = tmp_path / "Board.canvas"
    for node in ({"type": "file", "file": child}, {"type": "text", "text": f"[[{child}]]"}):
        canvas.write_text(json.dumps({"nodes": [canvas_node(**node)]}))
        with pytest.raises(EditError) as error:
            check_restore(vault, plan.path, plan.original, plan.children, hub=plan.hub)
        assert error.value.code == "UNSAFE_REFERENCE"
    canvas.write_text("{")
    with pytest.raises(EditError) as error:
        check_restore(vault, plan.path, plan.original, plan.children, hub=plan.hub)
    assert error.value.code == "SCAN_INCOMPLETE"


def test_per_file_budget_and_malformed_scans(vault, tmp_path):
    other = tmp_path / "Other.md"
    other.write_bytes(b"\xff")
    assert "SCAN_INCOMPLETE" in build_plan(vault, "Long").blockers
    other.write_bytes(b"x" * 1000)
    vault.split_scan_max_file_bytes = 999
    assert "SCAN_INCOMPLETE" in build_plan(vault, "Long").blockers
    vault.split_scan_max_file_bytes = 1000
    assert not build_plan(vault, "Long").blockers
    other.unlink()
    other.symlink_to(tmp_path / "Long.md")
    assert "SCAN_INCOMPLETE" in build_plan(vault, "Long").blockers
    with pytest.raises(EditError):
        build_plan(vault, "Other")


def test_undo_local_reference_and_collision(vault, tmp_path):
    (tmp_path / "Long.md").write_text("# Topic\n\n[[#Topic]]\n")
    plan = build_plan(vault, "Long")
    assert not plan.blockers
    check_restore(vault, plan.path, plan.original, plan.children, hub=plan.hub)
    child = next(iter(plan.children))
    (tmp_path / child.upper()).write_text("")
    assert "DESTINATION_EXISTS" in build_plan(vault, "Long").blockers


def test_nested_markdown_and_markers_in_code(vault, tmp_path):
    (tmp_path / "Long.md").write_text("**bold** *em* `[[missing]]`\n\n```md\n[[missing]]\n```\n")
    assert not build_plan(vault, "Long").blockers
    (tmp_path / "Folder").mkdir()
    (tmp_path / "Folder" / "Example.canvas").write_text(json.dumps({
        "nodes": [canvas_node(type="text", text="[link](../Long.md#topic)")]
    }))
    assert "UNSAFE_REFERENCE" in build_plan(vault, "Long").blockers


def test_undo_rechecks_relative_path_context(vault, tmp_path):
    for folder in ("notes", "children"):
        (tmp_path / folder).mkdir()
    (tmp_path / "notes" / "Source.md").write_text("[[./pic.png]]")
    (tmp_path / "notes" / "pic.png").write_bytes(b"")
    plan = build_plan(vault, "notes/Source.md")
    assert not plan.blockers
    moved = [{**plan.manifest["children"][0], "path": "children/c.md"}]
    with pytest.raises(EditError) as error:
        check_restore(vault, plan.path, plan.original, {"children/c.md": next(iter(plan.children.values()))},
                      hub=plan.hub, ranges=moved)
    assert error.value.code == "UNSAFE_REFERENCE"


def test_large_intermediate_exact_budget(vault, tmp_path):
    (tmp_path / "Long.md").write_bytes((b"# Topic\n" + b"x" * 9990 + b"\n\n") * 40)
    plan = build_plan(vault, "Long")
    assert not plan.blockers
    generated = sum(map(len, plan.children.values()))
    peak = len(plan.original) + generated
    assert len(plan.hub) + generated < 500_000 < peak
    vault.split_scan_max_total_bytes = 500_000
    assert "SCAN_INCOMPLETE" in build_plan(vault, "Long").blockers
    vault.split_scan_max_total_bytes = peak
    plan = build_plan(vault, "Long")
    assert not plan.blockers
    check_restore(vault, plan.path, plan.original, plan.children, hub=plan.hub, ranges=plan.manifest["children"])
    vault.split_scan_max_total_bytes -= 1
    with pytest.raises(EditError) as error:
        check_restore(vault, plan.path, plan.original, plan.children, hub=plan.hub)
    assert error.value.code == "SCAN_INCOMPLETE"


@pytest.mark.parametrize("path", ["Some%20Note.md", "Topic#A.md"])
def test_literal_canvas_paths_apply_and_undo(vault, tmp_path, path):
    source = tmp_path / path
    source.write_text("# Topic\n")
    board = tmp_path / "Board.canvas"
    plan = build_plan(vault, path)
    assert not plan.blockers
    node = canvas_node(type="file", file=path, subpath="#Topic")
    board.write_text(json.dumps({"nodes": [node]}))
    blocked = build_plan(vault, path)
    assert "UNSAFE_REFERENCE" in blocked.blockers
    assert blocked.findings[0]["target"] == path
    assert blocked.findings[0]["subpath"] == "#Topic"
    node["file"] = next(iter(plan.children))
    board.write_text(json.dumps({"nodes": [node]}))
    with pytest.raises(EditError) as error:
        check_restore(vault, path, plan.original, plan.children, hub=plan.hub)
    assert error.value.code == "UNSAFE_REFERENCE"


@pytest.mark.parametrize("bad", ["no_id", "no_geometry", "edge", "dangling", "bad_geometry"])
def test_malformed_canvas_blocks_both_views(vault, tmp_path, bad):
    plan = build_plan(vault, "Long")
    node = canvas_node(type="text", text="No references")
    edges = []
    if bad == "no_id":
        del node["id"]
    elif bad == "no_geometry":
        del node["x"]
    elif bad == "bad_geometry":
        node["height"] = "100"
    elif bad == "edge":
        edges.append({})
    else:
        edges.append({"id": "e", "fromNode": "n", "toNode": "missing"})
    (tmp_path / "Board.canvas").write_text(json.dumps({"nodes": [node], "edges": edges}))
    assert "SCAN_INCOMPLETE" in build_plan(vault, "Long").blockers
    with pytest.raises(EditError) as error:
        check_restore(vault, "Long.md", plan.original, plan.children, hub=plan.hub)
    assert error.value.code == "SCAN_INCOMPLETE"


def test_hub_frontmatter_closing_newline_limit(vault, tmp_path):
    note = tmp_path / "Long.md"
    prefix, suffix = b"---\ncustom: ", b"\n---"
    for size in (65535, 65536):
        note.write_bytes(prefix + b"a" * (size - len(prefix) - len(suffix)) + suffix)
        plan = build_plan(vault, "Long")
        assert plan.hub.startswith(note.read_bytes() + b"\n")
        assert ("INVALID_FRONTMATTER" in plan.blockers) == (size == 65536)


def test_nested_yaml_escaped_links_block_apply_and_undo(vault, tmp_path):
    plan = build_plan(vault, "Long")
    referrer = tmp_path / "Ref.md"
    for target in ("Long#Topic", next(iter(plan.children))):
        referrer.write_text('---\nproperties:\n  - nested: "\\x5b\\x5b' + target + ']]"\n---\n')
        if target == "Long#Topic":
            blocked = build_plan(vault, "Long")
            assert "UNSUPPORTED_MARKDOWN" in blocked.blockers
            assert blocked.findings[0]["line"] == 3
        else:
            with pytest.raises(EditError) as error:
                check_restore(vault, plan.path, plan.original, plan.children, hub=plan.hub)
            assert error.value.code == "UNSUPPORTED_MARKDOWN"


@pytest.mark.parametrize("suffix", ["md", "canvas"])
@pytest.mark.parametrize(("literal", "escaped"), [
    ("#", "%23"), ("?", "%3f"), ("%23", "%2523"), ("#", r"\#"), ("?", "&#63;"),
])
@pytest.mark.parametrize("fragment", ["", "#Topic", "?query#Topic"])
def test_escaped_destinations_apply_and_undo(vault, tmp_path, suffix, literal, escaped, fragment):
    path = f"Topic{literal}A.md"
    if os.name == "nt" and literal == "?":
        with pytest.raises(EditError) as error:
            build_plan(vault, path)
        assert error.value.code == "INVALID_PATH"
        return
    (tmp_path / path).write_text("# Topic\n")
    plan = build_plan(vault, path)
    assert not plan.blockers

    def write_embed(target):
        text = f"![embed]({target.replace(literal, escaped)}{fragment})"
        if suffix == "canvas":
            text = json.dumps({"nodes": [canvas_node(type="text", text=text)]})
        (tmp_path / f"Ref.{suffix}").write_text(text)

    write_embed(path)
    assert "UNSAFE_REFERENCE" in build_plan(vault, path).blockers
    write_embed(next(iter(plan.children)))
    with pytest.raises(EditError) as error:
        check_restore(vault, plan.path, plan.original, plan.children, hub=plan.hub)
    assert error.value.code == "UNSAFE_REFERENCE"


def test_encoded_anchor_ambiguity_and_literal_query(vault, tmp_path):
    ref = tmp_path / "Ref.md"
    ref.write_text("[link](Long.md%23Topic)")
    assert "UNSAFE_REFERENCE" in build_plan(vault, "Long").blockers
    (tmp_path / "Long.md#Topic.md").write_text("body")
    assert "UNSAFE_REFERENCE" in build_plan(vault, "Long").blockers
    path, escaped = ("A#B.md", "A%23B.md") if os.name == "nt" else ("A?B.md", "A%3FB.md")
    (tmp_path / path).write_text("body")
    ref.write_text(f"[link]({escaped}?query#Topic)")
    assert "UNSAFE_REFERENCE" in build_plan(vault, path).blockers
    ref.write_text(f"[link]({escaped}?query)")
    assert build_plan(vault, path).findings[0]["outcome"] == "hub"


@pytest.mark.parametrize("suffix", ["md", "canvas"])
@pytest.mark.parametrize(("path", "target", "prefix"), [
    ("Some%20Note.md", "Some%20Note", ""),
    ("Long.md", "old/Long", "old/"),
    ("Long.md", "Short.md", "../"),
])
def test_wiki_candidates_apply_and_undo(vault, tmp_path, suffix, path, target, prefix):
    (tmp_path / path).write_text("---\naliases: [Short]\n---\n# Topic\n")
    plan = build_plan(vault, path)
    assert not plan.blockers

    def refer(text):
        if suffix == "canvas":
            text = json.dumps({"nodes": [canvas_node(type="text", text=text)]})
        (tmp_path / f"Ref.{suffix}").write_text(text)

    refer(f"![[{target}#Topic]]")
    assert "UNSAFE_REFERENCE" in build_plan(vault, path).blockers
    refer(f"[[{prefix}{next(iter(plan.children))}]]")
    with pytest.raises(EditError) as error:
        check_restore(vault, path, plan.original, plan.children, hub=plan.hub)
    assert error.value.code == "UNSAFE_REFERENCE"


def test_generated_source_link_in_metadata_blocks_apply(vault, tmp_path):
    folder = tmp_path / "Projects [[2025]]"
    folder.mkdir()
    (tmp_path / "Long.md").rename(folder / "Long.md")
    assert "INVALID_FRONTMATTER" in build_plan(vault, f"{folder.name}/Long.md").blockers


def test_local_anchor_requires_unique_normalized_heading(vault, tmp_path):
    (tmp_path / "Long.md").write_text("# Topic\n\n[[#Topic]]\n\n# TOPIC\n")
    assert "UNSAFE_REFERENCE" in build_plan(vault, "Long").blockers


@pytest.mark.parametrize("folder", ["other", "archive/other"])
def test_qualified_wiki_avoids_unrelated_basename(vault, tmp_path, folder):
    other = tmp_path / folder
    other.mkdir(parents=True)
    (other / "Long.md").write_text("# Topic\n")
    ref = tmp_path / "Ref.md"
    ref.write_text("[[other/Long#Topic]]")
    plan = build_plan(vault, "Long")
    assert not plan.blockers
    child = next(iter(plan.children))
    (other / child).write_text("# Topic\n")
    ref.write_text(f"[[other/{child}]]")
    check_restore(vault, plan.path, plan.original, plan.children, hub=plan.hub)


@pytest.mark.parametrize("case", ["canvas", "space", "canvas_text", "protected"])
def test_surviving_references_to_noncanonical_paths(vault, tmp_path, case):
    from urllib.parse import quote

    name = " Long.md" if case in ("space", "canvas_text") else "Long.md"
    (tmp_path / name).write_text("# Topic\n")
    plan = build_plan(vault, name)
    assert not plan.blockers
    for target in (name, next(iter(plan.children))):
        embed = f"![preview]({quote(target)}#Topic)"
        if case in ("canvas", "canvas_text"):
            node = (canvas_node(type="file", file="./sub/../" + target) if case == "canvas" else
                    canvas_node(type="text", text=embed))
            (tmp_path / "Board.canvas").write_text(json.dumps({"nodes": [node]}))
        else:
            folder = tmp_path / "notes/.vault-mcp-transactions" if case == "protected" else tmp_path
            folder.mkdir(parents=True, exist_ok=True)
            text = f"[[{target}#Topic]]" if case == "protected" else embed
            (folder / "private-marker.md").write_text(text)
        if target == name:
            blocked = build_plan(vault, name)
            assert "UNSAFE_REFERENCE" in blocked.blockers and blocked.plan_id != plan.plan_id
            if case == "protected":
                assert blocked.findings == [{"code": "UNSAFE_REFERENCE"}]
        else:
            with pytest.raises(EditError) as exc:
                check_restore(vault, name, plan.original, plan.children, hub=plan.hub)
            assert exc.value.code == "UNSAFE_REFERENCE"


@pytest.mark.parametrize("path", ["../Long.md", "/Long.md", "C:/Long.md"])
def test_unverifiable_canvas_path(vault, tmp_path, path):
    node = canvas_node(type="file", file=path)
    (tmp_path / "Board.canvas").write_text(json.dumps({"nodes": [node]}))
    assert "SCAN_INCOMPLETE" in build_plan(vault, "Long").blockers


def test_hub_link_must_resolve_to_unique_destination(vault, tmp_path):
    (tmp_path / "out").mkdir()
    plan = note_split._build_plan(vault, "Long", version=1, destination_folder="out")
    assert not plan.blockers
    other = tmp_path / "OUT"
    if other.exists():
        pytest.skip("Case-insensitive filesystem")
    other.mkdir()
    (other / next(iter(plan.children)).split("/")[-1]).write_text("unrelated")
    assert "DESTINATION_EXISTS" in note_split._build_plan(vault, "Long", version=1, destination_folder="out").blockers


@pytest.mark.parametrize("prefix", ["first `a\nb`\n", '[ref](target.md\n "two\nlines") ', "![a\nb](target.md)\n"])
@pytest.mark.parametrize("ref", ["[[Long#Topic]]", "[a](Long.md#Topic)", "![preview](Long.md)", "$math$"])
def test_reference_lines_after_multiline_inline_tokens(vault, tmp_path, prefix, ref):
    (tmp_path / "Ref.md").write_text(prefix + ref)
    finding, = build_plan(vault, "Long").findings
    assert finding["line"] == 3


def test_plan_never_issues_cursor_to_oversized_finding(vault, tmp_path):
    vault.max_read_response_bytes = 1024
    (tmp_path / "Ref.md").write_text("[[Long#" + "x" * 1500 + "]]")
    with pytest.raises(EditError) as error:
        plan_note_split(vault, "Long")
    assert error.value.code == "INVALID_PAGE_BUDGET"


@pytest.mark.parametrize(("path", "prefix"), [("#Lead.md", b"./%23Lead"), ("?Q.md", b"./%3FQ")])
def test_encoded_leading_delimiters_in_hub_links(vault, tmp_path, path, prefix):
    if os.name == "nt" and path.startswith("?"):
        with pytest.raises(EditError) as error:
            build_plan(vault, path)
        assert error.value.code == "INVALID_PATH"
        return
    (tmp_path / path).write_text("# Topic\n")
    plan = build_plan(vault, path)
    assert not plan.blockers
    assert b"(" + prefix + b"-0001-Topic.md)" in plan.hub


@pytest.mark.parametrize("text", [
    "[[#End]]\n\n# End\n\nBody\n",
    "# End\n\nfirst\n\n# Two\n\n[back](#End)\n",
])
def test_bom_first_line_anchor_must_stay_in_same_child(vault, tmp_path, text):
    (tmp_path / "Long.md").write_bytes(text.encode("utf-8-sig"))
    assert "UNSAFE_REFERENCE" in build_plan(vault, "Long", max_bytes=16).blockers
    assert not build_plan(vault, "Long", max_bytes=100).blockers


@pytest.mark.parametrize(("name", "other", "folder"), [
    ("Straße", "STRASSE", "x"), ("é", "e\u0301", "x"), ("Long", "Long", ".hidden"),
])
def test_split_keeps_live_wikilink_fallback_candidates(vault, tmp_path, name, other, folder):
    from some_vault_some_mcp.vault.paths import walk_vault
    from some_vault_some_mcp.core.wikilinks import resolve_wikilink

    (tmp_path / f"{name}.md").write_text("# Topic\n\nBody\n")
    plan = build_plan(vault, name)
    (tmp_path / folder).mkdir()
    ref = tmp_path / "Ref.md"
    for path in (plan.path, next(iter(plan.children))):
        (tmp_path / folder / path.replace(name, other)).write_text("# Topic\n")
        target = f"{folder}/{path[:-3]}"
        ref.write_text(f"[[{target}#Topic]]", encoding="utf8")
        candidates = walk_vault(str(tmp_path)) + list(plan.children)
        if resolve_wikilink(target, ref.name, candidates) != path:
            pytest.skip("Filesystem normalized the alternate name to the requested spelling")
        if path == plan.path:
            assert "UNSAFE_REFERENCE" in build_plan(vault, name).blockers
        else:
            with pytest.raises(EditError) as error:
                check_restore(vault, plan.path, plan.original, plan.children, hub=plan.hub)
            assert error.value.code == "UNSAFE_REFERENCE"


def test_split_checks_literal_backslash_alias(vault, tmp_path):
    (tmp_path / "Long.md").write_text("---\naliases: ['Team\\Alpha']\n---\n# Topic\n")
    (tmp_path / "Ref.md").write_text("![[Team\\Alpha#Topic]]")
    assert "UNSAFE_REFERENCE" in build_plan(vault, "Long").blockers


def test_single_child_plan_fits_at_its_minimum_page_budget(vault):
    from some_vault_some_mcp.mcp.responses import json_text, wire_size

    page = plan_note_split(vault, "Long")
    page.pop("hub_preview", None)
    assert len(page["children"]) == 1 and page["next_cursor"] is None
    vault.max_read_response_bytes = wire_size(json_text(page))
    assert plan_note_split(vault, "Long") == page
    vault.max_read_response_bytes -= 1
    with pytest.raises(EditError) as error:
        plan_note_split(vault, "Long")
    assert error.value.code == "INVALID_PAGE_BUDGET"
