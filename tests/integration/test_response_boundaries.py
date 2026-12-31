"""Measure the SDK result before varying the server's byte budget."""

import json
from contextlib import nullcontext

import pytest
from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.core.embeddings import MockProvider
from some_vault_some_mcp.core.indexer import full_index
from some_vault_some_mcp.mcp.responses import FORMAT
from some_vault_some_mcp.server import build_server
from some_vault_some_mcp.mcp.server import build_shared_server
from tests.integration.test_image_tools import client as image_client, encoded, fixture_image
from tests.integration.test_paged_reads import call, result_size, server
from tests.integration.test_shared_server import setup


@pytest.mark.parametrize("source", ["local", "shared", "resource"])
async def test_note_response_boundary(setup, source):
    work, _, _, start = setup
    raw = ('"fox 🦊"\r\n' * 100).encode()
    (work / "Inbox.md").write_bytes(raw)
    shared = source == "shared"

    async def read(budget):
        with start(budget) if shared else nullcontext() as service:
            app = build_shared_server(service, "user") if shared else server(work, max_read_response_bytes=budget)
            async with Client(app) as client:
                if source == "resource":
                    uri = "obsidian://note/Inbox.md"
                    result = await client.read_resource_mcp(uri)
                    item, = result.contents
                    assert str(item.uri) == uri and result_size(result) <= budget
                    if not item.meta:
                        assert item.text == raw.decode().replace("\r\n", "\n")
                        return result_size(result), False
                    assert item.meta[FORMAT] == "note_page"
                    page = json.loads(item.text)
                else:
                    result = await client.call_tool_mcp("get_note", {"path": "Inbox.md"})
                    assert not result.is_error and result_size(result) <= budget
                    page = json.loads(result.content[0].text)

                paged = bool(page.get("next_cursor"))
                rebuilt = bytearray()
                while True:
                    if shared:
                        assert page["vault"] == "work"
                    else:
                        assert "vault" not in page
                    assert page["content"] and len(rebuilt) < len(raw)
                    start_byte = len(rebuilt)
                    rebuilt.extend(page["content"].encode())
                    if paged:
                        assert page["range"] == {"start_byte": start_byte, "end_byte": len(rebuilt)}
                    if not page.get("next_cursor"):
                        break
                    page = await call(client, "get_note", budget, path="Inbox.md", cursor=page["next_cursor"])
                assert rebuilt == raw
                return result_size(result), paged

    cutoff, paged = await read(12288)
    assert cutoff > 512 and not paged
    for delta in (-1, 0, 1):
        _, paged = await read(cutoff + delta)
        assert paged == (delta < 0)


async def test_listing_final_entry_boundary(tmp_path):
    for name in ("a.md", "b.md"):
        (tmp_path / name).write_text("---\ntitle: " + name * 60 + "\n---\nbody")
    async with Client(server(tmp_path)) as client:
        full = await client.call_tool_mcp("list_files", {})
        cutoff = result_size(full)
        expected = json.loads(full.content[0].text)["files"]
        assert [row["path"] for row in expected] == ["a.md", "b.md"]
    for delta in (-1, 0, 1):
        budget = cutoff + delta
        async with Client(server(tmp_path, max_read_response_bytes=budget)) as client:
            page = await call(client, "list_files", budget)
            if delta < 0:
                assert page["files"] == expected[:1] and page["next_cursor"]
                page = await call(client, "list_files", budget, cursor=page["next_cursor"])
            assert page == {"files": expected[1:] if delta < 0 else expected, "next_cursor": None}


async def test_ranked_snippet_boundary(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    for name in ("a.md", "b.md"):
        (vault / name).write_text(name + "🦊" * 250, encoding="utf-8")
    cfg = VaultMcpConfig(vault_path=str(vault), db_path=str(tmp_path / "db"))
    provider = MockProvider()
    full_index(str(vault), cfg.db_path, provider)
    query = {"query": "fox", "mode": "semantic", "top_k": 2}
    async with Client(build_server(cfg, provider)) as client:
        full = await client.call_tool_mcp("search", query)
        expected = json.loads(full.content[0].text)["hits"]
        assert {h["path"] for h in expected} == {"a.md", "b.md"}
    for delta in (-1, 0, 1):
        budget = result_size(full) + delta
        cfg.max_read_response_bytes = budget
        async with Client(build_server(cfg, provider)) as client:
            hits = (await call(client, "search", budget, **query))["hits"]
            assert [(h["path"], h["score"]) for h in hits] == [(h["path"], h["score"]) for h in expected]
            if delta < 0:
                assert hits[0] == expected[0] and hits[1]["clipped"]
                assert 0 < len(hits[1]["snippet"]) < len(expected[1]["snippet"])
                assert expected[1]["snippet"].startswith(hits[1]["snippet"])
            else:
                assert hits == expected


async def test_outlinks_boundary(tmp_path):
    (tmp_path / "a.md").write_text("[[absent]]\n" * 12)
    async with Client(server(tmp_path)) as client:
        full = await client.call_tool_mcp("get_outlinks", {"path": "a.md"})
        assert not full.is_error and result_size(full) > 512
    for delta in (-1, 0, 1):
        budget = result_size(full) + delta
        async with Client(server(tmp_path, max_read_response_bytes=budget)) as client:
            result = await call(client, "get_outlinks", budget, path="a.md",
                                error="LIMIT_EXCEEDED" if delta < 0 else None)
            if delta >= 0:
                assert result == json.loads(full.content[0].text)


async def test_broken_link_total_boundary(tmp_path):
    (tmp_path / "a.md").write_text("[[absent]]\n" * 12)
    async with Client(server(tmp_path)) as client:
        full = await client.call_tool_mcp("find_broken_links", {})
        report = json.loads(full.content[0].text)
        assert report["total"] == len(report["results"]) == 12 and not report["truncated"]
        limited = await call(client, "find_broken_links", max_results=11)
        assert limited == {"results": report["results"][:11], "truncated": True}
        assert await call(client, "find_broken_links", max_results=12) == report
        assert await call(client, "find_broken_links", max_results=13) == report
    rows_only = {"results": report["results"], "truncated": False}
    cutoff = result_size(full)
    async with Client(server(tmp_path, max_read_response_bytes=cutoff - 1)) as client:
        without_count = await client.call_tool_mcp("find_broken_links", {})
        assert not without_count.is_error and json.loads(without_count.content[0].text) == rows_only
        rows_size = result_size(without_count)
        assert 512 < rows_size < cutoff
    for budget, expected in ((cutoff, report), (cutoff + 1, report), (rows_size + 1, rows_only),
                             (rows_size, rows_only), (rows_size - 1, limited)):
        async with Client(server(tmp_path, max_read_response_bytes=budget)) as client:
            assert await call(client, "find_broken_links", budget) == expected


async def test_image_receipt_boundary(tmp_path):
    raw = fixture_image()
    # Multibyte components keep the receipt above 512 bytes even on short-path filesystems.
    folder = "界" * 40
    args = {"path": f"{folder}/{'木' * 40}.png", "data": encoded(raw)}
    async with image_client(tmp_path) as client:
        full = await client.call_tool_mcp("create_image", args)
        assert not full.is_error and result_size(full) > 512
    for delta in (-1, 0, 1):
        root = tmp_path / str(delta)
        root.mkdir()
        budget = result_size(full) + delta
        async with image_client(root, max_read_response_bytes=budget) as client:
            result = await client.call_tool_mcp("create_image", args)
            assert result_size(result) <= budget
            if delta < 0:
                assert result.is_error and json.loads(result.content[0].text)["code"] == "LIMIT_EXCEEDED"
                assert not list(root.iterdir())
            else:
                assert not result.is_error and result.content == full.content
                assert list(root.rglob("*.png")) == [root / args["path"]]
                assert (root / args["path"]).read_bytes() == raw


async def test_overhead_is_request_local_and_resets_on_failure(setup, monkeypatch):
    import asyncio

    from some_vault_some_mcp.mcp import server as gateway_module
    from some_vault_some_mcp.mcp.responses import response_overhead

    _, _, _, start = setup
    barrier = asyncio.Barrier(2)
    execute = gateway_module.execute

    async def overlap(ctx, *args):
        await asyncio.wait_for(barrier.wait(), timeout=5)
        assert response_overhead.get() == ctx.overhead
        if ctx.vault == "other":
            raise ValueError("NOT_FOUND")
        return await execute(ctx, *args)

    monkeypatch.setattr(gateway_module, "execute", overlap)
    with start(512) as service:
        gateway = gateway_module.Gateway(service, "user", {"get_note": "get_note"})

        async def request(vault):
            result = await gateway.result("get_note", {"vault": vault, "path": "Inbox.md"})
            assert response_overhead.get() == 0
            return result

        note, failure = await asyncio.gather(request("work"), request("other"))
        assert note["content"] == "prior" and note["vault"] == "work"
        assert failure["code"] == "NOT_FOUND"
