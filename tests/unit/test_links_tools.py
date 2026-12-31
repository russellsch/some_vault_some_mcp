"""Unit tests for link/graph tools: backlinks, outlinks, orphans, broken, neighbors."""

from pathlib import Path

import pytest

from some_vault_some_mcp.discovery.links import (
    GraphSnapshot,
    find_orphans,
    get_backlinks,
    get_graph_neighbors,
    get_outlinks,
    iter_broken_links,
)


FIXTURES = Path(__file__).parent.parent / "fixtures" / "vault"


@pytest.fixture()
def vault():
    contents = {name: (FIXTURES / name).read_text(encoding="utf-8") for name in ("simple.md", "linked-note.md")}
    return GraphSnapshot(list(contents), contents)


@pytest.fixture()
def linked_vault():
    contents = {
        "a.md": "Links to [[b]] and [[c]].",
        "b.md": "Links back to [[a]].",
        "c.md": "Broken link to [[phantom]].",
        "d.md": "No links at all.",
    }
    return GraphSnapshot(list(contents), contents)


# --- get_backlinks ---

def test_get_backlinks_finds_referencing_notes(linked_vault):
    """get_backlinks returns notes that link to the given note."""
    backlinks = get_backlinks(linked_vault, "b")
    sources = [bl["source"] for bl in backlinks]
    assert "a.md" in sources


def test_get_backlinks_no_backlinks(linked_vault):
    """d.md has no backlinks — should return empty list."""
    backlinks = get_backlinks(linked_vault, "d")
    assert backlinks == []


def test_get_backlinks_includes_line_and_context(linked_vault):
    """Each backlink entry has source, line, and context fields."""
    backlinks = get_backlinks(linked_vault, "b")
    assert len(backlinks) > 0
    entry = backlinks[0]
    assert "source" in entry
    assert "line" in entry
    assert "context" in entry
    assert isinstance(entry["line"], int)


def test_get_backlinks_fixture_vault(vault):
    """simple.md is linked from linked-note.md in the fixture vault."""
    backlinks = get_backlinks(vault, "simple")
    sources = [bl["source"] for bl in backlinks]
    assert "linked-note.md" in sources


# --- get_outlinks ---

def test_get_outlinks_valid_and_broken(linked_vault):
    """c.md has one valid... wait c.md only has broken. Check correct split."""
    result = get_outlinks(linked_vault, "c")
    # [[phantom]] should be broken
    broken_targets = [e["target"] for e in result["broken"]]
    assert "phantom" in broken_targets
    # No valid links from c.md
    assert result["valid"] == []


def test_get_outlinks_valid_links(linked_vault):
    """a.md links to b.md and c.md — both should appear in valid."""
    result = get_outlinks(linked_vault, "a")
    valid_resolved = [e["resolved_path"] for e in result["valid"]]
    assert "b.md" in valid_resolved
    assert "c.md" in valid_resolved


def test_get_outlinks_returns_correct_fields(linked_vault):
    """Each outlink entry has target, resolved_path, is_valid, is_embed."""
    result = get_outlinks(linked_vault, "a")
    assert len(result["valid"]) > 0
    entry = result["valid"][0]
    assert "target" in entry
    assert "resolved_path" in entry
    assert "is_valid" in entry
    assert "is_embed" in entry


def test_get_outlinks_missing_note_raises(linked_vault):
    with pytest.raises(FileNotFoundError):
        get_outlinks(linked_vault, "does-not-exist-note")


def test_get_outlinks_fixture_vault_broken_link(vault):
    """linked-note.md has a broken link to [[does-not-exist]] in the fixture vault."""
    result = get_outlinks(vault, "linked-note")
    broken_targets = [e["target"] for e in result["broken"]]
    assert "does-not-exist" in broken_targets


# --- find_orphans ---

def test_find_orphans_identifies_isolated(linked_vault):
    """d.md is fully isolated — no links in or out."""
    result = find_orphans(linked_vault)
    assert "d.md" in result["fully_isolated"]


def test_find_orphans_connected_notes_not_isolated(linked_vault):
    """a.md and b.md are connected — should not appear in fully_isolated."""
    result = find_orphans(linked_vault)
    assert "a.md" not in result["fully_isolated"]
    assert "b.md" not in result["fully_isolated"]


def test_find_orphans_has_expected_keys(linked_vault):
    result = find_orphans(linked_vault)
    assert "fully_isolated" in result
    assert "no_backlinks" in result
    assert "no_outlinks" in result
    assert "total_notes" in result


def test_find_orphans_total_count(linked_vault):
    result = find_orphans(linked_vault)
    assert result["total_notes"] == 4


# --- find_broken_links ---

def test_find_broken_links_finds_phantom(linked_vault):
    """c.md has a broken link [[phantom]]."""
    broken = list(iter_broken_links(linked_vault))
    target_links = [e["target_link"] for e in broken]
    assert "phantom" in target_links


def test_find_broken_links_no_broken_for_a(linked_vault):
    """a.md's links to b.md and c.md are valid — no broken links from a.md."""
    broken = list(iter_broken_links(linked_vault))
    a_broken = [e for e in broken if e["source_path"] == "a.md"]
    assert a_broken == []


def test_find_broken_links_has_source_and_line(linked_vault):
    broken = list(iter_broken_links(linked_vault))
    assert len(broken) > 0
    entry = broken[0]
    assert "source_path" in entry
    assert "target_link" in entry
    assert "line" in entry


def test_find_broken_links_fixture_vault(vault):
    """linked-note.md → [[does-not-exist]] is a broken link in fixture vault."""
    broken = iter_broken_links(vault)
    targets = [e["target_link"] for e in broken]
    assert "does-not-exist" in targets


# --- get_graph_neighbors ---

def test_get_graph_neighbors_depth1_outbound(linked_vault):
    """From a.md outbound depth=1 reaches b.md and c.md."""
    neighbors = get_graph_neighbors(linked_vault, "a", depth=1, direction="outbound")
    paths = [n["path"] for n in neighbors]
    assert "b.md" in paths
    assert "c.md" in paths


def test_get_graph_neighbors_depth1_inbound(linked_vault):
    """From b.md inbound depth=1 reaches a.md."""
    neighbors = get_graph_neighbors(linked_vault, "b", depth=1, direction="inbound")
    paths = [n["path"] for n in neighbors]
    assert "a.md" in paths


def test_get_graph_neighbors_depth2_reaches_further(linked_vault):
    """From b.md both direction depth=2 can reach c.md via a.md."""
    neighbors = get_graph_neighbors(linked_vault, "b", depth=2, direction="both")
    paths = [n["path"] for n in neighbors]
    assert "a.md" in paths
    # c.md is 2 hops from b: b→a→c
    assert "c.md" in paths


def test_get_graph_neighbors_start_excluded(linked_vault):
    """Start node should not appear in results."""
    neighbors = get_graph_neighbors(linked_vault, "a", depth=1)
    paths = [n["path"] for n in neighbors]
    assert "a.md" not in paths


def test_get_graph_neighbors_isolated_has_no_neighbors(linked_vault):
    """Isolated d.md has no neighbors at depth=1."""
    neighbors = get_graph_neighbors(linked_vault, "d", depth=1)
    assert neighbors == []


def test_get_graph_neighbors_missing_note_raises(linked_vault):
    with pytest.raises(FileNotFoundError):
        get_graph_neighbors(linked_vault, "nonexistent-note")


def test_get_graph_neighbors_entries_have_depth_and_direction(linked_vault):
    neighbors = get_graph_neighbors(linked_vault, "a", depth=1, direction="outbound")
    assert len(neighbors) > 0
    for n in neighbors:
        assert "path" in n
        assert "depth" in n
        assert "direction" in n
        assert n["depth"] == 1


def test_canvas_links_outlinks_broken_folder_path_and_orphans():
    graph = GraphSnapshot(["notes/Index.md", "elsewhere.md"], {
        "notes/Index.md": "Link [[Board.canvas]], embed ![[diagrams/Board.canvas|Arch]], missing [[Missing.canvas]].",
        "elsewhere.md": "[[Unrelated.canvas]]",
    }, canvases=["diagrams/Board.canvas"])
    out = get_outlinks(graph, "notes/Index")
    assert out["valid"] == [{
        "target": "Board.canvas",
        "resolved_path": "diagrams/Board.canvas",
        "is_valid": True,
        "is_embed": False,
    }]
    assert out["embeds"] == [{
        "target": "diagrams/Board.canvas",
        "resolved_path": "diagrams/Board.canvas",
        "is_valid": True,
        "is_embed": True,
    }]
    assert [b["target"] for b in out["broken"]] == ["Missing.canvas"]

    # A folder-scoped scan keeps canvas targets vault-wide.
    broken = iter_broken_links(graph, folder="notes")
    assert [b["target_link"] for b in broken] == ["Missing.canvas"]

    # find_orphans stays strictly Markdown-only
    orphans = find_orphans(graph)
    assert orphans["total_notes"] == 2
    assert all(not p.endswith(".canvas") for key in ("fully_isolated", "no_backlinks", "no_outlinks") for p in orphans[key])


def test_canvas_lazy_loader_behavior(monkeypatch):
    from some_vault_some_mcp.discovery import links as links_mod

    calls = []
    build = links_mod.build_canvas_index

    def spy(paths, notes):
        calls.append(paths)
        return build(paths, notes)

    monkeypatch.setattr(links_mod, "build_canvas_index", spy)
    contents = {"Board.canvas.md": "note", "a.md": "See [[Board.canvas.md]] and [[^ref.canvas]]."}
    assert list(iter_broken_links(GraphSnapshot(list(contents), contents))) == [
        {"source_path": "a.md", "target_link": "^ref.canvas", "line": 1}
    ]
    assert not calls

    contents["b.md"] = "[[One.canvas]] [[Two.canvas]] [[Three.canvas]]"
    assert len(list(iter_broken_links(GraphSnapshot(list(contents), contents)))) == 4
    assert calls == [[]]

    graph = GraphSnapshot(["c.md"], {"c.md": "[[Board.canvas^blk]]"}, canvases=["Board.canvas"])
    out = get_outlinks(graph, "c")
    assert out["valid"][0]["resolved_path"] == "Board.canvas"
    assert calls == [[], ["Board.canvas"]]

    without_canvas = GraphSnapshot(graph.paths, graph.contents)
    assert len(list(iter_broken_links(without_canvas))) == 1
    assert calls == [[], ["Board.canvas"], []]


def test_algorithms_use_only_the_snapshot(monkeypatch):
    def unexpected_walk(*args, **kwargs):
        pytest.fail("Graph queries must use the supplied inventory")

    monkeypatch.setattr("os.scandir", unexpected_walk)
    monkeypatch.setattr("os.walk", unexpected_walk)
    graph = GraphSnapshot(["A.md", "B.md", "C.md"], {"A.md": "[[B]]", "C.md": "[[B]]"})
    assert get_outlinks(graph, "A")["valid"][0]["resolved_path"] == "B.md"
    assert [row["source"] for row in get_backlinks(graph, "B")] == ["A.md", "C.md"]
    assert list(iter_broken_links(graph)) == []
    assert find_orphans(graph)["no_backlinks"] == ["A.md", "C.md"]
    assert get_graph_neighbors(graph, "A", depth=2) == [
        {"path": "B.md", "depth": 1, "direction": "outbound"}
    ]
