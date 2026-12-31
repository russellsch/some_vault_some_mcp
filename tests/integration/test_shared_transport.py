"""Exercise both authenticated transports through the real shared gateway."""

import asyncio
from contextlib import asynccontextmanager
import json
import multiprocessing
import os
import secrets
import signal
import socket

import httpx2
import pytest
import uvicorn
import yaml

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.permissions.config import load_shared
from some_vault_some_mcp.shared_runtime import Service
from some_vault_some_mcp.mcp.transport import build_app, serve_network


@pytest.fixture
def network_policy(tmp_path, monkeypatch):
    for name in ("VAULT_PATH", "LANCE_DB_PATH", "VAULT_API_KEY", "VAULT_ALLOW_UNAUTH_SSE",
                 "VAULT_ENABLE_NOTE_EDITING", "VAULT_ENABLE_NOTE_SPLIT_APPLY", "VAULT_NOTE_SPLIT_GRAMMAR",
                 "VAULT_MCP_OVERRIDES", "some_vault_some_mcp_OVERRIDES", "VAULT_MCP_PUBLIC_ORIGIN", "WEB_CONCURRENCY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VAULT_LOCK_DIR", str(tmp_path / "locks"))
    data = {"index_root": str(tmp_path / "state"), "features": {"semantic_search": False},
            "vaults": {}, "identities": {}}
    tokens = {}
    for identity in ("a", "b"):
        root = tmp_path / identity
        root.mkdir()
        (root / "Plan.md").write_text(f"private marker for {identity}")
        data["vaults"][identity] = {"path": str(root)}
        env_name = f"TEST_SHARED_TOKEN_{identity.upper()}"
        token = secrets.token_urlsafe(32)
        tokens[identity] = f"Bearer {token}"
        monkeypatch.setenv(env_name, token)
        data["identities"][identity] = {
            "token_env": env_name,
            "access": {identity: [{"folder": "/", "allow": ["read"]}]},
        }
    path = tmp_path / "policy.yaml"
    path.write_text(yaml.safe_dump(data))
    return path, tokens


@pytest.fixture
def service(network_policy):
    path, tokens = network_policy
    policy = load_shared(str(path), require_tokens=True)
    with Service(policy, VaultMcpConfig(), navigation_only=True) as shared:
        yield shared, tokens


@asynccontextmanager
async def listening(shared):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        app = build_app(shared, "127.0.0.1", port)
        config = uvicorn.Config(app, log_level="error", proxy_headers=False, lifespan="on")
        server = uvicorn.Server(config)
        background = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(20):
                while not server.started:
                    if background.done():
                        await background
                        pytest.fail("ASGI startup failed")
                    await asyncio.sleep(0.01)
                async with httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
                    yield client
        finally:
            server.should_exit = True
            async with asyncio.timeout(10):
                await background


def rpc(method, params=None, request_id=1):
    message = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        message["id"] = request_id
    if params is not None:
        message["params"] = params
    return message


def initialize():
    return rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                              "clientInfo": {"name": "integration-test", "version": "1"}})


def auth(token, **headers):
    return {"Authorization": token, **headers}


async def next_sse_data(lines):
    async for line in lines:
        if line.startswith("data: "):
            return line.removeprefix("data: ")
    pytest.fail("SSE endpoint closed without an event")


async def test_both_transports_isolate_sessions_and_dispatch(service):
    shared, tokens = service
    async with listening(shared) as client:
        transport_headers = {"Accept": "application/json, text/event-stream"}
        logins = {}
        for identity, token in tokens.items():
            headers = auth(token, **transport_headers)
            opening = await client.post("/mcp", json=initialize(), headers=headers)
            assert opening.status_code == 200
            headers["Mcp-Session-Id"] = opening.headers["mcp-session-id"]
            headers["MCP-Protocol-Version"] = opening.json()["result"]["protocolVersion"]
            assert (await client.post("/mcp", headers=headers,
                                      json=rpc("notifications/initialized", request_id=None))).status_code == 202
            logins[identity] = headers
        request_a = rpc("tools/call", {"name": "get_note", "arguments": {"path": "Plan.md"}})
        wrong_http = {**logins["a"], "Authorization": tokens["b"]}
        assert (await client.post("/mcp", json=request_a, headers=wrong_http)).status_code == 404
        assert (await client.get("/mcp", headers=wrong_http)).status_code == 404
        assert (await client.delete("/mcp", headers=wrong_http)).status_code == 404
        modern_wrong = {**wrong_http, "MCP-Protocol-Version": "2026-07-28"}
        assert (await client.post("/mcp", json=request_a, headers=modern_wrong)).status_code == 404
        assert (await client.post("/mcp", json=initialize(), headers=transport_headers)).status_code == 401

        async with client.stream("GET", "/sse", headers=auth(tokens["b"])) as stream:
            assert stream.status_code == 200
            lines = stream.aiter_lines()
            endpoint = await next_sse_data(lines)
            assert endpoint.startswith("/messages/?session_id=")
            assert (await client.post(endpoint, json=initialize())).status_code == 401
            assert (await client.post(endpoint, json=initialize(), headers=auth(tokens["a"]))).status_code == 404
            assert (await client.post(endpoint.replace("/messages/", "/messages"), json=initialize(),
                                      headers=auth(tokens["b"]))).status_code == 202
            assert "result" in json.loads(await next_sse_data(lines))
            assert (await client.post(endpoint, headers=auth(tokens["b"]),
                                      json=rpc("notifications/initialized", request_id=None))).status_code == 202

            async with client.stream("GET", "/mcp", headers=logins["a"]) as http_stream:
                assert http_stream.status_code == 200
                response_a = await client.post("/mcp", json=request_a, headers=logins["a"])
                assert response_a.status_code == 200
                assert "private marker for a" in response_a.text and "private marker for b" not in response_a.text
                assert (await client.post(endpoint, json=request_a, headers=auth(tokens["b"]))).status_code == 202
                response_b = await next_sse_data(lines)
                assert "private marker for b" in response_b and "private marker for a" not in response_b
            assert (await client.delete("/mcp", headers=logins["a"])).status_code == 200
            assert (await client.get("/mcp", headers=logins["a"])).status_code == 404

        async with client.stream("GET", "/sse", headers=auth(tokens["b"])) as fresh:
            new_endpoint = await next_sse_data(fresh.aiter_lines())
            assert new_endpoint != endpoint
        assert (await client.get("/sse", headers=auth(tokens["b"], **{"Last-Event-ID": "old"}))).status_code == 404


async def test_host_origin_and_authentication_guard_every_route(service, monkeypatch):
    shared, tokens = service
    monkeypatch.setenv("VAULT_MCP_PUBLIC_ORIGIN", "https://vault.example.test")
    async with listening(shared) as client:
        for method, path in (("GET", "/"), ("GET", "/sse"), ("POST", "/messages/"), ("DELETE", "/mcp")):
            response = await client.request(method, path)
            assert response.status_code == 401 and response.headers["www-authenticate"] == "Bearer"
        assert (await client.get("/", headers=auth(tokens["a"], Host="untrusted.test"))).status_code == 421
        assert (await client.get("/", headers=auth(tokens["a"], Origin="https://untrusted.test"))).status_code == 403
        assert (await client.get("/", headers=auth(tokens["a"], Origin="null"))).status_code == 403
        assert (await client.get("/", headers=[("Authorization", tokens["a"]),
                                               ("Authorization", tokens["b"])])).status_code == 401
        simulated_proxy = auth(tokens["a"], Host="vault.example.test", Origin="https://vault.example.test",
                               Accept="application/json, text/event-stream")
        response = await client.post("/mcp", json=initialize(), headers=simulated_proxy)
        assert response.status_code == 200 and "mcp-session-id" in response.headers
        simulated_proxy["Origin"] = "http://vault.example.test"
        assert (await client.post("/mcp", json=initialize(), headers=simulated_proxy)).status_code == 403


@pytest.mark.parametrize("public_origin", ["http://vault.example.test", "https://*", "https://vault.test/path"])
def test_network_requires_a_loopback_listener_and_https_proxy_origin(service, monkeypatch, public_origin):
    shared, _ = service
    with pytest.raises(ValueError, match="loopback"):
        build_app(shared, "0.0.0.0", 3789)
    monkeypatch.setenv("VAULT_MCP_PUBLIC_ORIGIN", public_origin)
    with pytest.raises(ValueError, match="single HTTPS origin"):
        build_app(shared, "127.0.0.1", 3789)


def test_serve_network_ignores_forwarded_headers(service, monkeypatch):
    shared, _ = service
    calls = []

    def run(server):
        server.started = True
        calls.append(server.config)

    monkeypatch.setattr(uvicorn.Server, "run", run)
    serve_network(shared, "localhost", 3789)
    config, = calls
    assert callable(config.app)
    assert (config.host, config.port) == ("127.0.0.1", 3789)
    assert not config.proxy_headers and not config.access_log
    assert config.lifespan == "on" and config.timeout_graceful_shutdown == 10


def test_shared_network_rejects_multiple_workers(service, monkeypatch):
    shared, _ = service
    monkeypatch.setenv("WEB_CONCURRENCY", "2")
    with pytest.raises(SystemExit) as error:
        serve_network(shared, "localhost", 3789)
    assert error.value.code == 3


def test_close_drains_other_vaults_and_propagates_failure(service, monkeypatch):
    shared, _ = service
    first, second = shared.runtimes.values()
    close = first.close

    def fail_after_close():
        close()
        raise OSError("cleanup failed")

    monkeypatch.setattr(first, "close", fail_after_close)
    with pytest.raises(OSError, match="cleanup failed"):
        shared.close()
    assert second.lock is None
    shared.close()  # The CLI context manager also closes the service.


def _serve_with_slow_append(path, port, writing, closing, release, closed):
    from sse_starlette.sse import AppStatus
    from some_vault_some_mcp.tools import write

    # Model a client stream that stays open even after the server gets SIGTERM.
    AppStatus.disable_automatic_graceful_drain()
    append = write.append_to_note

    async def delayed_append(*args, **kwargs):
        writing.set()
        assert release.wait(30)
        await append(*args, **kwargs)

    write.append_to_note = delayed_append
    with Service(load_shared(str(path), require_tokens=True), VaultMcpConfig()) as service:
        runtime = service.runtimes["a"]
        close = runtime.close

        def observed_close():
            closing.set()
            close()
            assert runtime.lock is None
            closed.set()

        runtime.close = observed_close
        serve_network(service, "127.0.0.1", port)


@pytest.mark.skipif(os.name == "nt", reason="Windows terminate() does not deliver SIGTERM")
async def test_sigterm_drains_write_before_releasing_vault(network_policy):
    path, tokens = network_policy
    data = yaml.safe_load(path.read_text())
    data["identities"]["a"]["access"]["a"][0]["allow"].append("append")
    path.write_text(yaml.safe_dump(data))
    ctx = multiprocessing.get_context("spawn")
    writing, closing, release, closed = (ctx.Event() for _ in range(4))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    child = ctx.Process(target=_serve_with_slow_append, args=(path, port, writing, closing, release, closed))
    child.start()
    try:
        async with httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
            headers = auth(tokens["a"], Accept="application/json, text/event-stream")
            async with asyncio.timeout(30):
                while True:
                    assert child.is_alive()
                    try:
                        opening = await client.post("/mcp", json=initialize(), headers=headers)
                        break
                    except httpx2.ConnectError:
                        await asyncio.sleep(0.05)
            headers["Mcp-Session-Id"] = opening.headers["mcp-session-id"]
            headers["MCP-Protocol-Version"] = opening.json()["result"]["protocolVersion"]
            ready = rpc("notifications/initialized", request_id=None)
            assert (await client.post("/mcp", headers=headers, json=ready)).status_code == 202
            async with (client.stream("GET", "/mcp", headers=headers) as stream,
                        client.stream("GET", "/sse", headers=auth(tokens["b"])) as sse):
                assert stream.status_code == sse.status_code == 200
                request = rpc("tools/call", {"name": "append_to_note",
                                             "arguments": {"path": "Plan.md", "content": "saved"}})
                post = asyncio.create_task(client.post("/mcp", headers=headers, json=request, timeout=30))
                try:
                    assert await asyncio.to_thread(writing.wait, 10)
                    child.terminate()
                    assert await asyncio.to_thread(closing.wait, 20)
                    assert not closed.is_set()
                    with Service(load_shared(str(path)), VaultMcpConfig()) as other:
                        assert not other.runtimes["a"].ready
                finally:
                    release.set()
                    await asyncio.gather(post, return_exceptions=True)
                await asyncio.to_thread(child.join, 10)
                assert child.exitcode in (0, -signal.SIGTERM) and closed.is_set()
    finally:
        release.set()
        if child.is_alive():
            child.kill()
        child.join(10)
    with Service(load_shared(str(path)), VaultMcpConfig()) as restarted:
        assert all(runtime.ready for runtime in restarted.runtimes.values())
    assert (path.parent / "a" / "Plan.md").read_bytes() == b"private marker for a\nsaved"


async def test_upload_helper_and_native_image_over_http(network_policy, tmp_path, monkeypatch, capsys):
    import base64
    from argparse import Namespace
    from io import BytesIO
    from fastmcp import Client
    from PIL import Image
    from some_vault_some_mcp.image_upload import upload_image

    path, tokens = network_policy
    config = yaml.safe_load(path.read_text())
    config["vaults"]["a"]["features"] = {"images": True}
    config["identities"]["a"]["access"]["a"][0]["allow"].append("create")
    config["identities"]["b"]["access"]["a"] = [{"note": "chart.png", "allow": ["read"]}]
    path.write_text(yaml.safe_dump(config))
    source = tmp_path / "local.png"
    Image.new("RGB", (23, 11), color=(31, 17, 99)).save(source)
    policy = load_shared(str(path), require_tokens=True)
    with Service(policy, VaultMcpConfig(), provider=None) as shared:
        async with listening(shared) as http:
            endpoint = str(http.base_url).rstrip("/") + "/mcp"
            monkeypatch.setenv("VAULT_UPLOAD_URL", endpoint)
            monkeypatch.setenv("VAULT_UPLOAD_TOKEN", tokens["a"].removeprefix("Bearer "))
            args = Namespace(source=str(source), path="chart.png", target_note=None, vault="a", tool="create_image")
            assert await upload_image(args) == 0
            assert json.loads(capsys.readouterr().out)["path"] == "chart.png"
            async with Client(endpoint, auth=tokens["b"].removeprefix("Bearer ")) as reader:
                result = await reader.call_tool("view_image", {"vault": "a", "path": "chart.png"})
                image = next(block for block in result.content if block.type == "image")
                with Image.open(BytesIO(base64.b64decode(image.data))) as received:
                    assert received.size == (23, 11) and received.getpixel((5, 5)) == (31, 17, 99)
