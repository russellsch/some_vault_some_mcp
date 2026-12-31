"""CLI entrypoint: some-vault-some-mcp serve

Boot sequence (§6.4):
1. Load config from env
2. Validate vault path
3. Initialize embedding provider
4. Validate/clean the generation manifest and dimensions
5. Start filesystem watcher in buffering mode
6. Build or reconcile the active index
7. Start MCP transport (SSE or stdio)
"""

import argparse
import hmac
import logging
import os
import sys
from pathlib import Path

logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


def _wait_for_ollama(url: str, timeout: int = 60) -> bool:
    """Poll Ollama health endpoint until it responds."""
    import time
    import urllib.request
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{url}/api/tags", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(2)
    return False


def serve(args) -> None:
    from .config import load_config
    from .vault.ownership import RootLock
    from .permissions.config import load_shared

    shared = "VAULT_CONFIG" in os.environ
    if not shared and os.getenv("VAULT_CONTAINER_DEFAULTS") == "1":
        os.environ.setdefault("MCP_HOST", "0.0.0.0")
        os.environ.setdefault("VAULT_PATH", "/opt/vault")
        os.environ.setdefault("LANCE_DB_PATH", "/opt/data/vault.lance")
    try:
        if shared:
            policy = load_shared(os.environ["VAULT_CONFIG"])
        config = load_config()
    except (ValueError, OSError) as exc:
        logger.error("Invalid configuration: %s", exc)
        sys.exit(1)

    # CLI args override env
    if args.transport:
        config.transport = args.transport
    if args.host:
        config.host = args.host
    if args.port:
        config.port = args.port

    if config.transport not in {"sse", "stdio", "http", "streamable-http"}:
        raise SystemExit("Unsupported transport")
    if args.navigation_only and args.reindex_force:
        raise SystemExit(2)
    if shared:
        return _serve_shared(args, config, policy)
    if config.transport not in {"sse", "stdio"}:
        raise SystemExit("Streamable HTTP requires VAULT_CONFIG")
    if not config.vault_path or not os.path.isdir(config.vault_path):
        raise SystemExit("Set VAULT_PATH to an existing vault directory.")
    try:
        from .shared_storage import physical_root, validate_layout, root_topology
        root = physical_root(config.vault_path)
        root_topology(root)
        if not args.navigation_only:
            if config.excluded_tags:
                config.db_path = config.private_index_path()
            else:
                validate_layout(str(Path(config.db_path).expanduser().resolve()), [str(root)])
        lock = RootLock(root, shared=False, configured=config.vault_path)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"Vault unavailable: {exc}") from None
    try:
        config.active.identity = lock.claim
        config.active.lock = lock
        config.vault_path = str(root)
        config.db_path = str(Path(config.db_path).expanduser().resolve() / (lock.witness or lock.activation))
        with lock.single_vault(config, write=not args.navigation_only, recover=not args.navigation_only):
            pass
        _serve_single_vault(args, config)
    finally:
        lock.close()


def _serve_shared(args, config, policy):
    from .core.embeddings import get_provider
    from .vault.runtime import Service
    from .permissions.config import token_values
    from .mcp.server import build_shared_server

    identity = os.environ.get("VAULT_IDENTITY")
    if config.transport == "stdio":
        if identity not in policy.identities:
            raise SystemExit("Set VAULT_IDENTITY to a configured identity for shared stdio")
    else:
        token_values(policy)
    config.excluded_dirs = policy.discovery_exclusions
    config.tool_overrides = policy.tool_overrides
    config.disabled_tools = set(policy.disabled_tools)
    provider = None
    if not args.navigation_only and any(v.features["semantic_search"] for v in policy.vaults.values()):
        try:
            provider = get_provider()
        except Exception:
            logger.exception("Embedding provider unavailable. Live tools remain available.")
    with Service(policy, config, provider, navigation_only=args.navigation_only, force=args.reindex_force) as service:
        if config.transport == "stdio":
            _run_transport(config, build_shared_server(service, identity))
        else:
            from .mcp.transport import serve_network
            serve_network(service, config.host, config.port)


def _serve_single_vault(args, config) -> None:
    from some_vault_some_mcp.core.embeddings import get_provider
    from some_vault_some_mcp.core.indexer import (
        _check_dimension_mismatch, _get_db, _get_table, check_and_maybe_migrate,
        cleanup_inactive_generations, full_index, incremental_index, has_compatible_index,
    )
    from some_vault_some_mcp.core.watcher import start_watcher
    from some_vault_some_mcp.server import build_server

    from .core.paths import configure_excluded_dirs
    configure_excluded_dirs(config.excluded_dirs)
    logger.info(f"Vault path: {config.vault_path}")
    if getattr(args, "navigation_only", False):
        if getattr(args, "reindex_force", False):
            logger.error("--navigation-only conflicts with --reindex-force")
            sys.exit(2)
        _run_single_vault_transport(config, build_server(config, None, navigation_only=True))
        return

    if config.excluded_tags:
        try:
            config.db_path = config.private_index_path()
        except (ValueError, OSError, RuntimeError) as exc:
            raise SystemExit(str(exc)) from None
    logger.info(f"LanceDB path: {config.db_path}")
    logger.info(f"Transport: {config.transport}")

    raw_db_path = Path(config.db_path).expanduser()
    resolved_db_path = raw_db_path.resolve()
    vault_root = Path(config.vault_path).resolve()
    cwd_root = Path.cwd().resolve()
    if not raw_db_path.is_absolute():
        logger.warning("LANCE_DB_PATH is relative; use a trusted absolute path outside the vault and workspace")
    if resolved_db_path.is_relative_to(vault_root):
        logger.warning("LANCE_DB_PATH is inside the vault; index data is attacker-accessible")
    if resolved_db_path.is_relative_to(cwd_root):
        logger.warning("LANCE_DB_PATH is inside the current working directory; use a trusted external location")

    # Step 1: wait for Ollama if using it
    provider_name = os.getenv("EMBEDDING_PROVIDER", "fastembed")
    if provider_name == "ollama":
        ollama_url = os.getenv("OLLAMA_URL", "http://localhost:11434")
        logger.info(f"Waiting for Ollama at {ollama_url}...")
        if not _wait_for_ollama(ollama_url):
            logger.warning(
                "Ollama not reachable after 60s — starting anyway, but embedding "
                "(indexing and semantic/hybrid search) will fail until it is up. "
                "Use EMBEDDING_PROVIDER=fastembed for a local, server-less provider."
            )

    # Step 2: initialize provider
    try:
        provider = get_provider()
        logger.info(f"Embedding provider: {provider_name} ({provider.dimensions} dims)")
    except ValueError as e:
        logger.error(f"Embedding provider error: {e}")
        sys.exit(1)

    # Step 3: clean only stale owned generations before any reader can open one.
    cleanup_inactive_generations(config.db_path)

    # Step 4: dimension check. An explicit forced rebuild is the only allowed
    # dimension migration path.
    db = _get_db(config.db_path)
    if not getattr(args, "reindex_force", False):
        try:
            _check_dimension_mismatch(db, provider.dimensions)
        except RuntimeError as e:
            logger.error(str(e))
            sys.exit(1)

    # Step 4: initial index + watcher
    from some_vault_some_mcp.server import IndexGate
    import threading

    gate = IndexGate()
    table = _get_table(db)
    index_options = {"verify_root": config.active.lock.verify}
    if config.excluded_tags:
        index_options["shared_config"] = config
    needs_full_index = table is None or not has_compatible_index(config.db_path, provider, shared=bool(config.excluded_tags))
    if not needs_full_index and check_and_maybe_migrate(db, config.db_path):
        logger.warning("Index schema is outdated — rebuilding from scratch (one-time reindex).")
        needs_full_index = True
    if getattr(args, "reindex_force", False):
        logger.info("--reindex-force: rebuilding the index from scratch.")
        needs_full_index = True

    # Complete startup recovery before watching or scanning the vault.
    mcp = build_server(config, provider, gate)

    # Capture changes before any scan. Full publication is refused if capture
    # cannot start, because a scan/cutover gap would otherwise lose changes.
    watcher = start_watcher(config.vault_path, config.db_path, provider, buffering=True,
                            index_options=dict(index_options, single_vault_config=config))

    def _background_index():
        try:
            with config.active.lock.single_vault(config):
                _build()
        except Exception as exc:
            gate.set_failed(str(exc))

    def _build():
        try:
            if needs_full_index:
                if watcher is None:
                    raise RuntimeError("filesystem watcher capture is unavailable; refusing full index publication")
                logger.info("Background full_index started (server is accepting connections)...")
                result = full_index(config.vault_path, config.db_path, provider, watcher=watcher, **index_options)
                logger.info(f"Full index complete: {result}")
            else:
                logger.info("Background incremental_index started (server is accepting connections)...")
                result = incremental_index(config.vault_path, config.db_path, provider, startup=True, **index_options)
                logger.info(f"Incremental index complete: {result}")
            gate.set_ready()
        except Exception as e:
            if watcher is not None:
                watcher.abort_cutover()
            logger.error(f"Background indexing failed: {e}")
            # A compatible published generation remains usable when a staged
            # rebuild fails. Keep search available in degraded mode; only fail
            # closed when there is no valid table to serve.
            if not has_compatible_index(config.db_path, provider, shared=bool(config.excluded_tags)):
                gate.set_failed(str(e))
            else:
                gate.set_ready()

    worker = threading.Thread(target=_background_index, daemon=True, name="background-indexer")
    worker.start()
    try:
        _run_single_vault_transport(config, mcp)
    finally:
        worker.join()
        if watcher is not None:
            watcher.stop()


def _run_single_vault_transport(config, mcp):
    try:
        if runtime := getattr(mcp, "_local_runtime", None):
            runtime.start_autosave()
        _run_transport(config, mcp)
    finally:
        if runtime := getattr(mcp, "_local_runtime", None):
            runtime.close()


def _run_transport(config, mcp):
    if config.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        import uvicorn

        loopback = config.host in ("127.0.0.1", "::1", "localhost")
        if not config.api_key and not loopback:
            logger.warning(
                f"Binding {config.host}:{config.port} with NO VAULT_API_KEY set — "
                "the vault is exposed to the network without authentication. Set "
                "VAULT_API_KEY, or bind 127.0.0.1."
            )

        sse_app = mcp.http_app(transport="sse")
        if config.api_key:
            app = _APIKeyMiddleware(sse_app, config.api_key, config.allow_unauth_sse)
            logger.info(f"Starting SSE with API key auth on {config.host}:{config.port}")
        else:
            app = _HealthMiddleware(sse_app)
            logger.info(f"Starting SSE on {config.host}:{config.port}")
        uvicorn.run(app, host=config.host, port=config.port)


def _health_response():
    return (
        {"type": "http.response.start", "status": 200,
         "headers": [(b"content-type", b"application/json")]},
        {"type": "http.response.body",
         "body": b'{"status":"ok","service":"some-vault-some-mcp"}'},
    )


class _HealthMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path", "") == "/":
            start, body = _health_response()
            await send(start)
            await send(body)
            return
        return await self.app(scope, receive, send)


class _APIKeyMiddleware:
    def __init__(self, app, api_key, allow_unauth_sse=False):
        self.app = app
        self._expected = f"Bearer {api_key}"
        self.allow_unauth_sse = allow_unauth_sse

    def _authorized(self, scope) -> bool:
        headers = dict(scope.get("headers", []))
        auth = headers.get(b"authorization", b"").decode()
        return hmac.compare_digest(auth, self._expected)

    async def __call__(self, scope, receive, send):
        stype = scope.get("type")
        if stype not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        # Never speak HTTP to a websocket — reject cleanly at the WS layer.
        if stype == "websocket":
            if self._authorized(scope):
                return await self.app(scope, receive, send)
            await send({"type": "websocket.close", "code": 1008})
            return
        path = scope.get("path", "")
        if path == "/":
            start, body = _health_response()
            await send(start)
            await send(body)
            return
        # Opt-in escape hatch for clients that cannot send a header on the SSE GET.
        if self.allow_unauth_sse and path in ("/sse", "/sse/"):
            return await self.app(scope, receive, send)
        if self._authorized(scope):
            return await self.app(scope, receive, send)
        await send({
            "type": "http.response.start",
            "status": 401,
            "headers": [(b"content-type", b"application/json")],
        })
        await send({
            "type": "http.response.body",
            "body": b'{"error":"unauthorized"}',
        })


def main():
    parser = argparse.ArgumentParser(prog="some-vault-some-mcp")
    sub = parser.add_subparsers(dest="command")

    serve_p = sub.add_parser("serve", help="Start the MCP server")
    serve_p.add_argument("--transport", choices=["sse", "stdio", "http", "streamable-http"], default=None)
    serve_p.add_argument("--host", default=None)
    serve_p.add_argument("--port", type=int, default=None)
    serve_p.add_argument("--navigation-only", action="store_true",
                         help="Serve note readers and lookup without indexing or writes")
    serve_p.add_argument("--reindex-force", action="store_true",
                         help="Drop the existing index and rebuild it from scratch")

    from .permissions.commands import configure_operator_commands
    configure_operator_commands(sub)
    from .images.upload import configure_upload
    configure_upload(sub)
    args = parser.parse_args()
    if hasattr(args, "func"):
        return args.func(args)
    if args.command == "serve":
        serve(args)
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
