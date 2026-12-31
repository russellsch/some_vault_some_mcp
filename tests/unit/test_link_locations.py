import json
import os

from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.server import build_server
from some_vault_some_mcp.discovery.links import GraphSnapshot, get_backlinks, iter_broken_links


def test_matching_source_lines():
    graph = GraphSnapshot(["A.md", "source.md"], {
        "A.md": "",
        "source.md": "[[AB]]\n`[[A]]`\n中 ![[ A#h|x ]] [[A]]\n[[A]]\n[[AB]] [[AB]]",
    })
    assert get_backlinks(graph, "A") == [
        {"source": "source.md", "line": 3, "context": "中 ![[ A#h|x ]] [[A]]"},
        {"source": "source.md", "line": 4, "context": "[[A]]"},
    ]
    assert [r["line"] for r in iter_broken_links(graph)] == [1, 5, 5]


async def test_one_file_cap_and_exact_total(tmp_path):
    (tmp_path / "source.md").write_text("[[AB]]\n`[[A]]`\n[[A]] [[C]]")
    server = build_server(VaultMcpConfig(vault_path=str(tmp_path)), None)
    limited = await server.call_tool("find_broken_links", {"max_results": 2})
    data = json.loads(limited.content[0].text)
    assert data["truncated"] and "total" not in data
    assert data["results"] == [
        {"source_path": "source.md", "target_link": "AB", "line": 1},
        {"source_path": "source.md", "target_link": "A", "line": 3},
    ]
    complete = await server.call_tool("find_broken_links", {"max_results": 3})
    data = json.loads(complete.content[0].text)
    assert data["total"] == 3 and not data["truncated"]
    async with Client(server) as client:
        invalid = await client.call_tool_mcp("find_broken_links", {"max_results": 0})
    assert invalid.is_error


async def test_single_vault_mcp_canvas_links_exclusions_symlinks_and_tool_gating(tmp_path):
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

    # Disabling list_files disables canvas resolution in both tools
    disabled = build_server(VaultMcpConfig(vault_path=str(tmp_path), disabled_tools={"list_files"}), None)
    broken_dis = json.loads((await disabled.call_tool("find_broken_links", {})).content[0].text)
    assert "Board.CANVAS" in [r["target_link"] for r in broken_dis["results"]]
    out_dis = json.loads((await disabled.call_tool("get_outlinks", {"path": "Note"})).content[0].text)
    assert out_dis["valid"] == []

    # Renaming list_files preserves canvas resolution
    renamed = build_server(
        VaultMcpConfig(
            vault_path=str(tmp_path),
            excluded_dirs=["_templates"],
            tool_overrides={"list_files": ToolOverride(name="canvases")},
        ),
        None,
    )
    out_ren = json.loads((await renamed.call_tool("get_outlinks", {"path": "Note"})).content[0].text)
    assert [e["resolved_path"] for e in out_ren["valid"]] == ["Board.CANVAS"]


async def test_graph_reflects_external_edits_and_deletions(tmp_path):
    source = tmp_path / "source.md"
    source.write_bytes(b"[[A]]")
    before = source.stat()
    (tmp_path / "A.md").touch()
    (tmp_path / "B.md").touch()
    server = build_server(VaultMcpConfig(vault_path=str(tmp_path)), None)

    async def backlinks(path):
        result = await server.call_tool("get_backlinks", {"path": path})
        return [item["source"] for item in json.loads(result.content[0].text)["results"]]

    assert await backlinks("A") == ["source.md"]
    source.write_bytes(b"[[B]]")
    os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert await backlinks("A") == []
    assert await backlinks("B") == ["source.md"]
    source.unlink()
    assert await backlinks("B") == []
