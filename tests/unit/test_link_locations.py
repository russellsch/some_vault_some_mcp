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
    text = limited.content[0].text
    assert "Truncated" in text and "Total:" not in text and "[[C]]" not in text
    complete = await server.call_tool("find_broken_links", {"max_results": 3})
    assert "Total: 3" in complete.content[0].text
    async with Client(server) as client:
        invalid = await client.call_tool_mcp("find_broken_links", {"max_results": 0})
    assert invalid.is_error
