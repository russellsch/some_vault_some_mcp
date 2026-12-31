from some_vault_some_mcp.discovery.links import GraphSnapshot, get_outlinks, iter_broken_links


def test_image_links_resolve_only_discoverable_paths_and_keep_existing_links():
    source = "project/Index.md"
    vault = GraphSnapshot(
        [source, "Other.md"],
        {source: """[[Other]] [[Board.canvas]]
![Front](assets/front%20view.PNG)
[Image](../wide.jpg) [Shortest](literal%2520.png)
![[/assets/overview.png|600x400]]
[[overview.png]]
![[assets/literal%20.png#invert]]
[[project/../unavailable/overview.png]]
"""},
        canvases=["Board.canvas"],
        images=[
            "project/assets/front view.PNG",
            "wide.jpg",
            "assets/overview.png",
            "assets/literal%20.png",
            "other/overview.png",
        ],
    )

    out = get_outlinks(vault, source)
    assert [entry["resolved_path"] for entry in out["valid"]] == [
        "Other.md", "Board.canvas", "wide.jpg", "assets/literal%20.png"
    ]
    assert [entry["resolved_path"] for entry in out["embeds"]] == [
        "project/assets/front view.PNG", "assets/overview.png", "assets/literal%20.png"
    ]
    assert out["embeds"][1]["display_text"] == "600x400"
    assert out["broken"][0]["candidates"] == ["assets/overview.png", "other/overview.png"]
    assert "candidates" not in out["broken"][1]
    assert list(iter_broken_links(vault)) == [
        {
            "source_path": source,
            "target_link": "overview.png",
            "line": 5,
            "candidates": ["assets/overview.png", "other/overview.png"],
        },
        {"source_path": source, "target_link": "project/../unavailable/overview.png", "line": 7},
    ]


def test_image_references_ignore_code_external_urls_and_paths_outside_the_vault():
    source = "Index.md"
    vault = GraphSnapshot([source], {source: """# Overview
`![code](missing.png)` `[[missing.png]]`
![remote](https://example.test/image.png)
![remote](//example.test/image.png)

```markdown
![fenced](missing.png)
[[missing.png]]
```

> Reference
> ![Missing image][figure]

[figure]: missing.jpeg

![Outside](../elsewhere.png)
"""}, images=["elsewhere.png"])
    assert list(iter_broken_links(vault)) == [
        {"source_path": source, "target_link": "missing.jpeg", "line": 12},
        {"source_path": source, "target_link": "../elsewhere.png", "line": 16},
    ]
    assert not list(iter_broken_links(GraphSnapshot(vault.paths, vault.contents)))


def test_bom_fence_and_mixed_same_line_order():
    source = "Index.md"
    vault = GraphSnapshot([source], {source: """\ufeff```md
![skip](missing.png)
```

> ![first](first.png) ![[second.png]] ![third](third.png)
"""}, images=[])
    out = get_outlinks(vault, source)
    assert [entry["target"] for entry in out["embeds"]] == ["first.png", "second.png", "third.png"]
    assert [entry["line"] for entry in iter_broken_links(vault)] == [5, 5, 5]


def test_ambiguous_candidates_are_capped_and_rooted_missing_target_stays_unresolved():
    source = "Index.md"
    paths = [f"{index:02}/photo.png" for index in range(50)]
    vault = GraphSnapshot([source], {source: "[[photo.png]] ![[/private/photo.png]]"}, images=paths)
    out = get_outlinks(vault, source)
    candidate_info = out["broken"][0]
    assert candidate_info["candidates"] == paths[:16]
    assert candidate_info["candidates_truncated"]
    assert out["embeds"][0]["resolved_path"] is None
    assert "candidates" not in out["embeds"][0]
    assert next(iter_broken_links(vault))["candidates"] == paths[:16]


def test_rooted_nested_embed_never_resolves_to_a_different_visible_file():
    source = "notes/Index.md"
    visible = ["elsewhere/private/photo.png", "private/Photo.png"]
    vault = GraphSnapshot([source], {source: "![[/private/photo.png]]"}, images=visible)
    assert get_outlinks(vault, source)["embeds"][0]["resolved_path"] is None
    assert next(iter_broken_links(vault))["target_link"] == "/private/photo.png"
