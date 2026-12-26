"""Acceptance checks CR-01 through CR-07 for compact search results and note reads."""

from __future__ import annotations

import json
import pytest
from fastmcp import Client

from some_vault_some_mcp.config import ToolOverride, VaultMcpConfig
from some_vault_some_mcp.core import indexer
from some_vault_some_mcp.core.embeddings import MockProvider
from some_vault_some_mcp.core.note_pages import page
from some_vault_some_mcp.core.note_source import FORMAT, NoteLimits, fits, json_text, read_snapshot, wire_size
from some_vault_some_mcp.server import build_server
from some_vault_some_mcp.shared_search import _bounded
from some_vault_some_mcp.shared_server import build_shared_server
from tests.integration.test_shared_search import Provider
from tests.integration.test_shared_server import call, setup


async def _call(client, name, **kwargs):
    result = await client.call_tool_mcp(name, kwargs)
    assert not result.is_error, result
    assert result.structured_content is None and len(result.content) == 1
    return json.loads(result.content[0].text)


@pytest.mark.asyncio
async def test_cr01_cr02_compact_shapes_and_ordering(tmp_path, setup):
    work, _, data, start = setup
    data["features"]["semantic_search"] = True
    (work / "Demo").mkdir()
    trip = work / "Demo" / "Trip.md"
    trip.write_bytes(b"# Travel\nThe train leaves at noon.\n")
    (work / "Long").mkdir()
    long_note = work / "Long" / "Trip.md"
    long_note.write_bytes(b"pad line\n" * 6003 + b"The train leaves at noon.\n\n# Other\nBring a book.\n")
    data["identities"]["viewer"]["access"]["work"] = [{"folder": "/", "allow": ["read"]}]

    with start(provider=Provider()) as service:
        for runtime in service.runtimes.values():
            runtime.worker.join(30)
            assert runtime.gate.is_ready
        async with (
            Client(build_shared_server(service, "user")) as editor,
            Client(build_shared_server(service, "viewer")) as viewer,
        ):
            # Complete read: editable includes revision; read-only omits revision.
            ed_read = await _call(editor, "get_note", vault="work", path="Demo/Trip.md")
            assert set(ed_read) == {"vault", "resolved_path", "revision", "content"}
            ro_read = await _call(viewer, "get_note", vault="work", path="Demo/Trip.md")
            assert set(ro_read) == {"vault", "resolved_path", "content"}
            assert ro_read["content"] == "# Travel\nThe train leaves at noon.\n"

            # Single-vault shared exact search: vault once at top level, flat named matches,
            # alphabetical path order, revision only on distant file.
            exact = await _call(editor, "search", vault="work", mode="exact", query="train")
            assert exact["vault"] == "work"
            assert "truncated" not in exact and "partial" not in exact and "unavailable" not in exact
            assert [h["path"] for h in exact["hits"]] == ["Demo/Trip.md", "Long/Trip.md"]
            short_hit, long_hit = exact["hits"]
            assert "vault" not in short_hit and "revision" not in short_hit
            assert short_hit["matches"] == [{"line": 2, "preview": "The train leaves at noon."}]
            assert "vault" not in long_hit and "revision" in long_hit
            long_match, = long_hit["matches"]
            assert long_match["line"] == 6004 and "start_byte" in long_match

            # Open distant jump and verify overlap + final seek shape.
            opened = await _call(
                editor, "get_note", vault="work", path="Long/Trip.md",
                start_byte=long_match["start_byte"], expected_revision=long_hit["revision"],
            )
            assert "The train leaves at noon." in opened["content"]
            assert "next_cursor" not in opened and "range" in opened and "source_bytes" in opened

            # Ranked search: integer 0-100 score, distinct title only, no tags/projects/area.
            ranked = await _call(editor, "search", vault="work", mode="hybrid", folder="Demo", query="train")
            assert ranked["vault"] == "work"
            hit = ranked["hits"][0]
            assert isinstance(hit["score"], int) and 0 <= hit["score"] <= 100
            assert "title" not in hit  # stem "Trip" matches filename stem
            assert all(k not in hit for k in ("tags", "projects", "area", "section_id", "source_revision"))


@pytest.mark.asyncio
async def test_cr03_can_edit_borderline_first_page_jump_parity(tmp_path):
    """A note that fits on page 1 when read-only but paginates when editable must agree in search & get_note."""
    vault = tmp_path / "vault"
    vault.mkdir()
    budget = 1024
    note = vault / "border.md"
    # Construct lines so under legacy MCP framing read-only fits 1024 bytes, editable paginates.
    line = "alpha beta gamma delta\n"
    suffix = "tailneedle\n"
    for count in range(25, 50):
        raw = (line * count + suffix).encode()
        note.write_bytes(raw)
        snap = read_snapshot(str(vault), "border.md", limits=NoteLimits(budget, 8 * 1024 * 1024))
        ro = page(snap, can_edit=False)
        ed = page(snap, can_edit=True)
        if "next_cursor" not in ro and "next_cursor" in ed and ed["range"]["end_byte"] <= raw.index(b"tailneedle"):
            break
    else:
        pytest.fail("Could not construct borderline note")

    provider = MockProvider()
    db = str(tmp_path / "db")
    indexer.full_index(str(vault), db, provider)

    for enable_edit in (False, True):
        cfg = VaultMcpConfig(
            vault_path=str(vault), db_path=db,
            max_read_response_bytes=budget, enable_note_editing=enable_edit,
        )
        async with Client(build_server(cfg, provider), mode="legacy") as client:
            read = await _call(client, "get_note", path="border.md")
            exact = await _call(client, "search", mode="exact", query="tailneedle")
            ranked = await _call(client, "search", mode="hybrid", query="tailneedle")
            match = exact["hits"][0]["matches"][0]
            if enable_edit:
                assert "next_cursor" in read and "tailneedle" not in read["content"]
                assert "start_byte" in match and "revision" in exact["hits"][0]
                jumped = await _call(
                    client, "get_note", path="border.md",
                    start_byte=match["start_byte"], expected_revision=exact["hits"][0]["revision"],
                )
                assert "tailneedle" in jumped["content"]
            else:
                assert "next_cursor" not in read and "revision" not in read and "tailneedle" in read["content"]
                assert "start_byte" not in match and "revision" not in exact["hits"][0]
                assert all("start_byte" not in h and "revision" not in h for h in ranked["hits"])


def test_cr06_bounded_packing_truncation_reserve_and_preview_refit():
    # Upfront + per-hit truncated:true reservation never overflows 512 bytes when dropping hit #2.
    budget = 512
    hits = [
        {"path": "a.md", "score": 90, "snippet": "a" * 380},
        {"path": "b.md", "score": 80, "snippet": "b" * 280},
    ]
    packed = _bounded(hits, {}, budget, False)
    assert "kind" not in packed and packed.get("truncated") is True
    assert fits(packed, budget) and len(packed["hits"]) == 1

    # 20-match exact hit trims trailing matches, emits matching_lines, and strips revision when jumped match dropped.
    matches = [{"line": i, "preview": f"hit line {i} " + "x" * 30, "_hit_offset": 0} for i in range(1, 20)]
    matches.append({
        "line": 6000, "preview": "distant hit line", "start_byte": 100000, "_hit_offset": 0,
    })
    exact_hit = {
        "path": "multi.md",
        "revision": "sha256:" + "a" * 64,
        "matches": matches,
        "_matching_lines": 25,
    }
    packed_exact = _bounded([exact_hit], {}, 512, False)
    assert fits(packed_exact, 512) and len(packed_exact["hits"]) == 1
    kept = packed_exact["hits"][0]
    assert kept["matching_lines"] == 25 and 1 <= len(kept["matches"]) < 20
    assert "revision" not in kept and "truncated" not in packed_exact

    # When a tight distant hit drops its jump, preview re-fits from original text (never "").
    tight_hit = {
        "path": "tight.md",
        "revision": "sha256:" + "b" * 64,
        "matches": [{"line": 6000, "preview": "😃" * 40, "start_byte": 99999, "_hit_offset": 0}],
        "_matching_lines": 1,
    }
    # Budget tight enough that jump + 1 emoji can't fit, but dropping jump leaves room for many emojis.
    base_with_jump = wire_size(json_text({"hits": [{
        "path": "tight.md", "revision": "sha256:" + "b" * 64,
        "matches": [{"line": 6000, "preview": "😃", "start_byte": 99999, "clipped": True}],
    }]}))
    tight_budget = base_with_jump - 10
    packed_tight = _bounded([tight_hit], {}, tight_budget, False)
    assert fits(packed_tight, tight_budget) and len(packed_tight["hits"]) == 1
    m0 = packed_tight["hits"][0]["matches"][0]
    assert "start_byte" not in m0 and "revision" not in packed_tight["hits"][0]
    assert len(m0["preview"]) >= 10


def test_cr06_long_line_continuation_progress_and_section_worst(tmp_path):
    from some_vault_some_mcp.core.note_pages import first_page_end, jump_for, parse_cursor

    vault = tmp_path / "v"
    vault.mkdir()
    # 1) Long path + 512-byte budget + page 1 ending on newline followed by long line.
    note = vault / ("p" * 40 + ".md")
    raw = (b"a" * 80 + b"\n" + b"b" * 2000)
    note.write_bytes(raw)
    snap = read_snapshot(str(vault), note.name, limits=NoteLimits(512, 8 * 1024 * 1024))
    p1 = page(snap, can_edit=True)
    assert "next_cursor" in p1 and "revision" in p1
    rebuilt = bytearray(p1["content"].encode())
    cur = p1["next_cursor"]
    while cur:
        nxt = page(snap, parsed=parse_cursor(cur), can_edit=True)
        assert "revision" not in nxt and "kind" not in nxt
        rebuilt.extend(nxt["content"].encode())
        cur = nxt.get("next_cursor")
    assert bytes(rebuilt) == raw

    # 2) Monotonic newline advancement: full line 1 fits without continued_line_end.
    mono = vault / "n.md"
    mono.write_bytes(b"a" * 130 + b"needle\n" + b"b" * 2000)
    msnap = read_snapshot(str(vault), "n.md", limits=NoteLimits(512, 8 * 1024 * 1024))
    mend = first_page_end(msnap, can_edit=True)
    assert mend == 137
    assert jump_for(msnap, "n.md", 130, 136, mend) is None
    assert jump_for(msnap, "n.md", 136, 137, mend) is None  # first_end - 1: still on page 1
    assert jump_for(msnap, "n.md", 137, 138, mend) is not None  # at first_end: missed by page 1

    # 3) INVALID_PAGE_BUDGET on page 1 treated as distant -> short final-page seek still fits.
    tiny = vault / ("x" * 160 + ".md")
    tiny.write_bytes(b"a" * 500 + b"\nend\n")
    tsnap = read_snapshot(str(vault), tiny.name, limits=NoteLimits(512, 8 * 1024 * 1024))
    assert first_page_end(tsnap, can_edit=True) is None
    final_jump = jump_for(tsnap, tiny.name, 501, 504, None)
    assert final_jump is not None and final_jump[0] == 501

    # 4) mode="section" preserves PR #55 schema (kind, revision, always-emitted booleans).
    sec = vault / "sec.md"
    sec.write_bytes(b"# Intro\n" + b"body\r\n" * 60)
    ssnap = read_snapshot(str(vault), "sec.md", limits=NoteLimits(512, 8 * 1024 * 1024))
    sp1 = page(ssnap, mode="section", section_id="s-0001", expected_revision=ssnap.revision)
    assert sp1["kind"] == "note_section" and sp1["revision"] == ssnap.revision
    assert sp1["continued_line_start"] is False and "continued_line_end" in sp1
    sp2 = page(ssnap, mode="section", section_id="s-0001", parsed=parse_cursor(sp1["next_cursor"]))
    assert sp2["kind"] == "note_section" and sp2["revision"] == ssnap.revision


@pytest.mark.asyncio
async def test_cr03_shared_mode_per_folder_can_edit_borderline_parity(setup):
    work, _, data, start = setup
    data["identities"]["user"]["access"]["work"] = [
        {"folder": "Writable/", "allow": ["read", "edit"]},
        {"folder": "ReadOnly/", "allow": ["read"]},
    ]
    budget = 1024
    (work / "Writable").mkdir()
    (work / "ReadOnly").mkdir()
    line = "alpha beta gamma delta\n"
    suffix = "tailneedle\n"
    with start() as service:
        service.config.max_read_response_bytes = budget
        for runtime in service.runtimes.values():
            runtime.config.max_read_response_bytes = budget
        async with Client(build_shared_server(service, "user")) as client:
            for count in range(20, 45):
                raw = (line * count + suffix).encode()
                (work / "Writable" / "b.md").write_bytes(raw)
                (work / "ReadOnly" / "b.md").write_bytes(raw)
                ro_read = await _call(client, "get_note", vault="work", path="ReadOnly/b.md")
                ed_read = await _call(client, "get_note", vault="work", path="Writable/b.md")
                if "next_cursor" not in ro_read and "next_cursor" in ed_read and "tailneedle" not in ed_read["content"]:
                    break
            else:
                pytest.fail("Could not construct shared borderline note")
            assert "revision" not in ro_read and "revision" in ed_read
            ro_search = await _call(client, "search", vault="work", mode="exact", folder="ReadOnly", query="tailneedle")
            ed_search = await _call(client, "search", vault="work", mode="exact", folder="Writable", query="tailneedle")
            assert "start_byte" not in ro_search["hits"][0]["matches"][0]
            assert "revision" not in ro_search["hits"][0]
            assert "start_byte" in ed_search["hits"][0]["matches"][0]
            assert "revision" in ed_search["hits"][0]


@pytest.mark.asyncio
async def test_cr07_tool_descriptions_respect_renames_and_disabled_get_note(tmp_path):
    (tmp_path / "a.md").write_text("hi")
    cfg_renamed = VaultMcpConfig(
        vault_path=str(tmp_path),
        tool_overrides={"get_note": ToolOverride(name="open_doc")},
    )
    async with Client(build_server(cfg_renamed, None)) as client:
        descs = {t.name: t.description for t in await client.list_tools()}
        assert "open_doc(path)" in descs["search"] and "get_note" not in descs["search"]
        assert "0–100" in descs["search"]
        assert "YYYY-MM-DD" in descs["get_daily_note"] and "open_doc" in descs["get_daily_note"]

    cfg_disabled = VaultMcpConfig(vault_path=str(tmp_path), disabled_tools={"get_note"})
    async with Client(build_server(cfg_disabled, None)) as client:
        descs = {t.name: t.description for t in await client.list_tools()}
        assert "get_note" not in descs["search"] and "start_byte" not in descs["search"]
        assert "YYYY-MM-DD" in descs["get_daily_note"] and "get_note" not in descs["get_daily_note"]


@pytest.mark.asyncio
async def test_cr02_unfiltered_single_vault_pre_v4_and_deterministic_ties(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "b.md").write_text("alpha needle")
    (vault / "a.md").write_text("alpha needle")
    provider = MockProvider()
    db = str(tmp_path / "db")
    indexer.full_index(str(vault), db, provider)
    # Drop v4 locator columns to simulate pre-v4 single-vault table.
    conn, active, name, _ = indexer.resolve_active_table(db)
    old = active.to_arrow().drop(["source_start_byte", "source_end_byte", "section_id"])
    conn.create_table(name, data=old, mode="overwrite")
    cfg = VaultMcpConfig(vault_path=str(vault), db_path=db)
    async with Client(build_server(cfg, provider)) as client:
        for mode in ("semantic", "hybrid"):
            res = await _call(client, "search", mode=mode, query="alpha needle")
            assert [h["path"] for h in res["hits"]] == ["a.md", "b.md"]
            assert all(isinstance(h["score"], int) and 0 <= h["score"] <= 100 for h in res["hits"])
