"""Unit tests for IndexGate and tool gating during background indexing."""

import asyncio
import json
import shutil
from pathlib import Path

import pytest

from some_vault_some_mcp.server import IndexGate, build_server
from some_vault_some_mcp.config import VaultMcpConfig, load_overrides
from some_vault_some_mcp.core.embeddings import MockProvider

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "vault"


# ── IndexGate unit tests ────────────────────────────────────────────────


class TestIndexGate:
    def test_not_ready_initially(self):
        g = IndexGate()
        assert g.is_ready is False
        assert g.error is None

    def test_ready_after_set(self):
        g = IndexGate()
        g.set_ready()
        assert g.is_ready is True
        assert g.error is None

    def test_failed_sets_error(self):
        g = IndexGate()
        g.set_failed("boom")
        assert g.is_ready is False
        assert g.error == "boom"

    def test_double_set_ready_is_idempotent(self):
        g = IndexGate()
        g.set_ready()
        g.set_ready()
        assert g.is_ready is True

    def test_set_ready_after_failed_stays_failed(self):
        g = IndexGate()
        g.set_failed("boom")
        g.set_ready()
        assert g.is_ready is False
        assert g.error == "boom"


# ── Tool-level gating tests ─────────────────────────────────────────────


def _make_config(tmp_path):
    overrides, disabled, _ = load_overrides(None)
    return VaultMcpConfig(
        vault_path=str(tmp_path / "vault"),
        db_path=str(tmp_path / "db.lance"),
        tool_overrides=overrides,
        disabled_tools=disabled,
    )


def _call_tool(mcp, name, args=None):
    """Call an MCP tool and decode its JSON result."""
    result = asyncio.run(mcp.call_tool(name, arguments=args or {}))
    return json.loads(result.content[0].text)


@pytest.fixture()
def vault(tmp_path):
    vault_dir = tmp_path / "vault"
    shutil.copytree(str(FIXTURES), str(vault_dir), ignore=shutil.ignore_patterns(".git"))
    return tmp_path


class TestToolGatingDuringIndexing:
    """Tools gated while gate is not ready."""

    def test_search_hybrid_gated(self, vault):
        gate = IndexGate()
        mcp = build_server(_make_config(vault), MockProvider(), gate)
        result = _call_tool(mcp, "search", {"query": "test", "mode": "hybrid"})
        assert result["code"] == "SEARCH_UNAVAILABLE"
        assert "mode='exact'" in result["message"]
        assert not (vault / "db.lance").exists()

    def test_search_semantic_gated(self, vault):
        gate = IndexGate()
        mcp = build_server(_make_config(vault), MockProvider(), gate)
        result = _call_tool(mcp, "search", {"query": "test", "mode": "semantic"})
        assert result["code"] == "SEARCH_UNAVAILABLE"

    def test_search_exact_not_gated(self, vault):
        gate = IndexGate()
        mcp = build_server(_make_config(vault), MockProvider(), gate)
        result = _call_tool(mcp, "search", {"query": "simple", "mode": "exact"})
        assert "hits" in result

    def test_list_notes_with_tags_gated(self, vault):
        gate = IndexGate()
        mcp = build_server(_make_config(vault), MockProvider(), gate)
        result = _call_tool(mcp, "list_notes", {"tags": ["test"]})
        assert result["code"] == "INDEX_BUSY"

    def test_list_notes_with_folder_not_gated(self, vault):
        gate = IndexGate()
        mcp = build_server(_make_config(vault), MockProvider(), gate)
        result = _call_tool(mcp, "list_notes", {"folder": "projects"})
        assert "notes" in result

    def test_list_notes_no_filters_not_gated(self, vault):
        gate = IndexGate()
        mcp = build_server(_make_config(vault), MockProvider(), gate)
        result = _call_tool(mcp, "list_notes", {})
        assert "notes" in result

    def test_vault_reindex_gated(self, vault):
        gate = IndexGate()
        mcp = build_server(_make_config(vault), MockProvider(), gate)
        result = _call_tool(mcp, "vault_reindex", {})
        assert result["code"] == "INDEX_BUSY"

    def test_vault_index_status_shows_indexing(self, vault):
        gate = IndexGate()
        mcp = build_server(_make_config(vault), MockProvider(), gate)
        result = _call_tool(mcp, "vault_index_status", {})
        assert result["search"] == "indexing"

    def test_get_note_not_gated(self, vault):
        gate = IndexGate()
        mcp = build_server(_make_config(vault), MockProvider(), gate)
        result = _call_tool(mcp, "get_note", {"path": "simple.md"})
        assert "content" in result


class TestToolsAfterGateReady:
    """All tools work normally once gate is ready."""

    def test_search_exact_works_after_ready(self, vault):
        gate = IndexGate()
        gate.set_ready()
        mcp = build_server(_make_config(vault), MockProvider(), gate)
        result = _call_tool(mcp, "search", {"query": "test", "mode": "exact"})
        assert "hits" in result

    def test_list_notes_with_tags_requires_index_after_ready(self, vault):
        gate = IndexGate()
        gate.set_ready()
        mcp = build_server(_make_config(vault), MockProvider(), gate)
        result = _call_tool(mcp, "list_notes", {"tags": ["test"]})
        assert result["code"] == "INDEX_UNAVAILABLE"

    def test_ready_gate_without_index_is_unavailable(self, vault):
        gate = IndexGate()
        gate.set_ready()
        mcp = build_server(_make_config(vault), MockProvider(), gate)
        result = _call_tool(mcp, "vault_index_status", {})
        assert result["search"] == "unavailable"

    def test_missing_index_config_does_not_open_storage(self, vault, monkeypatch):
        monkeypatch.chdir(vault)
        mcp = build_server(VaultMcpConfig(vault_path=str(vault / "vault")), None)
        assert _call_tool(mcp, "vault_index_status")["search"] == "unavailable"
        assert not (vault / ".index-cutover.lock").exists()

    def test_no_gate_all_tools_work(self, vault):
        """Backward compat: gate=None means no gating."""
        mcp = build_server(_make_config(vault), MockProvider())
        result = _call_tool(mcp, "search", {"query": "test", "mode": "exact"})
        assert "hits" in result


async def test_manual_reindex_leaves_reads_available_and_drains_on_close(vault, monkeypatch):
    import threading

    from some_vault_some_mcp.tools import index

    entered, resume = threading.Event(), threading.Event()

    def pause(*args, **kwargs):
        entered.set()
        assert resume.wait(10)

    monkeypatch.setattr(index, "vault_reindex", pause)
    server = build_server(_make_config(vault), MockProvider())

    async def call(name, **args):
        result = await server.call_tool(name, args)
        return json.loads(result.content[0].text)

    rebuild = asyncio.create_task(call("vault_reindex"))
    close = None
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        async with asyncio.timeout(3):
            assert (await call("get_note", path="simple"))["resolved_path"] == "simple.md"
            assert (await call("search", query="simple", mode="exact"))["hits"]
            assert (await call("vault_reindex", path=None))["code"] == "INDEX_BUSY"
            rebuild.cancel()
            with pytest.raises(asyncio.CancelledError):
                await rebuild
            assert (await call("vault_reindex", path=None))["code"] == "INDEX_BUSY"
            close = asyncio.create_task(asyncio.to_thread(server._local_runtime.close))
            await asyncio.sleep(0.05)
            assert not close.done()
    finally:
        resume.set()
        await asyncio.gather(rebuild, return_exceptions=True)
        if close:
            await close
        else:
            server._local_runtime.close()
