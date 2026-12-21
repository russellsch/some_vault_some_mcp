import json
from pathlib import Path

import pytest
from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.server import build_server


@pytest.mark.parametrize("kind", ["node", "edge"])
async def test_validate_ids_before_removal(tmp_path, kind):
    original = (Path(__file__).parents[1] / "fixtures/vault/test-canvas.canvas").read_bytes()
    canvas = tmp_path / "board.canvas"
    canvas.write_bytes(original)
    target = json.loads(original)[kind + "s"][0]["id"]
    tool = f"remove_canvas_{kind}s"
    key = f"{kind}_ids"
    async with Client(build_server(VaultMcpConfig(vault_path=str(tmp_path)), None)) as client:
        for value in ([target, chr(28)], json.dumps([target, chr(28)]),
                      [], "[]", "[", json.dumps(target), json.dumps({target: True}), "null",
                      json.dumps([target, chr(0xd800)]),
                      json.dumps([target, 1]), json.dumps([target, ""]), json.dumps([target, " "])):
            result = await client.call_tool(tool, {"canvas_path": "board", key: value}, raise_on_error=False)
            assert result.is_error
            assert canvas.read_bytes() == original
        result = await client.call_tool(tool, {"canvas_path": "board", key: json.dumps([target])})
        assert not result.is_error
        assert target not in canvas.read_text()
