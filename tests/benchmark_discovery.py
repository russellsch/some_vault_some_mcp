"""Opt-in WP-00 baseline. Run with uv run --frozen python -m tests.benchmark_discovery."""

import asyncio
from contextlib import ExitStack
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import random
from tempfile import TemporaryDirectory
from time import perf_counter
import tracemalloc
from unittest.mock import patch

from fastmcp import Client

from some_vault_some_mcp.vault import view as shared_view
from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.core import note_source
from some_vault_some_mcp.core.embeddings import MockProvider
from some_vault_some_mcp.core.indexer import full_index
from some_vault_some_mcp.server import build_server
from some_vault_some_mcp.permissions.config import load_shared
from some_vault_some_mcp.vault.runtime import Service
from some_vault_some_mcp.mcp.server import build_shared_server
from some_vault_some_mcp.search import local as local_search


async def measure(server, size, mode):
    calls = [
        ("list_files", {}),
        ("get_tags", {}),
        ("get_backlinks", {"path": "n00000.md"}),
        ("get_graph_neighbors", {"path": "n00000.md", "depth": 2}),
        ("find_broken_links", {}),
    ] if mode == "local" else []
    calls.append(("list_files", {"tags": ["group0"]}))
    calls.extend(("search", {"mode": kind, "query": "orchard", "top_k": 10})
                 for kind in ("exact", "semantic", "hybrid"))

    def counted(read):
        def wrapper(*args, **kwargs):
            nonlocal reads
            result = read(*args, **kwargs)
            reads += 1
            return result
        return wrapper

    async with Client(server) as client:
        with ExitStack() as stack:
            for module, name in ((shared_view, "read_bytes"), (note_source, "read_snapshot"),
                                 (local_search, "read_snapshot")):
                stack.enter_context(patch.object(module, name, counted(getattr(module, name))))
            for tool, args in calls:
                reads = 0
                await client.call_tool(tool, args)  # Warm the exact request first.
                reads = 0
                tracemalloc.start()
                start = perf_counter()
                result = await client.call_tool(tool, args)
                elapsed = perf_counter() - start
                peak = tracemalloc.get_traced_memory()[1]
                tracemalloc.stop()
                data = json.loads(result.content[0].text)
                if data.get("partial") or (tool == "search" and not data["hits"]):
                    raise RuntimeError((tool, args, data))
                print(json.dumps(dict(notes=size, mode=mode, tool=tool, args=args, reads=reads,
                                      ms=round(elapsed * 1000, 2), peak_bytes=peak)), flush=True)


async def run(base, size):
    start = perf_counter()
    root = base / "vault"
    root.mkdir()
    groups = [i % 10 for i in range(size)]
    random.Random(42).shuffle(groups)
    for i, group in enumerate(groups):
        text = f"---\ntags: [group{group}]\n---\nAn orchard {i} links to [[n{(i+1) % size:05}]].\n"
        (root / f"n{i:05}.md").write_text(text, encoding="utf-8")
    built = perf_counter()
    provider = MockProvider()
    config = VaultMcpConfig(vault_path=str(root), db_path=str(base / "db.lance"))
    full_index(str(root), config.db_path, provider)
    print(json.dumps(dict(notes=size, setup_s=round(built-start, 3), local_index_s=round(perf_counter()-built, 3))))
    local = build_server(config, provider)
    try:
        await measure(local, size, "local")
    finally:
        local._local_runtime.close()

    policy = base / "policy.yml"
    policy.write_text(json.dumps({
        "index_root": str(base / "state"), "features": {"semantic_search": True},
        "vaults": {"bench": {"path": str(root)}},
        "identities": {"reader": {"token_env": "BENCH_TOKEN",
                                  "access": {"bench": [{"folder": "/", "allow": ["read"]}]}}},
    }), encoding="utf-8")
    start = perf_counter()
    with Service(load_shared(str(policy)), VaultMcpConfig(), provider) as service:
        runtime = service.runtimes["bench"]
        runtime.index.worker.join()
        if not runtime.index.gate.is_ready:
            raise RuntimeError(runtime.index.gate.error)
        print(json.dumps(dict(notes=size, shared_startup_s=round(perf_counter()-start, 3))))
        await measure(build_shared_server(service, "reader"), size, "shared")


if __name__ == "__main__":
    print(json.dumps(dict(platform=platform.platform(), cpus=os.cpu_count(), python=platform.python_version(),
                          versions={pkg: version(pkg) for pkg in ("lancedb", "fastmcp", "mcp")})))
    for count in (100, 1000, 10000):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {"VAULT_LOCK_DIR": str(Path(tmp) / "locks")}):
            asyncio.run(run(Path(tmp), count))
