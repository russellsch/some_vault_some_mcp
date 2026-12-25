"""Authenticated network transports over a single shared vault runtime."""

import hmac
import ipaddress
import logging
import os
import re
from contextlib import AsyncExitStack, asynccontextmanager
from urllib.parse import urlsplit

from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.http import create_sse_app
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.routing import Router

from .shared_policy import token_values

log = logging.getLogger(__name__)


class _PrincipalToken(TokenVerifier):
    def __init__(self, identity: str, token: str):
        super().__init__()
        self.identity = identity
        self.expected = token.encode("ascii")

    async def verify_token(self, token: str) -> AccessToken | None:
        if hmac.compare_digest(token.encode("utf-8"), self.expected):
            return AccessToken(token=token, client_id=self.identity, subject=self.identity, scopes=[])
        return None


def _listener(host: str, port: int) -> tuple[str, int]:
    if host.lower() == "localhost":
        host = "127.0.0.1"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        raise ValueError("Shared MCP requires a loopback listener") from None
    if not ip.is_loopback or getattr(ip, "scope_id", None) is not None:
        raise ValueError("Shared MCP requires a loopback listener")
    if type(port) is not int or not 0 < port <= 65535:
        raise ValueError("Shared MCP requires a valid listener port")
    return str(ip), port


def _authority(host: str, port: int) -> str:
    if ":" in host:
        host = f"[{host}]"
    return f"{host}:{port}"


def _public_hosts() -> dict[str, str]:
    configured = os.environ.get("VAULT_MCP_PUBLIC_ORIGIN")
    if configured is None:
        return {}
    try:
        if not configured.isascii() or any(ord(char) <= 32 or ord(char) == 127 for char in configured):
            raise ValueError()
        url = urlsplit(configured)
        host = url.hostname
        if (url.scheme != "https" or not host or url.path not in {"", "/"} or url.query or url.fragment
                or url.username is not None or "*" in url.netloc or "?" in configured or "#" in configured):
            raise ValueError()
        try:
            host = str(ipaddress.ip_address(host))
        except ValueError:
            if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*", host):
                raise ValueError() from None
        port = url.port if url.port is not None else 443
        explicit = _authority(host, port)
        default = explicit.removesuffix(":443") if port == 443 else explicit
        if not port or url.netloc.lower() not in {explicit, default}:
            raise ValueError()
    except ValueError:
        raise ValueError("VAULT_MCP_PUBLIC_ORIGIN must be a single HTTPS origin") from None
    return {explicit: f"https://{default}", default: f"https://{default}"}


def _allowed_hosts(host: str, port: int) -> dict[str, str]:
    allowed = {}
    for name in {host, "localhost"}:
        authority = _authority(name, port)
        default = authority.removesuffix(":80") if port == 80 else authority
        allowed[authority] = allowed[default] = f"http://{default}"
    for authority, origin in _public_hosts().items():
        if authority in allowed:
            raise ValueError("The public HTTPS origin must differ from the local HTTP listener")
        allowed[authority] = origin
    return allowed


def _origin_matches(origin: str, expected: str) -> bool:
    origin = origin.lower()
    if origin == expected:
        return True
    return urlsplit(expected).port is None and origin == expected + (":443" if expected.startswith("https:") else ":80")


def build_app(service, host: str, port: int):
    from .shared_server import build_shared_server

    host, port = _listener(host, port)
    hosts = _allowed_hosts(host, port)
    principals = []
    for identity, token in token_values(service.policy).items():
        mcp = build_shared_server(service, identity)
        auth = _PrincipalToken(identity, token)
        streamable = mcp.http_app(path="/mcp", transport="streamable-http", auth=auth,
                                  host_origin_protection=False, stateless_http=False, json_response=True)
        sse = create_sse_app(mcp, message_path="/messages/", sse_path="/sse", auth=auth)
        principals.append((auth.expected, streamable, sse))

    @asynccontextmanager
    async def lifespan(_router):
        async with AsyncExitStack() as stack:
            for _, streamable, sse in principals:
                await stack.enter_async_context(streamable.router.lifespan_context(streamable))
                await stack.enter_async_context(sse.router.lifespan_context(sse))
            yield

    lifecycle = Router(lifespan=lifespan)

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            await lifecycle(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        headers = Headers(scope=scope)
        host_values = headers.getlist("host")
        expected = hosts.get(host_values[0].lower()) if len(host_values) == 1 else None
        if expected is None:
            return await Response("Misdirected Request", 421)(scope, receive, send)
        origins = headers.getlist("origin")
        if origins and (len(origins) != 1 or not _origin_matches(origins[0], expected)):
            return await Response("Forbidden Origin", 403)(scope, receive, send)
        auth_values = headers.getlist("authorization")
        if len(auth_values) == 1 and auth_values[0][:7].lower() == "bearer ":
            presented = auth_values[0][7:].encode("latin-1")
            for token, streamable, sse in principals:
                if hmac.compare_digest(token, presented):
                    break
            else:
                streamable = sse = None
        else:
            streamable = sse = None
        if streamable is None:
            return await Response("Unauthorized", 401, {"WWW-Authenticate": "Bearer"})(scope, receive, send)

        path = scope["path"]
        if path.endswith("/") and path != "/":
            path = path[:-1]
        if path not in {"/mcp", "/sse", "/messages"}:
            return await Response(status_code=404)(scope, receive, send)
        sessions = headers.getlist("mcp-session-id")
        versions = headers.getlist("mcp-protocol-version")
        if len(sessions) > 1 or len(versions) > 1:
            return await Response(status_code=400)(scope, receive, send)
        if sessions and (path != "/mcp" or versions and versions[0] not in HANDSHAKE_PROTOCOL_VERSIONS):
            return await Response(status_code=404)(scope, receive, send)
        # No event store is attached to these transports. A fresh connection
        # cannot replay data from an old one, even with the same bearer token.
        if "last-event-id" in headers:
            return await Response(status_code=404)(scope, receive, send)
        target = streamable if path == "/mcp" else sse
        # Avoid a redirect to the backend HTTP scheme for SSE posts at /messages.
        return await target(dict(scope, path="/messages/" if path == "/messages" else path), receive, send)

    return app


def serve_network(service, host: str, port: int) -> None:
    import uvicorn

    host, port = _listener(host, port)

    class SharedServer(uvicorn.Server):
        async def shutdown(self, sockets=None):
            await super().shutdown(sockets=sockets)
            # Uvicorn re-raises SIGTERM before the CLI context manager can unwind.
            log.info("Closing shared vault service")
            service.close()
            log.info("Shared vault service closed")

    config = uvicorn.Config(build_app(service, host, port), host=host, port=port, proxy_headers=False,
                            access_log=False, lifespan="on", timeout_graceful_shutdown=10)
    if config.workers > 1:
        log.error("Shared MCP requires a single Uvicorn worker")
        raise SystemExit(3)
    server = SharedServer(config)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    if not server.started:
        raise SystemExit(3)  # Match uvicorn.run's startup failure status.
