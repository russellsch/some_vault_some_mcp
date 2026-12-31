"""Acceptance checks CR-01 through CR-07 for compact search results and note reads."""

from __future__ import annotations

import json
import pytest
from fastmcp import Client

from some_vault_some_mcp.search import generations
from some_vault_some_mcp.config import ToolOverride, VaultMcpConfig
from some_vault_some_mcp.core import indexer
from some_vault_some_mcp.core.embeddings import MockProvider
from some_vault_some_mcp.notes.pages import page
from some_vault_some_mcp.core.note_source import NoteLimits, read_snapshot
from some_vault_some_mcp.mcp.responses import FORMAT, fits, json_text, wire_size
from some_vault_some_mcp.server import build_server
from some_vault_some_mcp.search.results import _bounded
from some_vault_some_mcp.mcp.server import build_shared_server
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
            runtime.index.worker.join(30)
            assert runtime.index.gate.is_ready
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
    from some_vault_some_mcp.notes.pages import first_page_end, jump_for, parse_cursor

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
    tiny = vault / ("x" * 210 + ".md")
    tiny.write_bytes(b"a" * 500 + b"\nend\n")
    tsnap = read_snapshot(str(vault), tiny.name, limits=NoteLimits(512, 8 * 1024 * 1024))
    assert first_page_end(tsnap, can_edit=True) is None
    final_jump = jump_for(tsnap, tiny.name, 501, 504, None)
    assert final_jump is not None and final_jump[0] == 501

    # 4) mode="section" preserves PR #55 schema (kind, revision, always-emitted booleans).
    from some_vault_some_mcp.core.note_source import wire_revision
    sec = vault / "sec.md"
    sec.write_bytes(b"# Intro\n" + b"body\r\n" * 60)
    ssnap = read_snapshot(str(vault), "sec.md", limits=NoteLimits(512, 8 * 1024 * 1024))
    sp1 = page(ssnap, mode="section", section_id="s-0001", expected_revision=wire_revision(ssnap.revision))
    assert sp1["kind"] == "note_section" and sp1["revision"] == wire_revision(ssnap.revision)
    assert sp1["continued_line_start"] is False and "continued_line_end" in sp1
    sp2 = page(ssnap, mode="section", section_id="s-0001", parsed=parse_cursor(sp1["next_cursor"]))
    assert sp2["kind"] == "note_section" and sp2["revision"] == wire_revision(ssnap.revision)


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
    conn, active, name, _ = generations.resolve_active_table(db)
    old = active.to_arrow().drop(["source_start_byte", "source_end_byte", "section_id"])
    conn.create_table(name, data=old, mode="overwrite")
    cfg = VaultMcpConfig(vault_path=str(vault), db_path=db)
    async with Client(build_server(cfg, provider)) as client:
        for mode in ("semantic", "hybrid"):
            res = await _call(client, "search", mode=mode, query="alpha needle")
            assert [h["path"] for h in res["hits"]] == ["a.md", "b.md"]
            assert all(isinstance(h["score"], int) and 0 <= h["score"] <= 100 for h in res["hits"])


@pytest.mark.asyncio
async def test_cr05_r1_wire_revisions_validation_legacy_compat_and_journals(tmp_path):
    """PR 2: canonical r1.<22 b64url>, [AQgw] + newline rejection, legacy sha256: across all 6 gates, journals."""
    import re
    from some_vault_some_mcp.core import split_transaction
    from some_vault_some_mcp.core.note_navigation import find_in_note, section_range
    from some_vault_some_mcp.notes.pages import parse_cursor
    from some_vault_some_mcp.core.note_source import (
        EditError, revision, verify_revision, wire_revision,
    )
    from some_vault_some_mcp.notes import edit
    from some_vault_some_mcp.tools import split as split_tool

    raw = b"# Travel\nThe train leaves at noon.\n"
    full_rev = revision(raw)
    r1_rev = wire_revision(raw)
    assert r1_rev == "r1.5smu3b458bbBTd6wcG0gpQ"
    assert re.fullmatch(r"r1\.[A-Za-z0-9_-]{21}[AQgw]", r1_rev, re.ASCII)

    # 1) Canonical r1. and legacy sha256: pass; non-canonical pad bit (...R) and trailing newline fail INVALID_ARGUMENT.
    verify_revision(r1_rev, full_rev)
    verify_revision(full_rev, full_rev)
    bad_pad = r1_rev[:-1] + "R"
    for malformed in (bad_pad, r1_rev + "\n", full_rev + "\n", "r1.short", "sha256:deadbeef", ""):
        with pytest.raises(EditError) as exc:
            verify_revision(malformed, full_rev)
        assert exc.value.code == "INVALID_ARGUMENT"

    # Legacy 256-bit mismatch on trailing 128 bits must fail STALE_REVISION (never weaken legacy checks).
    fake_legacy = full_rev[:-1] + ("0" if full_rev[-1] != "0" else "1")
    with pytest.raises(EditError) as exc:
        verify_revision(fake_legacy, full_rev)
    assert exc.value.code == "STALE_REVISION" and exc.value.extras["current_revision"] == r1_rev

    # 2) Exercise all 6 expected_revision gates + AMBIGUOUS_MATCH + stale p1/v1 cursor errors.
    vault = tmp_path / "v"
    vault.mkdir()
    note = vault / "Doc.md"
    doc_raw = b"# Dup\nalpha\n# Dup\nbeta\n" + b"pad\n" * 200
    note.write_bytes(doc_raw)
    doc_full = revision(doc_raw)
    doc_r1 = wire_revision(doc_raw)

    # Gate 1 & 2: edit_note + section_range (accepts both r1. and legacy sha256:, rejects bad_pad).
    for token in (doc_r1, doc_full):
        prev = await edit.edit_note(str(vault), "Doc.md", "alpha", "ALPHA",
                                    section_id="s-0001", expected_revision=token, dry_run=True)
        assert prev["source_revision"] == doc_r1 and prev["result_revision"].startswith("r1.")
    with pytest.raises(EditError) as exc:
        await edit.edit_note(str(vault), "Doc.md", "alpha", "ALPHA", expected_revision=bad_pad)
    assert exc.value.code == "INVALID_ARGUMENT"

    # AMBIGUOUS_MATCH emits r1. current_revision.
    snap = read_snapshot(str(vault), "Doc.md")
    with pytest.raises(EditError) as exc:
        section_range(snap, "Dup", None, None)
    assert exc.value.code == "AMBIGUOUS_MATCH" and exc.value.extras["current_revision"] == doc_r1

    # Gate 3: note_pages seek + get_note_section accept both r1. and legacy sha256:; stale p1 cursor emits r1.
    for token in (doc_r1, doc_full):
        p = page(snap, start_byte=0, expected_revision=token)
        assert p["revision"] == doc_r1
        s = page(snap, mode="section", section_id="s-0001", expected_revision=token)
        assert s["revision"] == doc_r1
    with pytest.raises(EditError) as exc:
        page(snap, start_byte=0, expected_revision=bad_pad)
    assert exc.value.code == "INVALID_ARGUMENT"
    cur_p1 = page(snap, max_bytes=512)["next_cursor"]
    cur_v1 = find_in_note(str(vault), "Doc.md", "pad", max_bytes=600)["next_cursor"]
    changed_raw = doc_raw + b"extra\n"
    note.write_bytes(changed_raw)
    changed_snap = read_snapshot(str(vault), "Doc.md")
    with pytest.raises(EditError) as exc:
        page(changed_snap, parsed=parse_cursor(cur_p1))
    assert exc.value.code == "STALE_REVISION" and exc.value.extras["current_revision"] == wire_revision(changed_raw)
    with pytest.raises(EditError) as exc:
        find_in_note(str(vault), "Doc.md", "pad", max_bytes=600, cursor=cur_v1)
    assert exc.value.code == "STALE_REVISION" and exc.value.extras["current_revision"] == wire_revision(changed_raw)

    # Gate 4: tag-filtered edit_note preserves r1. current_revision on STALE_REVISION (both r1. & legacy sha256:),
    # accepts matching legacy sha256:, and raises INVALID_ARGUMENT on bad_pad.
    tf_cfg = VaultMcpConfig(vault_path=str(vault), db_path=str(tmp_path / "idx"),
                            excluded_tags=frozenset({"private"}), enable_note_editing=True)
    async with Client(build_server(tf_cfg, None)) as client:
        for stale_tok in (doc_r1, doc_full):
            stale_res = await client.call_tool_mcp("edit_note", dict(
                path="Doc.md", old_string="alpha", new_string="ALPHA", expected_revision=stale_tok,
            ))
            assert stale_res.is_error
            stale_data = json.loads(stale_res.content[0].text)
            assert stale_data["code"] == "STALE_REVISION" and stale_data["current_revision"] == wire_revision(changed_raw)
        ok_legacy = await client.call_tool_mcp("edit_note", dict(
            path="Doc.md", old_string="alpha", new_string="ALPHA",
            expected_revision=revision(changed_raw), dry_run=True,
        ))
        assert not ok_legacy.is_error and json.loads(ok_legacy.content[0].text)["source_revision"] == wire_revision(changed_raw)
        bad_res = await client.call_tool_mcp("edit_note", dict(
            path="Doc.md", old_string="alpha", new_string="ALPHA", expected_revision=bad_pad,
        ))
        assert bad_res.is_error and json.loads(bad_res.content[0].text)["code"] == "INVALID_ARGUMENT"

    # Non-canonical [AQgw] pad-bit mutation in p1 / v1 cursors raises INVALID_CURSOR (not STALE_REVISION).
    p1_parts = cur_p1.split(".")
    p1_parts[2] = p1_parts[2][:-1] + "R"
    with pytest.raises(EditError) as exc:
        parse_cursor(".".join(p1_parts))
    assert exc.value.code == "INVALID_CURSOR"
    v1_prefix, v1_tail = cur_v1.rsplit(".", 1)
    v1_head, v1_dig = v1_prefix.rsplit(".", 1)
    bad_v1 = f"{v1_head}.{v1_dig[:-1]}R.{v1_tail}"
    with pytest.raises(EditError) as exc:
        find_in_note(str(vault), "Doc.md", "pad", max_bytes=600, cursor=bad_v1)
    assert exc.value.code == "INVALID_CURSOR"

    # Gate 5 & 6 (via MCP transactions.handlers._split AND direct split_tool):
    # plan_page emits r1. without mutating 256-bit manifest; MCP apply rejects bad_pad even with stale plan_id,
    # accepts legacy sha256:, preserves 256-bit child frontmatter source_revision and journal, and recovers cleanly.
    from some_vault_some_mcp.core import note_split

    split_vault = tmp_path / "sv"
    split_vault.mkdir()
    big_raw = b"# One\n\nBody one.\n\n# Two\n\nBody two.\n"
    (split_vault / "Big.md").write_bytes(big_raw)
    scfg = VaultMcpConfig(vault_path=str(split_vault), enable_note_editing=True,
                          enable_note_split_apply=True, note_split_grammar="basic-v1")
    built = note_split.build_plan(scfg, "Big.md", max_bytes=20)
    paged = note_split.plan_page(built, None, scfg.max_read_response_bytes, shared=False)
    assert paged["revision"].startswith("r1.") and paged["hub_revision"].startswith("r1.")
    assert all(child["revision"].startswith("r1.") for child in paged["children"])
    assert built.manifest["revision"].startswith("sha256:")
    assert all(child["revision"].startswith("sha256:") for child in built.manifest["children"])
    assert all("source_revision: sha256:" in raw_child.decode() for raw_child in built.children.values())

    async with Client(build_server(scfg, None)) as client:
        plan_mcp = await _call(client, "plan_note_split", path="Big.md", max_bytes=20)
        assert plan_mcp["revision"] == wire_revision(big_raw)
        bad_apply = await client.call_tool_mcp("apply_note_split", dict(
            path="Big.md", plan_id="stale-plan-id", expected_revision=bad_pad, max_bytes=20,
        ))
        assert bad_apply.is_error and json.loads(bad_apply.content[0].text)["code"] == "INVALID_ARGUMENT"
        # Apply via MCP using legacy 256-bit sha256: succeeds through transactions.handlers.
        applied = await _call(client, "apply_note_split", path="Big.md",
                              plan_id=plan_mcp["plan_id"], expected_revision=revision(big_raw), max_bytes=20)
        assert applied["state"] == "HUB_COMMITTED"

    journal_path = split_vault / split_transaction.ROOT / applied["split_id"] / "journal.json"
    journal_text = journal_path.read_text()
    assert "sha256:" in journal_text and "r1." not in journal_text
    assert split_transaction.recover_note_splits(scfg) is None
    entries, warning = split_transaction.inspect_journals(scfg)
    assert not warning and entries[applied["split_id"]][0] == "HUB_COMMITTED"

