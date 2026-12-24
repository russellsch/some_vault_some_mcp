"""Exercise both authenticated transports through the real shared gateway."""

import asyncio
from contextlib import asynccontextmanager
import json
import secrets
import socket

import httpx2
import pytest
import uvicorn
import yaml

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.shared_policy import load_shared
from some_vault_some_mcp.shared_runtime import Service
from some_vault_some_mcp.shared_storage import enroll_root
from some_vault_some_mcp.shared_transport import build_app, serve_network


@pytest.fixture
def service(tmp_path, monkeypatch):
    for name in ("VAULT_PATH", "LANCE_DB_PATH", "VAULT_API_KEY", "VAULT_ALLOW_UNAUTH_SSE",
                 "VAULT_ENABLE_NOTE_EDITING", "VAULT_ENABLE_NOTE_SPLIT_APPLY", "VAULT_NOTE_SPLIT_GRAMMAR",
                 "VAULT_MCP_OVERRIDES", "some_vault_some_mcp_OVERRIDES", "VAULT_MCP_PUBLIC_ORIGIN"):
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
    policy = load_shared(str(path), require_tokens=True)
    for identity in data["vaults"]:
        try:
            enroll_root(policy, identity)
        except ValueError as exc:
            if "storage identity is unavailable" in str(exc) or "verified path comparison rules" in str(exc):
                pytest.skip(str(exc))
            raise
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
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))
    serve_network(shared, "localhost", 3789)
    assert callable(calls[0][0])
    assert calls[0][1] == {"host": "127.0.0.1", "port": 3789,
                          "proxy_headers": False, "access_log": False, "lifespan": "on"}
