"""Recover committed work after the caller discards the MCP reply."""

from copy import deepcopy

import pytest
from fastmcp import Client

from some_vault_some_mcp.core.split_storage import ROOT, Storage
from some_vault_some_mcp.mcp.server import build_shared_server
from tests.integration.test_paged_reads import call
from tests.integration.test_shared_server import setup


async def test_lost_split_reply(setup):
    work, _, data, start = setup
    identities = data["identities"]
    identities["bot"]["access"] = deepcopy(identities["user"]["access"])
    source = work / "Project.md"
    source.write_bytes(b"# Heading\n\nBody.\n\n# Section\n\nNext.\n")
    args = dict(path=source.name, max_bytes=19)
    with start() as service:
        async with Client(build_shared_server(service, "user")) as client:
            plan = await call(client, "plan_note_split", **args)
            assert plan["applicable"] and plan["child_count"] == 2
            await client.call_tool_mcp("apply_note_split", {
                **args, "plan_id": plan["plan_id"], "expected_revision": plan["revision"],
            })

    with start(budget=512) as service:
        async with Client(build_shared_server(service, "user")) as client:
            listing = await call(client, "get_note_split_status", 512)
            item, = listing["splits"]
            assert listing["vault"] == "work" and item["state"] == "HUB_COMMITTED"
            sid = item["split_id"]
            detail = await call(client, "get_note_split_status", 512, split_id=sid)
            assert detail["vault"] == "work" and detail["state"] == "HUB_COMMITTED"
            assert detail["source_path"] == source.name and detail["child_count"] == 2
            assert all((work / child["filename"]).is_file() for child in plan["children"])
        async with Client(build_shared_server(service, "bot")) as client:
            assert (await call(client, "get_note_split_status", 512))["splits"] == []
            await call(client, "get_note_split_status", 512, split_id=sid, error="NOT_FOUND")


@pytest.mark.parametrize("interrupt", [False, True])
async def test_lost_move_reply(setup, monkeypatch, interrupt):
    work, _, data, start = setup
    data["identities"]["user"]["access"]["work"][0]["allow"].append("move")
    old, new, ref = work / "Project.md", work / "Renamed.md", work / "Ref.md"
    old.write_text("body [[Project|self]]")
    ref.write_text("[[Project#anchor]]")
    journal = work / ROOT / ".move"
    move = Storage.move

    def interrupt_after_rename(store, src, dst, **options):
        move(store, src, dst, **options)
        if (src, dst) == (old.name, new.name):
            raise OSError("interrupted before link repairs")

    with start() as service, monkeypatch.context() as patch:
        if interrupt:
            patch.setattr(Storage, "move", interrupt_after_rename)
        async with Client(build_shared_server(service, "user")) as client:
            await client.call_tool_mcp("move_note", {"old_path": old.name, "new_path": new.name})
        if interrupt:
            assert (journal / "journal").is_file() and ref.read_text() == "[[Project#anchor]]"
        else:
            assert not journal.exists()

    with start() as service:
        async with Client(build_shared_server(service, "user")) as client:
            await call(client, "get_note", path=old.name, error="NOT_FOUND")
            assert (await call(client, "get_note", path=new.name))["content"] == "body [[Renamed|self]]"
            assert (await call(client, "get_note", path=ref.name))["content"] == "[[Renamed#anchor]]"
        assert not old.exists() and new.read_text() == "body [[Renamed|self]]"
        assert ref.read_text() == "[[Renamed#anchor]]"
        assert not journal.exists() and not (work / ROOT / ".done-move").exists()
