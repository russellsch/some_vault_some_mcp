"""Score regressions against a real LanceDB index."""

import pytest
from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.core.embeddings import MockProvider
from some_vault_some_mcp.core.indexer import full_index
from some_vault_some_mcp.server import build_server
from tests.integration.test_search_navigation import _search

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
async def test_mcp_scores_are_bounded_integers(tmp_path, mode):
    vault = tmp_path / "vault"
    vault.mkdir()
    for name, body in (("art", "Painting and sculpture"), ("work", "School assignments")):
        (vault / f"{name}.md").write_text(body, encoding="utf-8")
    config = VaultMcpConfig(vault_path=str(vault), db_path=str(tmp_path / "db.lance"))
    provider = MockProvider()
    full_index(config.vault_path, config.db_path, provider)
    async with Client(build_server(config, provider)) as client:
        hits = (await _search(client, mode, "painting"))["hits"]
        assert {hit["path"] for hit in hits} == {"art.md", "work.md"}
        assert all(type(hit["score"]) is int and 0 <= hit["score"] <= 100 for hit in hits)
