import json

from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.server import build_server
from some_vault_some_mcp.tools.links import find_broken_links, get_backlinks


def test_matching_source_lines(tmp_path):
    (tmp_path / "A.md").touch()
    (tmp_path / "source.md").write_text(
        "[[AB]]\n`[[A]]`\n中 ![[ A#h|x ]] [[A]]\n[[A]]\n[[AB]] [[AB]]"
    )
    assert get_backlinks(str(tmp_path), "A") == [
        {"source": "source.md", "line": 3, "context": "中 ![[ A#h|x ]] [[A]]"},
        {"source": "source.md", "line": 4, "context": "[[A]]"},
    ]
    assert [r["line"] for r in find_broken_links(str(tmp_path))] == [1, 5, 5]


async def test_one_file_cap_and_exact_total(tmp_path):
    (tmp_path / "source.md").write_text("[[AB]]\n`[[A]]`\n[[A]] [[C]]")
    hits = find_broken_links(str(tmp_path), max_results=2)
    assert [r["line"] for r in hits] == [1, 3]
    server = build_server(VaultMcpConfig(vault_path=str(tmp_path)), None)
    limited = await server.call_tool("find_broken_links", {"max_results": 2})
    data = json.loads(limited.content[0].text)
    assert data["truncated"] and "total" not in data and data["results"] == hits
    complete = await server.call_tool("find_broken_links", {"max_results": 3})
    data = json.loads(complete.content[0].text)
    assert data["total"] == 3 and not data["truncated"]
    async with Client(server) as client:
        invalid = await client.call_tool_mcp("find_broken_links", {"max_results": 0})
    assert invalid.is_error


async def test_single_vault_mcp_canvas_links_exclusions_symlinks_and_tool_gating(tmp_path):
    import os
    from some_vault_some_mcp.config import ToolOverride

    (tmp_path / "Board.CANVAS").write_text('{"nodes":[{"id":"1","type":"text","text":"[[not-a-note]]"}]}')
    (tmp_path / "_templates").mkdir()
    (tmp_path / "_templates" / "Tpl.canvas").write_text("{}")
    os.symlink(tmp_path / "Board.CANVAS", tmp_path / "Alias.canvas")
    (tmp_path / "Note.md").write_text(
        "[[Board.CANVAS]] [[Tpl.canvas]] [[Alias.canvas]]\n",
        encoding="utf-8",
    )

    cfg = VaultMcpConfig(vault_path=str(tmp_path), excluded_dirs=["_templates"])
    server = build_server(cfg, None)
    broken = json.loads((await server.call_tool("find_broken_links", {})).content[0].text)
    assert [r["target_link"] for r in broken["results"]] == ["Tpl.canvas", "Alias.canvas"]
    out = json.loads((await server.call_tool("get_outlinks", {"path": "Note"})).content[0].text)
    assert [e["resolved_path"] for e in out["valid"]] == ["Board.CANVAS"]
    assert [e["target"] for e in out["broken"]] == ["Tpl.canvas", "Alias.canvas"]

    # Disabling list_canvases disables canvas resolution in both tools
    disabled = build_server(VaultMcpConfig(vault_path=str(tmp_path), disabled_tools={"list_canvases"}), None)
    broken_dis = json.loads((await disabled.call_tool("find_broken_links", {})).content[0].text)
    assert "Board.CANVAS" in [r["target_link"] for r in broken_dis["results"]]
    out_dis = json.loads((await disabled.call_tool("get_outlinks", {"path": "Note"})).content[0].text)
    assert out_dis["valid"] == []

    # Renaming list_canvases preserves canvas resolution
    renamed = build_server(
        VaultMcpConfig(
            vault_path=str(tmp_path),
            excluded_dirs=["_templates"],
            tool_overrides={"list_canvases": ToolOverride(name="canvases")},
        ),
        None,
    )
    out_ren = json.loads((await renamed.call_tool("get_outlinks", {"path": "Note"})).content[0].text)
    assert [e["resolved_path"] for e in out_ren["valid"]] == ["Board.CANVAS"]
