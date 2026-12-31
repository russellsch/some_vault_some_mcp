"""The SDK's HTTP request budget includes JSON-RPC escaping and framing."""

import asyncio
import json
import os
import socket
import sys

import httpx2
import pytest
import uvicorn
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE as HTTP_LIMIT

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.server import build_server


def message(i, method, params):
    return json.dumps(dict(jsonrpc="2.0", id=i, method=method, params=params),
                      separators=(",", ":")).encode()


async def test_sse_framing_and_guarded_retry(tmp_path):
    path = tmp_path / "a.md"
    path.write_bytes(b"a")
    app = build_server(VaultMcpConfig(vault_path=str(tmp_path), enable_note_editing=True), None)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        config = uvicorn.Config(app.http_app(transport="sse"), log_level="error")
        server = uvicorn.Server(config)
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(30), httpx2.AsyncClient(base_url=url, timeout=10, trust_env=False) as http:
                while not server.started:
                    if task.done():
                        await task
                    await asyncio.sleep(.01)
                async with http.stream("GET", "/sse") as stream:
                    lines = stream.aiter_lines()

                    async def receive():
                        async for line in lines:
                            if line.startswith("data: "):
                                return line[6:]
                        pytest.fail("SSE stream closed")

                    endpoint = await receive()

                    async def post(body, status=202):
                        response = await http.post(endpoint, content=body, headers={"Content-Type": "application/json"})
                        assert response.status_code == status
                        if status == 202:
                            return json.loads(await receive())["result"]

                    await post(message(1, "initialize", dict(protocolVersion="2025-06-18", capabilities={},
                                                             clientInfo=dict(name="test", version="1"))))
                    await http.post(endpoint, json={"jsonrpc": "2.0", "method": "notifications/initialized"})

                    def request(i, args, tool="edit_note"):
                        return message(i, "tools/call", dict(name=tool, arguments=args))

                    for i, char in enumerate(("x", '"'), 2):
                        args = dict(path="a", old_string="a", new_string="", dry_run=True)
                        size = HTTP_LIMIT - len(request(i, args))
                        chars, extra = divmod(size, len(json.dumps(char)) - 2)
                        args["new_string"] = char*chars + "x"*extra
                        assert len(request(i, args)) == HTTP_LIMIT
                        preview = await post(request(i, args))
                        data = json.loads(preview["content"][0]["text"])
                        assert data["kind"] == "preview" and not preview.get("structuredContent")
                        args.pop("dry_run")
                        args["expected_revision"] = data["source_revision"]
                        await post(request(i+3, args), 413)
                        assert path.read_bytes() == b"a"
                    args["new_string"] = "done"
                    result = await post(request(9, args))
                    assert json.loads(result["content"][0]["text"])["kind"] == "edited"
                    assert path.read_bytes() == b"done"
                    path.write_bytes(b"x"*50000)
                    for num in (10, 11):
                        params = {"path": "a.md"}
                        if num == 11:
                            params["cursor"] = cursor
                        body = request(num, params, "get_note")
                        response = await post(body.ljust(HTTP_LIMIT, b" "))
                        page = json.loads(response["content"][0]["text"])
                        assert page["range"]["start_byte"] == (0 if num == 10 else end)
                        cursor, end = page["next_cursor"], page["range"]["end_byte"]
        finally:
            server.should_exit = True
            await task


async def test_stdio_plain_and_escaped_preview_beyond_http_limit(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    path = vault / "a.md"
    path.write_bytes(b"a")
    params = StdioServerParameters(
        command=sys.executable, args=["-B", "-m", "some_vault_some_mcp.cli", "serve", "--transport", "stdio"],
        env=dict(VAULT_PATH=str(vault), VAULT_ENABLE_NOTE_EDITING="true", EMBEDDING_PROVIDER="mock",
                 LANCE_DB_PATH=str(tmp_path / "db"), PATH=os.environ["PATH"]),
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await client.initialize()
        for text in ("x"*HTTP_LIMIT, '"' * (HTTP_LIMIT // 2)):
            result = await client.call_tool("edit_note", dict(path="a", old_string="a", new_string=text, dry_run=True))
            assert json.loads(result.content[0].text)["kind"] == "preview"
            assert not result.structured_content and path.read_bytes() == b"a"


async def test_native_image_envelope_boundary(tmp_path):
    from tests.integration.test_image_tools import png_with_size

    limit = 1024**2
    # Leave 1 KiB after base64 encoding for the wrapper and variable request ID.
    (tmp_path / "native.png").write_bytes(png_with_size((limit - 1024) // 4 * 3))
    server = build_server(VaultMcpConfig(vault_path=str(tmp_path), enable_images=True), None)
    app = server.http_app(stateless_http=True, json_response=True)
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    async with app.router.lifespan_context(app), httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://127.0.0.1", headers=headers
    ) as client:
        async def view(request_id):
            params = {"name": "view_image", "arguments": {"path": "native.png"}}
            response = await client.post("/mcp", content=message(request_id, "tools/call", params))
            assert response.status_code == 200, response.text[:300]
            envelope = response.json()
            assert envelope["id"] == request_id and len(response.content) <= limit
            metadata, image = envelope["result"]["content"]
            assert image["type"] == "image" and image["data"]
            return len(response.content), json.loads(metadata["text"])["preview"]

        size, preview = await view("x")
        assert not preview and limit - size > 100
        for delta in (-1, 0, 1):
            length, preview = await view("x" * (1 + limit - size + delta))
            assert preview == (delta > 0)
            if not preview:
                assert length == limit + delta
