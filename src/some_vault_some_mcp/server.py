"""Single-vault server entry point."""

from fastmcp import FastMCP

from .config import VaultMcpConfig
from .core.embeddings import EmbeddingProvider
from .search.lifecycle import IndexGate


def build_server(config: VaultMcpConfig, provider: EmbeddingProvider | None, gate: IndexGate | None = None,
                 *, navigation_only: bool = False) -> FastMCP:
    """Build the single-vault MCP server using the common tool dispatcher."""
    from .mcp.server import build_single_server
    return build_single_server(config, provider, gate, navigation_only)
