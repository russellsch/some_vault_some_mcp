"""Semantic quality tests — verify real embeddings produce meaningful search results.

Uses FastEmbedProvider (nomic-embed-text-v1.5-Q) to validate the full pipeline:
chunking, embedding, LanceDB storage, vector search.
"""

import pytest
from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.core.embeddings import FastEmbedProvider
from some_vault_some_mcp.core.indexer import full_index
from some_vault_some_mcp.server import build_server
from tests.integration.test_search_navigation import _search


@pytest.fixture(scope="session")
def fastembed_provider():
    return FastEmbedProvider()


THEME_DOCS = {
    "python.md": (
        "---\ntitle: Python Programming\n---\n\n"
        "Python is a high-level programming language. "
        "List comprehensions provide a concise way to create lists. "
        "Decorators modify function behavior at definition time. "
        "The GIL limits true parallelism in CPython threads."
    ),
    "cooking.md": (
        "---\ntitle: Italian Cooking\n---\n\n"
        "Pasta should be cooked in salted boiling water until al dente. "
        "A proper ragu bolognese simmers for at least three hours. "
        "Fresh basil and mozzarella make a classic caprese salad."
    ),
    "music.md": (
        "---\ntitle: Music Theory\n---\n\n"
        "A major scale follows the pattern whole-whole-half-whole-whole-whole-half. "
        "Chords are built by stacking thirds above a root note. "
        "The circle of fifths maps key signatures and their relationships."
    ),
    "gardening.md": (
        "---\ntitle: Container Gardening\n---\n\n"
        "Tomatoes need full sun and consistent watering in containers. "
        "Herbs like basil and rosemary thrive in well-drained potting mix. "
        "Raised beds improve drainage and reduce soil compaction."
    ),
}


@pytest.mark.parametrize("query,title", [
    ("list comprehension decorator", "Python Programming"),
    ("how to make pasta sauce", "Italian Cooking"),
    ("chord progressions and scales", "Music Theory"),
    ("growing tomatoes in pots", "Container Gardening"),
])
async def test_semantic_search_finds_top_document(tmp_path, fastembed_provider, query, title):
    vault = tmp_path / "vault"
    vault.mkdir()
    for name, content in THEME_DOCS.items():
        (vault / name).write_text(content, encoding="utf-8")
    config = VaultMcpConfig(vault_path=str(vault), db_path=str(tmp_path / "vault.lance"))
    full_index(config.vault_path, config.db_path, fastembed_provider)
    async with Client(build_server(config, fastembed_provider)) as client:
        data = await _search(client, "semantic", query, top_k=4)
        assert data["hits"][0]["title"] == title
