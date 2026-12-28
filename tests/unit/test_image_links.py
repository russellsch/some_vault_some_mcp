from some_vault_some_mcp.tools.links import find_broken_links, get_outlinks


def test_image_links_resolve_only_discoverable_paths_and_keep_existing_links():
    source = "project/Index.md"
    vault = (
        [source, "Other.md"],
        {source: """[[Other]] [[Board.canvas]]
![Front](assets/front%20view.PNG)
[Image](../wide.jpg) [Shortest](literal%2520.png)
![[/assets/overview.png|600x400]]
[[overview.png]]
![[assets/literal%20.png#invert]]
[[project/../unavailable/overview.png]]
"""}
    )
    images = [
        "project/assets/front view.PNG",
        "wide.jpg",
        "assets/overview.png",
        "assets/literal%20.png",
        "other/overview.png",
    ]
    options = {"images": images, "canvases": ["Board.canvas"]}

    out = get_outlinks(vault, source, **options)
    assert [entry["resolved_path"] for entry in out["valid"]] == [
        "Other.md", "Board.canvas", "wide.jpg", "assets/literal%20.png"
    ]
    assert [entry["resolved_path"] for entry in out["embeds"]] == [
        "project/assets/front view.PNG", "assets/overview.png", "assets/literal%20.png"
    ]
    assert out["embeds"][1]["display_text"] == "600x400"
    assert out["broken"][0]["candidates"] == ["assets/overview.png", "other/overview.png"]
    assert "candidates" not in out["broken"][1]
    assert find_broken_links(vault, **options) == [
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
    vault = ([source], {source: """# Overview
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
"""})
    assert find_broken_links(vault, images=["elsewhere.png"]) == [
        {"source_path": source, "target_link": "missing.jpeg", "line": 12},
        {"source_path": source, "target_link": "../elsewhere.png", "line": 16},
    ]
    assert not find_broken_links(vault)
