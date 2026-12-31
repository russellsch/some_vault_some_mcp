"""Single-vault server entry point and index readiness."""

import threading

from fastmcp import FastMCP

from .config import VaultMcpConfig
from .core.embeddings import EmbeddingProvider


class IndexGate:
    """Signals whether the search index is ready for queries.

    Written once from the background indexing thread; read from tool handlers.
    """

    def __init__(self):
        self._ready = threading.Event()
        self._error: str | None = None

    @property
    def is_ready(self) -> bool:
        return self._ready.is_set() and self._error is None

    @property
    def error(self) -> str | None:
        return self._error

    def set_ready(self):
        self._ready.set()

    def set_failed(self, error: str):
        self._error = error
        self._ready.set()

    def reset_to_ready(self):
        """Clear a prior failure so a manual vault_reindex can recover without a restart."""
        self._error = None
        self._ready.set()


def build_server(config: VaultMcpConfig, provider: EmbeddingProvider | None, gate: IndexGate | None = None,
                 *, navigation_only: bool = False) -> FastMCP:
    """Build the single-vault MCP server using the common tool dispatcher."""
    from .mcp.server import build_single_server
    return build_single_server(config, provider, gate, navigation_only)
