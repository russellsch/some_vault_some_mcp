from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.server import build_server


async def test_daily_content_and_template_are_mutually_exclusive(tmp_path):
    (tmp_path / "template.md").write_text("Today is {{date}}")
    async with Client(build_server(VaultMcpConfig(vault_path=str(tmp_path)), None)) as client:
        for content, template in (("body", "template"), ("", "template"), ("body", ""), ("", "")):
            result = await client.call_tool("create_daily_note", {
                "date": "2026-01-01", "content": content, "template_path": template,
            }, raise_on_error=False)
            assert result.is_error
            assert "content" in result.content[0].text and "template_path" in result.content[0].text
            assert not (tmp_path / "2026-01-01.md").exists()

        await client.call_tool("create_daily_note", {"date": "2026-01-01", "content": "body"})
        await client.call_tool("create_daily_note", {"date": "2026-01-02", "template_path": "template"})
        assert (tmp_path / "2026-01-01.md").read_text() == "body"
        assert (tmp_path / "2026-01-02.md").read_text() == "Today is 2026-01-02"
