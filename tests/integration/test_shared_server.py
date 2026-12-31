"""Exercise shared dispatch through MCP, including the low-level SDK path."""

import json
import os
from pathlib import Path
import sys

import pytest
import yaml
from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.server import build_server
from some_vault_some_mcp.permissions.config import load_shared
from some_vault_some_mcp.vault.ownership import RootLock
from some_vault_some_mcp.vault.runtime import Service
from some_vault_some_mcp.mcp.server import build_shared_server


@pytest.fixture
def setup(tmp_path, monkeypatch):
    for key in ("VAULT_PATH", "LANCE_DB_PATH", "VAULT_API_KEY", "VAULT_ALLOW_UNAUTH_SSE",
                "VAULT_ENABLE_NOTE_EDITING", "VAULT_ENABLE_NOTE_SPLIT_APPLY", "VAULT_NOTE_SPLIT_GRAMMAR",
                "VAULT_MCP_OVERRIDES", "some_vault_some_mcp_OVERRIDES", "VAULT_EXCLUDED_DIRS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("VAULT_LOCK_DIR", str(tmp_path / "locks"))
    work = tmp_path / "work"
    other = tmp_path / "other"
    work.mkdir()
    other.mkdir()
    (work / "Folder").mkdir()
    (work / "Folder" / "A.md").write_text("hello work [[Hidden]] [[Name]] #allowed")
    (work / "Hidden.md").write_text("hello classified [[Folder/A]] #secret")
    (work / "Name.md").write_text("name only #confidential")
    (work / "Inbox.md").write_text("prior")
    (other / "A.md").write_text("hello other")
    data = dict(
        default_vault="work", index_root=str(tmp_path / "state"), features={"semantic_search": False},
        vaults={"work": {"path": str(work)}, "other": {"path": str(other), "features": {"canvas": False}}},
        identities={
            "user": dict(token_env="USER_TOKEN", access={
                "work": [{"folder": "/", "allow": ["read", "edit", "create", "append", "delete_soft"]},
                         {"note": "Name.md", "deny": ["read"], "allow": ["discover"]},
                         {"note": "Hidden.md", "deny": ["*"]}],
                "other": [{"folder": "/", "allow": ["read"]}],
            }),
            "bot": dict(token_env="BOT_TOKEN", access={"work": [{"note": "Inbox.md", "allow": ["append"]}]}),
            "viewer": dict(token_env="VIEW_TOKEN", default_vault="other",
                           access={"other": [{"folder": "/", "allow": ["read"]}]}),
        },
    )
    config = tmp_path / "config.yml"

    def start(budget=12000, provider=None, **options):
        config.write_text(yaml.safe_dump(data, sort_keys=False))
        policy = load_shared(str(config))
        return Service(policy, VaultMcpConfig(max_read_response_bytes=budget, **options), provider)

    return work, other, data, start


async def call(client, name, **args):
    result = await client.call_tool_mcp(name, args)
    assert not result.is_error, result.content
    return json.loads(result.content[0].text)


@pytest.mark.parametrize("invalid", [None, True, "65536", 65536.0, 12287, 1048577])
def test_invalid_identity_note_page_limit(setup, invalid):
    _, _, data, start = setup
    data["identities"]["user"]["max_note_page_bytes"] = invalid
    with pytest.raises(ValueError, match="max_note_page_bytes"):
        start()


@pytest.mark.asyncio
async def test_identity_note_page_limit(setup):
    work, other, data, start = setup
    data["identities"]["user"].update(max_note_page_bytes=1048576, privacy={"excluded_tags": ["private"]})
    note = work / "Inbox.md"
    text = 'café "quote"\n' * 15000
    raw = text.encode("utf-8")
    note.write_bytes(raw)
    (other / "A.md").write_bytes(raw)
    with start(budget=12288, max_source_bytes=250000) as service:
        async with (Client(build_shared_server(service, "user")) as user,
                    Client(build_shared_server(service, "viewer")) as viewer):
            large = await user.call_tool_mcp("get_note", {"path": "Inbox.md", "max_bytes": 65536})
            assert not large.is_error
            assert 12288 < len(large.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 65536
            first = json.loads(large.content[0].text)
            cursor = first["next_cursor"]
            second = await call(user, "get_note", path="Inbox.md", cursor=cursor)
            assert len(second["content"]) > 12288
            assert text.startswith(first["content"] + second["content"])
            assert (await call(user, "get_note", path="Inbox.md", max_bytes=1048576))["content"] == text
            default = await call(user, "get_note", path="Inbox.md")
            assert len(default["content"].encode()) < 12288
            resource, = await user.read_resource("obsidian://note/Inbox.md")
            assert len(resource.text.encode()) < 12288
            assert (await viewer.call_tool_mcp("get_note", {"path": "A.md", "max_bytes": 12289})).is_error
            assert (await viewer.call_tool_mcp("get_note", {"path": "A.md", "cursor": cursor})).is_error
            assert (await user.call_tool_mcp("find_in_note", {
                "path": "Inbox.md", "query": "café", "max_bytes": 65536,
            })).is_error
            for args in [{"max_bytes": v} for v in (True, "65536", None, 511, 1048577)] + [
                {"cursor": cursor, "max_bytes": 16384}, {"cursor": "invalid"},
            ]:
                assert (await user.call_tool_mcp("get_note", {"path": "Inbox.md", **args})).is_error
            assert (await user.call_tool_mcp("get_note", {"path": "Hidden.md", "max_bytes": 65536})).is_error
            note.write_bytes(b"#private\n" + raw)
            for args in [{"cursor": cursor}, {"max_bytes": 65536}]:
                result = await user.call_tool_mcp("get_note", {"path": "Inbox.md", **args})
                assert result.is_error and json.loads(result.content[0].text)["code"] == "NOT_FOUND"
            note.write_bytes(b"x" * 250001)
            assert (await user.call_tool_mcp("get_note", {"path": "Inbox.md", "max_bytes": 1048576})).is_error


@pytest.mark.asyncio
async def test_same_tool_payloads_for_single_filtered_and_shared_vaults(setup):
    work, _, data, start = setup
    data["identities"]["user"]["access"]["work"][0]["allow"].append("move")
    local, filtered = work.parent / "local", work.parent / "filtered"
    local.mkdir()
    filtered.mkdir()
    path = "Parity/Example.md"
    with start() as service:
        async with (
            Client(build_server(VaultMcpConfig(vault_path=str(local), enable_note_editing=True), None)) as single,
            Client(build_server(VaultMcpConfig(vault_path=str(filtered), db_path=str(work.parent / "index"),
                                                excluded_tags=frozenset({"private"}), enable_note_editing=True),
                                None)) as private,
            Client(build_shared_server(service, "user")) as shared,
        ):
            for client in (single, private):
                tools = await client.list_tools()
                assert "list_vaults" not in {tool.name for tool in tools}
                assert all("vault" not in tool.input_schema["properties"] for tool in tools)
            for name, args in [
                ("create_note", dict(path=path, content='{"kind":"error","text":"parityneedle"}')),
                ("get_note", dict(path=path)),
                ("find_in_note", dict(path=path, query="parityneedle")),
                ("list_files", dict(folder="Parity")),
                ("search", dict(query="parityneedle", mode="exact")),
                ("append_to_note", dict(path=path, content="more")),
                ("move_note", dict(old_path=path, new_path="Parity/Renamed.md")),
                ("delete_note", dict(path="Parity/Renamed.md")),
                ("create_canvas", dict(path="Parity/Board.canvas")),
                ("read_canvas", dict(path="Parity/Board.canvas")),
            ]:
                expected = await call(shared, name, vault="work", **args)
                assert expected.pop("vault") == "work"
                if name == "search":
                    hit, = expected["hits"]
                    assert "vault" not in hit
                for client in (single, private):
                    assert await call(client, name, vault="*", **args) == expected, name


@pytest.mark.asyncio
async def test_single_vault_checks_blocked_suffix_before_adding_extension(tmp_path):
    config = VaultMcpConfig(vault_path=str(tmp_path), blocked_path_suffixes=[".bak"],
                            blocked_suffix_message="Choose another name.")
    async with Client(build_server(config, None)) as client:
        for name, args in [("create_note", {"content": "note"}), ("create_canvas", {})]:
            result = await client.call_tool_mcp(name, dict(path="hidden.bak", **args))
            assert result.is_error and json.loads(result.content[0].text)["message"] == "Choose another name."
    assert not list(tmp_path.glob("hidden*"))


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [b"invalid UTF-8 \xff", b"long" * 50])
async def test_unfiltered_trash_does_not_require_a_readable_note(tmp_path, raw):
    note = tmp_path / "broken.md"
    note.write_bytes(raw)
    config = VaultMcpConfig(vault_path=str(tmp_path), max_source_bytes=32)
    async with Client(build_server(config, None)) as client:
        assert (await call(client, "delete_note", path=note.name))["kind"] == "deleted"
    assert not note.exists() and (tmp_path / ".trash" / note.name).read_bytes() == raw


@pytest.mark.asyncio
async def test_shared_delete_requires_path_scoped_permanent_permission(setup):
    work, _, data, start = setup
    rules = data["identities"]["user"]["access"]["work"]
    rules.extend([
        {"folder": "Folder/", "allow": ["delete_hard"]},
        {"note": "Folder/Soft.md", "deny": ["delete_hard"]},
        {"note": "Folder/Keep.md", "deny": ["delete_soft"]},
        {"note": "Name.md", "allow": ["delete_hard"]},
    ])
    for note in ("Hard", "Soft", "Keep"):
        (work / "Folder" / f"{note}.md").write_text(note)
    trash = work / ".trash"
    with start() as service:
        async with (Client(build_shared_server(service, "user")) as user,
                    Client(build_shared_server(service, "viewer")) as viewer):
            tools = {tool.name: tool for tool in await user.list_tools()}
            assert "delete_soft" in tools["delete_note"].description
            assert "delete_hard" in tools["delete_note"].description
            assert "delete_note" not in {tool.name for tool in await viewer.list_tools()}
            for path in ("Inbox", "Folder/Soft", "Folder/Keep", "Name", "Hidden"):
                note = work / f"{path}.md"
                original = note.read_bytes()
                result = await user.call_tool_mcp("delete_note", {"path": path, "permanent": True})
                assert result.is_error and json.loads(result.content[0].text)["code"] == "NOT_FOUND"
                assert note.read_bytes() == original
                assert not trash.exists()
            await call(user, "delete_note", path="Folder/Hard", permanent=True)
            assert not (work / "Folder/Hard.md").exists()
            assert not trash.exists()
            await call(user, "delete_note", path="Folder/Soft", permanent=False)
            await call(user, "delete_note", path="Inbox")
            assert not (work / "Folder/Soft.md").exists()
            assert not (work / "Inbox.md").exists()
            assert (trash / "Folder/Soft.md").read_text() == "Soft"
            assert (trash / "Inbox.md").read_text() == "prior"


@pytest.mark.asyncio
@pytest.mark.parametrize("grant", [False, True])
async def test_shared_delete_with_trash_disabled(setup, grant):
    work, _, data, start = setup
    if grant:
        data["identities"]["user"]["access"]["work"].append({"note": "Inbox.md", "allow": ["delete_hard"]})
    note = work / "Inbox.md"
    with start(soft_delete_is_permanent=True) as service:
        async with Client(build_shared_server(service, "user")) as user:
            assert ("delete_note" in {tool.name for tool in await user.list_tools()}) == grant
            for mode in ({}, {"permanent": False}):
                result = await user.call_tool_mcp("delete_note", {"path": "Inbox", **mode})
                assert result.is_error and note.read_text() == "prior"
                if grant:
                    assert json.loads(result.content[0].text)["code"] == "PERMANENT_REQUIRED"
            result = await user.call_tool_mcp("delete_note", {"path": "Inbox", "permanent": True})
            assert bool(result.is_error) != grant
            assert note.exists() != grant
            assert not (work / ".trash").exists()


@pytest.mark.asyncio
async def test_clients_have_independent_access(setup):
    work, _, _, start = setup
    with start() as service:
        async with (Client(build_shared_server(service, "user")) as user,
                    Client(build_shared_server(service, "bot")) as bot,
                    Client(build_shared_server(service, "viewer")) as viewer):
            assert {t.name for t in await bot.list_tools()} == {"list_vaults", "append_to_note"}
            assert not await bot.list_resource_templates()
            assert (await call(bot, "list_vaults"))["vaults"][0]["features"] == []
            assert await call(bot, "append_to_note", path="Inbox", content="new") == {
                "vault": "work", "appended": True}
            assert (work / "Inbox.md").read_text().endswith("new")
            assert (await bot.call_tool_mcp("get_note", {"path": "Inbox"})).is_error
            names = {t.name for t in await viewer.list_tools()}
            assert "get_note" in names and not names.intersection({"read_canvas", "edit_note", "move_note"})
            assert (await call(viewer, "get_note", path="A"))["vault"] == "other"
            assert (await call(user, "get_note", path="A"))["vault"] == "work"
            for vault in ("work", "missing", "*"):
                assert (await viewer.call_tool_mcp("get_note", {"path": "A", "vault": vault})).is_error
            assert (await user.call_tool_mcp("get_note", {"path": "A", "vault": None})).is_error
            assert (await user.call_tool_mcp("edit_note", {"vault": "other", "path": "A",
                                                            "old_string": "hello", "new_string": "x"})).is_error
            hits = await call(user, "search", query="hello", mode="exact", vault="*")
            assert {hit["vault"] for hit in hits["hits"]} == {"work", "other"}
            assert "classified" not in str(hits)


@pytest.mark.asyncio
async def test_discover_and_resources(setup):
    work, _, _, start = setup
    (work / "symlink.md").symlink_to(work / "Hidden.md")
    (work / "linked.md").hardlink_to(work / "Hidden.md")
    with start() as service:
        async with Client(build_shared_server(service, "user")) as user:
            paths = {item["path"]: item for item in (await call(user, "list_files"))["files"]}
            assert set(paths) == {"Folder/A.md", "Name.md", "Inbox.md"}
            assert paths["Name.md"] == {"path": "Name.md", "type": "markdown"}
            for name in ("Name", "Hidden", "symlink", "linked", "../other/A"):
                assert (await user.call_tool_mcp("get_note", {"path": name})).is_error
            assert (await call(user, "list_files", tags=["confidential"]))["files"] == []
            tags = str(await call(user, "get_tags"))
            assert "allowed" in tags and "secret" not in tags and "confidential" not in tags
            for prefix in ("obsidian://note/", "obsidian://vault/work/note/"):
                assert "[[Hidden]]" in (await user.read_resource(prefix + "Folder%2FA.md"))[0].text
                with pytest.raises(Exception, match="resource|Resource"):
                    await user.read_resource(prefix + "Hidden.md")
            await call(user, "create_canvas", path="C")
            await call(user, "add_canvas_node", canvas_path="C", node_type="file", file="Name")
            assert (await user.call_tool_mcp("add_canvas_node", {
                "canvas_path": "C", "node_type": "file", "file": "Hidden"})).is_error
            assert "Name.md" in str(await call(user, "read_canvas", path="C"))


@pytest.mark.asyncio
async def test_list_vaults_takes_no_arguments_and_returns_all_visible_vaults(setup):
    _, _, data, start = setup
    with start() as service:
        async with Client(build_shared_server(service, "user")) as user:
            tool = next(t for t in await user.list_tools() if t.name == "list_vaults")
            assert tool.input_schema["properties"] == {}
            assert (await user.call_tool_mcp("list_vaults", {"cursor": "*"})).is_error
            result = await call(user, "list_vaults")
            assert "next_cursor" not in result
            assert [v["vault"] for v in result["vaults"]] == sorted(data["vaults"])
        async with Client(build_shared_server(service, "viewer")) as viewer:
            result = await call(viewer, "list_vaults")
            assert [v["vault"] for v in result["vaults"]] == ["other"]


@pytest.mark.asyncio
async def test_list_vaults_rejects_oversized_inventory(setup):
    work, _, data, start = setup
    path = work.parent / "third"
    path.mkdir()
    data["vaults"]["third"] = {"path": str(path)}
    data["identities"]["user"]["access"]["third"] = [{"folder": "/", "allow": ["read"]}]
    with start(512) as service:
        async with Client(build_shared_server(service, "user")) as user:
            result = await user.call_tool_mcp("list_vaults", {})
            assert result.is_error
            assert json.loads(result.content[0].text)["code"] == "LIMIT_EXCEEDED"


@pytest.mark.asyncio
async def test_paging_and_vault_identity(setup):
    work, other, _, start = setup
    (work / "Folder" / "A.md").write_text("contents " * 1000)
    with start(1024) as service:
        async with Client(build_shared_server(service, "user")) as user:
            page = await call(user, "get_note", path="Folder/A.md")
            cursor = page["next_cursor"]
            assert cursor
            await call(user, "get_note", path="Folder/A.md", cursor=cursor)
            assert (await user.call_tool_mcp("get_note", {
                "path": "Folder/A.md", "vault": "other", "cursor": cursor})).is_error
            saved = work.rename(work.parent / "saved")
            work.mkdir()
            (work / "Inbox.md").write_text("replacement")
            assert (await user.call_tool_mcp("append_to_note", {"path": "Inbox", "content": "x"})).is_error
            assert (work / "Inbox.md").read_text() == "replacement"
            assert not (other / "Inbox.md").exists()
            assert (await call(user, "get_note", vault="other", path="A"))["vault"] == "other"
            work.rename(work.parent / "substitute")
            saved.rename(work)
            assert (await call(user, "get_note", path="Inbox"))["vault"] == "work"


def test_single_vault_shared_handoff(tmp_path, monkeypatch):
    monkeypatch.setenv("VAULT_LOCK_DIR", str(tmp_path / "locks"))
    root = tmp_path / "work"
    root.mkdir()
    first = RootLock(root, shared=False)
    second = RootLock(root, shared=False)
    with pytest.raises(OSError):
        RootLock(root, shared=True)
    first.close()
    second.close()
    writer = RootLock(root, shared=True, state_dir="owner")
    writer.mark(True)
    writer.close()
    with pytest.raises(ValueError):
        RootLock(root, shared=False)
    with pytest.raises(ValueError):
        RootLock(root, shared=True, state_dir="other")
    recovery = RootLock(root, shared=True, state_dir="owner")
    recovery.mark(False)
    recovery.close()
    RootLock(root, shared=False).close()


@pytest.mark.asyncio
async def test_ranked_runtime_and_distinct_admin_grants(setup):
    from tests.integration.test_shared_search import Provider

    work, other, data, start = setup
    data["features"]["semantic_search"] = True
    data["identities"]["user"]["access"]["work"].append({"folder": "/", "allow": ["diagnostics"]})
    data["identities"]["viewer"]["access"]["other"].append({"folder": "/", "allow": ["reindex"]})
    provider = Provider()
    with start(provider=provider) as service:
        for runtime in service.runtimes.values():
            runtime.index.worker.join(30)
            assert runtime.index.gate.is_ready
        async with (Client(build_shared_server(service, "user")) as user,
                    Client(build_shared_server(service, "viewer")) as viewer):
            assert "vault_reindex" not in {t.name for t in await user.list_tools()}
            assert "vault_index_status" not in {t.name for t in await viewer.list_tools()}
            status = await call(user, "vault_index_status")
            assert status["files"] and status["search"] == "ready"
            hits = await call(user, "search", query="hello", vault="*")
            assert not hits.get("partial") and provider.queries == 1
            assert {hit["vault"] for hit in hits["hits"]} == {"work", "other"}
            assert "classified" not in str(hits)
            assert (await call(viewer, "vault_reindex", path="A")) == {"accepted": True, "vault": "other"}
    with start(provider=provider) as service:
        for runtime in service.runtimes.values():
            runtime.index.worker.join(30)
            assert runtime.index.gate.is_ready and not runtime.index.watcher.is_buffering


@pytest.mark.asyncio
@pytest.mark.parametrize("folder", ["Daily/", "Journal\\Daily\\"])
async def test_daily_template_permissions_and_edits(setup, folder):
    work, _, _, start = setup
    (work / ".obsidian").mkdir()
    (work / ".obsidian/daily-notes.json").write_text(json.dumps({"folder": folder}))
    daily_folder = folder.replace("\\", "/").rstrip("/")
    date = "2026-04-03"
    with start() as service:
        async with Client(build_shared_server(service, "user")) as user:
            assert (await user.call_tool_mcp("create_daily_note", {
                "date": date, "template_path": "Hidden.md"})).is_error
            assert not (work / daily_folder).exists()
            created = await call(user, "create_daily_note", date=date, template_path="Folder/A.md")
            assert created["path"] == f"{daily_folder}/{date}.md"
            before = await call(user, "get_daily_note", date=date)
            assert "hello work" in before["content"]
            await call(user, "edit_note", path=created["path"], old_string="hello", new_string="today",
                       expected_revision=before["revision"])
            assert "today work" in (await call(user, "get_daily_note", date=date))["content"]
            await call(user, "delete_note", path=created["path"])
            assert (work / ".trash" / created["path"]).is_file()


@pytest.mark.asyncio
async def test_restored_drive_restarts_watcher_and_reconciles(setup, monkeypatch):
    from unittest.mock import Mock
    from tests.integration.test_shared_search import Provider

    work, _, data, start = setup
    data["vaults"]["work"]["features"] = {"semantic_search": True}
    with start(provider=Provider()) as service:
        runtime = service.runtimes["work"]
        runtime.index.worker.join(30)
        old_index = runtime.index
        old = old_index.watcher
        monkeypatch.setattr(old, "stop", Mock(wraps=old.stop))
        assert old_index.gate.is_ready
        assert service.runtimes["other"].index.worker is None
        async with Client(build_shared_server(service, "user")) as user:
            original = work.rename(work.parent / "detached")
            work.mkdir()
            assert (await user.call_tool_mcp("get_note", {"path": "Inbox"})).is_error
            assert not runtime.ready and not runtime.index.gate.is_ready
            await runtime.io(lambda: None)
            assert old._stopped and runtime.lock is None
            RootLock(original, shared=False).close()
            (original / "Inbox.md").write_text("restored contents")
            work.rename(work.parent / "empty")
            original.rename(work)
            assert "restored" in (await call(user, "get_note", path="Inbox"))["content"]
            runtime.index.worker.join(30)
            assert runtime.index.gate.is_ready and runtime.index.watcher is not old and old._stopped
            assert not (await call(user, "search", query="restored")).get("partial")
            assert old_index.closed and runtime.index is not old_index
            current = runtime.index.watcher
            monkeypatch.setattr(current, "stop", Mock(wraps=current.stop))
    runtime.close()
    old.stop.assert_called_once_with()
    current.stop.assert_called_once_with()
    assert runtime.index.worker is runtime.index.watcher is None


@pytest.mark.asyncio
async def test_slow_root_verification_does_not_hold_mcp_event_loop(setup, monkeypatch):
    import asyncio
    import threading
    from some_vault_some_mcp.vault import storage as shared_storage

    _, _, _, start = setup
    with start() as service:
        async with Client(build_shared_server(service, "user")) as user:
            entered, release = threading.Event(), threading.Event()
            verify = shared_storage.verify_root

            def blocked(policy, vault, **kwargs):
                if vault == "work":
                    entered.set()
                    release.wait(5)
                return verify(policy, vault, **kwargs)

            monkeypatch.setattr(shared_storage, "verify_root", blocked)
            waiting = asyncio.create_task(call(user, "list_vaults"))
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                healthy = await asyncio.wait_for(call(user, "get_note", vault="other", path="A"), 2)
                assert healthy["vault"] == "other" and not waiting.done()
            finally:
                release.set()
                await waiting


@pytest.mark.asyncio
async def test_browse_keeps_readable_neighbors_when_a_note_exceeds_the_limit(setup):
    work, _, _, start = setup
    (work / "Oversized.md").write_text("x" * 128)
    with start() as service:
        service.runtimes["work"].config.max_source_bytes = 80
        async with Client(build_shared_server(service, "user")) as user:
            listing = await call(user, "list_files", include_content=True)
            assert listing["partial"] and all("content" not in entry for entry in listing["files"])
            assert {"path": "Oversized.md", "type": "markdown"} in listing["files"]
            tags = await call(user, "get_tags")
            assert tags["partial"] and "allowed" in str(tags)
            edges = await call(user, "get_outlinks", path="Folder/A.md")
            assert edges["partial"] and "Name.md" in str(edges["valid"])


@pytest.mark.asyncio
async def test_read_error_during_exact_search_marks_coverage_partial(setup, monkeypatch):
    work, _, _, start = setup
    with start() as service:
        async with Client(build_shared_server(service, "user")) as user:
            from some_vault_some_mcp.vault import view as shared_view
            original = shared_view.read_bytes

            def read(config, rel):
                if rel == "Folder/A.md":
                    raise OSError("unreadable note")
                return original(config, rel)

            monkeypatch.setattr(shared_view, "read_bytes", read)
            result = await call(user, "search", query="prior", mode="exact")
            assert result["partial"] and result["hits"][0]["path"] == "Inbox.md"


@pytest.mark.asyncio
async def test_mcp_split_restart_ownership_and_move(setup):
    work, _, data, start = setup
    source = work / "Project.md"
    original = "".join(f"# Part {i}\n\nBody.\n\n" for i in range(4))
    source.write_text(original)
    data["identities"]["user"]["access"]["work"][0]["allow"].append("move")
    params = dict(path="Project.md", max_bytes=14)
    with start() as service:
        async with Client(build_shared_server(service, "user")) as user:
            plan = await call(user, "plan_note_split", **params)
            assert plan["applicable"] and plan["undo_available"]
            receipt = await call(user, "apply_note_split", **params, plan_id=plan["plan_id"],
                                 expected_revision=plan["revision"])
            assert receipt["state"] == "HUB_COMMITTED"
    with pytest.raises(ValueError):
        RootLock(work, shared=False)
    with start() as service:
        async with Client(build_shared_server(service, "user")) as user:
            split = {"split_id": receipt["split_id"]}
            status = await call(user, "get_note_split_status", **split)
            assert status["state"] == "HUB_COMMITTED"
            assert status["source_path"] == source.name and status["child_count"] == plan["child_count"]
            assert status["advice"] and not {"backup", "paths", "next_cursor"}.intersection(status)
            tool = next(t for t in await user.list_tools() if t.name == "get_note_split_status")
            assert set(tool.input_schema["properties"]) == {"split_id", "vault"}
            await call(user, "undo_note_split", **split)
            await call(user, "finalize_note_split", **split)
            assert source.read_text() == original
            (work / "Hidden.md").write_text("[[Project]]")
            assert await call(user, "move_note", old_path="Project", new_path="Renamed") == {
                "moved": True, "vault": "work"}
            assert (work / "Hidden.md").read_text() == "[[Renamed]]"
    RootLock(work, shared=False).close()


@pytest.mark.asyncio
async def test_suffix_resolution_stays_stable_after_move(setup):
    work, _, data, start = setup
    for folder in ("A-/sub", "A/sub"):
        (work / folder).mkdir(parents=True)
    winner = "A-/sub/Work.md"
    (work / winner).write_text("original")
    (work / "Z.md").write_text("other")
    (work / "Ref.md").write_text("[[sub/Work]]")
    data["identities"]["user"]["access"]["work"][0]["allow"].append("move")
    with start() as service:
        async with Client(build_shared_server(service, "user")) as user:
            before = await call(user, "get_outlinks", path="Ref")
            await call(user, "move_note", old_path="Z", new_path="A/sub/Work")
            after = await call(user, "get_outlinks", path="Ref")
            assert before["valid"][0]["resolved_path"] == after["valid"][0]["resolved_path"] == winner


@pytest.mark.skipif(sys.platform != "linux", reason="Linux bind mount table")
def test_reconnected_bind_mount_overlap_is_rejected(setup, monkeypatch):
    from some_vault_some_mcp.vault import storage as shared_storage

    work, other, _, start = setup
    with start() as service:
        original = shared_storage._mounts
        mounts = original()
        base = shared_storage._mount_location(work, mounts)
        mounts[-1] = (base[0], base[1] / "Folder", other, "ext4")
        monkeypatch.setattr(shared_storage, "_mounts", lambda: mounts)
        assert not shared_storage.verify_root(service.policy, "other")
        assert not shared_storage.verify_root(service.policy, "work")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux mount device numbering")
def test_pending_marker_survives_device_renumbering(tmp_path, monkeypatch):
    import os

    monkeypatch.setenv("VAULT_LOCK_DIR", str(tmp_path / "locks"))
    root = tmp_path / "vault"
    root.mkdir()
    lock = RootLock(root, shared=True, state_dir="owner")
    lock.mark(True)
    lock.close()
    real_stat = Path.stat

    def stat(path, **kwargs):
        info = real_stat(path, **kwargs)
        if path == root:
            fields = list(info)
            fields[2] += 1
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(Path, "stat", stat)
    with pytest.raises(ValueError, match="shared recovery"):
        RootLock(root, shared=False)


@pytest.mark.asyncio
async def test_case_distinct_vault_mutations_use_separate_worker_locks(setup):
    from some_vault_some_mcp.core.atomic_write import file_locks

    work, other, data, start = setup
    if (other.parent / "WORK").exists():
        pytest.skip("Requires two case-distinct sibling directories")
    upper = other.rename(other.parent / "WORK")
    data["vaults"]["other"]["path"] = str(upper)
    data["identities"]["user"]["access"]["other"][0]["allow"].append("create")
    with start() as service:
        async with Client(build_shared_server(service, "user")) as user:
            import asyncio
            async with file_locks(str(work / "New.md")):
                await asyncio.wait_for(call(user, "create_note", vault="other", path="New", content="only here"), 3)
            assert not (work / "New.md").exists() and (upper / "New.md").read_text() == "only here"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["mark-record", "begin-record", *(
    ["mark-directory"] if os.name != "nt" else []
)])
async def test_failed_marker_sync_stops_writes_until_restart(setup, monkeypatch, failure):
    from some_vault_some_mcp.mcp.server import Gateway

    work, _, data, start = setup
    data["identities"]["user"]["access"]["work"][0]["allow"].append("move")
    sync = os.fsync
    injected = False

    with start() as service:
        runtime = service.runtimes["work"]
        lock = runtime.lock

        def fail_once(fd):
            nonlocal injected
            if failure == "mark-directory":
                target = os.path.samestat(os.fstat(fd), lock.folder.stat())
            else:
                target = fd == lock.file.fileno() and bool(lock.ids) == (failure == "begin-record")
            if target and not injected:
                injected = True
                raise OSError("simulated sync failure")
            sync(fd)

        gateway = Gateway(service, "user", {"move_note": "move_note"})
        args = {"old_path": "Folder/A", "new_path": "Moved"}
        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", fail_once)
            assert (await gateway.result("move_note", args))["kind"] == "error"
            assert injected
            assert (work / "Folder/A.md").is_file()
            assert not (work / "Moved.md").exists()
            if failure == "begin-record":
                assert not lock.ids and lock.path.read_bytes() == b""
            else:
                assert runtime.offline
                assert (await gateway.result("move_note", args))["code"] == "VAULT_NOT_AVAILABLE"
    with start() as service:
        assert service.runtimes["work"].ready
    RootLock(work, shared=False).close()


@pytest.mark.asyncio
async def test_cancelled_discovery_keeps_lock_until_check_returns(setup, monkeypatch):
    import asyncio
    import threading
    from some_vault_some_mcp.mcp.server import Gateway

    work, _, _, start = setup
    entered, release = threading.Event(), threading.Event()

    def check():
        entered.set()
        assert release.wait(5)

    with start() as service:
        runtime = service.runtimes["work"]
        monkeypatch.setattr(runtime.lock, "check", check)
        gateway = Gateway(service, "user", {})
        discovery = asyncio.create_task(gateway.refresh(discovery=True))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            discovery.cancel()
            with pytest.raises(asyncio.CancelledError):
                await discovery
            closing = asyncio.create_task(asyncio.to_thread(service.close))
            done, _ = await asyncio.wait({closing}, timeout=0.2)
            assert not done
            with pytest.raises(OSError):
                RootLock(work, shared=False)
        finally:
            release.set()
        await closing
    RootLock(work, shared=False).close()


@pytest.mark.asyncio
async def test_cancelled_publication_holds_worker_and_root_until_done(setup, monkeypatch):
    import asyncio
    import threading
    from some_vault_some_mcp.core.split_storage import Storage
    from some_vault_some_mcp.mcp.server import Gateway

    work, _, _, start = setup
    entered, release = threading.Event(), threading.Event()
    publication = Storage.move_at

    def hold(*args, **kwargs):
        entered.set()
        assert release.wait(8)
        return publication(*args, **kwargs)

    monkeypatch.setattr(Storage, "move_at", hold)
    service = start()
    runtime = service.runtimes["work"]
    gateway = Gateway(service, "user", {"create_note": "create_note"})
    first = asyncio.create_task(gateway.result("create_note", {"path": "First", "content": "one"}))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        other_entered = threading.Event()
        second = asyncio.create_task(runtime.io(other_entered.set))
        await asyncio.sleep(0)
        closing = asyncio.create_task(asyncio.to_thread(service.close))
        assert not await asyncio.to_thread(other_entered.wait, 0.1)
        assert not closing.done()
        with pytest.raises(OSError):
            RootLock(work, shared=False)
    finally:
        release.set()
        if "closing" in locals():
            await closing
        else:
            await asyncio.to_thread(service.close)
    await asyncio.gather(second, return_exceptions=True)
    assert (work / "First.md").read_text() == "one"
    RootLock(work, shared=False).close()


@pytest.mark.asyncio
async def test_get_note_classifies_identical_bytes_once_per_request(setup, monkeypatch):
    from unittest.mock import Mock

    from some_vault_some_mcp.core import note_source, privacy
    from some_vault_some_mcp.mcp.server import Gateway

    work, _, data, start = setup
    data["vaults"]["work"]["privacy"] = {"excluded_tags": ["private"]}
    note = work / "Inbox.md"
    note.write_text("#visible")
    with start() as service:
        gateway = Gateway(service, "user", {"get_note": "get_note"})
        classify = Mock(wraps=privacy.classify)
        monkeypatch.setattr(privacy, "classify", classify)
        for count in (1, 2):
            result = await gateway.run("get_note", {"path": "Inbox.md"})
            assert "#visible" in str(result)
            assert classify.call_count == count

        read_snapshot = note_source.read_snapshot

        def replace_before_snapshot(*args, **kwargs):
            note.write_text("#private")
            return read_snapshot(*args, **kwargs)

        monkeypatch.setattr(note_source, "read_snapshot", replace_before_snapshot)
        with pytest.raises(ValueError, match="NOT_FOUND"):
            await gateway.run("get_note", {"path": "Inbox.md"})
        assert classify.call_count == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["read", "move"])
async def test_substitution_mid_request_never_reads_or_mutates_replacement(setup, monkeypatch, operation):
    from some_vault_some_mcp.core import note_source, split_storage
    from some_vault_some_mcp.mcp.server import Gateway

    work, _, data, start = setup
    data["identities"]["user"]["access"]["work"][0]["allow"].append("move")
    detached = work.parent / "detached"

    def substitute(function):
        def wrapped(*args, **kwargs):
            if not detached.exists():
                work.rename(detached)
                work.mkdir()
                (work / "Inbox.md").write_text("replacement")
            return function(*args, **kwargs)
        return wrapped

    with start() as service:
        gateway = Gateway(service, "user", {"get_note": "get_note", "move_note": "move_note"})
        if operation == "read":
            monkeypatch.setattr(note_source, "read_snapshot", substitute(note_source.read_snapshot))
            result = await gateway.result("get_note", {"path": "Inbox.md"})
        else:
            monkeypatch.setattr(split_storage.Storage, "__enter__", substitute(split_storage.Storage.__enter__))
            result = await gateway.result("move_note", {"old_path": "Inbox.md", "new_path": "Moved.md"})
        assert result["kind"] == "error" and "replacement" not in str(result)
        assert (work / "Inbox.md").read_text() == "replacement"
        assert (detached / "Inbox.md").read_text() == "prior"
        assert set(work.iterdir()) == {work / "Inbox.md"}


@pytest.mark.asyncio
async def test_daily_discovery_on_first_owned_activation(setup):
    work, _, data, start = setup
    data["vaults"]["other"]["features"]["daily_notes"] = False
    with start() as initial:
        policy = initial.policy
    (work / "2026-03-04.md").write_text("daily")
    detached = work.rename(work.parent / "detached")
    with Service(policy, VaultMcpConfig()) as service:
        async with Client(build_shared_server(service, "user")) as user:
            assert "get_daily_note" not in {tool.name for tool in await user.list_tools()}
            detached.rename(work)
            await call(user, "list_vaults")
            assert "get_daily_note" in {tool.name for tool in await user.list_tools()}
            assert (await call(user, "get_daily_note", date="2026-03-04"))["content"] == "daily"


@pytest.mark.asyncio
async def test_lost_mount_during_journal_scan_keeps_handoff_blocked(setup, monkeypatch):
    from some_vault_some_mcp.transactions import recovery

    work, _, _, start = setup
    (work / "Project.md").write_text("".join(f"# Part {i}\n\nBody.\n\n" for i in range(4)))
    params = dict(path="Project.md", max_bytes=14)
    detached = work.parent / "detached"
    outstanding = recovery.outstanding

    def disconnect(*args):
        work.rename(detached)
        work.mkdir()
        return outstanding(*args)

    with start() as service:
        async with Client(build_shared_server(service, "user")) as user:
            plan = await call(user, "plan_note_split", **params)
            monkeypatch.setattr(recovery, "outstanding", disconnect)
            result = await user.call_tool_mcp("apply_note_split", {
                **params, "plan_id": plan["plan_id"], "expected_revision": plan["revision"]})
            assert result.is_error
    work.rename(work.parent / "empty")
    detached.rename(work)
    with pytest.raises(ValueError, match="shared recovery"):
        RootLock(work, shared=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", [True, False])
async def test_renamed_parent_cannot_redirect_staged_creation(setup, monkeypatch, replacement):
    from some_vault_some_mcp.core.split_storage import Storage
    from some_vault_some_mcp.mcp.server import Gateway

    work, _, _, start = setup
    inbox = work / "Incoming"
    inbox.mkdir()
    archive = work / "Archive"
    create = Storage.create
    attempted = False

    def stage(*args, **kwargs):
        nonlocal attempted
        create(*args, **kwargs)
        attempted = True
        if os.name == "nt":
            with pytest.raises(PermissionError):
                inbox.rename(archive)
            return
        inbox.rename(archive)
        if replacement:
            inbox.mkdir()

    with start() as service:
        gateway = Gateway(service, "user", {"create_note": "create_note"})
        monkeypatch.setattr(Storage, "create", stage)
        result = await gateway.result("create_note", {"path": "Incoming/P.md", "content": "sensitive"})
        assert attempted
        if os.name == "nt":
            assert result["kind"] == "created"
            assert (inbox / "P.md").read_text() == "sensitive"
            assert not archive.exists()
        else:
            assert result["kind"] == "error"
            assert not list(archive.iterdir()) and not (inbox / "P.md").exists()


async def test_native_crash_recovery(setup):
    """Lose the worker between the original rename and the journal update."""
    import subprocess

    work, _, _, start = setup
    source = work / "Crash.md"
    original = b"# Alpha\n\nFirst.\n\n# Beta\n\nSecond.\n"
    source.write_bytes(original)
    inode = source.stat().st_ino
    with start():
        pass
    child = """
import asyncio, os, sys
from some_vault_some_mcp.core.split_storage import Storage
from some_vault_some_mcp.server import build_server
from some_vault_some_mcp.permissions.config import load_shared
from some_vault_some_mcp.vault.runtime import Service
from some_vault_some_mcp.mcp.server import Gateway
from some_vault_some_mcp.config import VaultMcpConfig

move = Storage.move
def interrupt(self, src, dst, **kwargs):
    move(self, src, dst, **kwargs)
    if dst.endswith('/original'):
        os._exit(41)
Storage.move = interrupt
async def main():
    with Service(load_shared(sys.argv[1]), VaultMcpConfig()) as service:
        names = ['plan_note_split','apply_note_split','get_note_split_status']
        gateway = Gateway(service, 'user', {k: k for k in names})
        args = dict(path='Crash.md', max_bytes=19)
        plan = await gateway.run('plan_note_split', args)
        await gateway.run('apply_note_split', dict(args, plan_id=plan['plan_id'],
                                                  expected_revision=plan['revision']))
asyncio.run(main())
"""
    result = subprocess.run([sys.executable, "-c", child, str(work.parent / "config.yml")], timeout=45)
    assert result.returncode == 41 and not source.exists()
    with pytest.raises(ValueError):
        RootLock(work, shared=False)
    for _ in range(2):
        with start() as service:
            async with Client(build_shared_server(service, "user")) as client:
                item, = (await call(client, "get_note_split_status"))["splits"]
                assert item["state"] == "HUB_COMMITTED"
                assert source.is_file() and source.stat().st_ino != inode
    with start() as service:
        async with Client(build_shared_server(service, "user")) as client:
            for tool in ("undo_note_split", "finalize_note_split"):
                await call(client, tool, split_id=item["split_id"])
    assert source.read_bytes() == original and source.stat().st_ino == inode
    RootLock(work, shared=False).close()


async def test_clean_replacement_requires_fresh_handles(setup):
    import shutil
    work, _, _, start = setup
    (work / "Long.md").write_bytes(b"abcdef" * 3000)
    (work / "Project.md").write_bytes(b"# Alpha\n\nFirst.\n\n# Beta\n\nSecond.\n")
    with start() as service:
        runtime = service.runtimes["work"]
        old_index = runtime.config.db_path
        old_active = runtime.config.active
        executor = runtime.operations
        async with Client(build_shared_server(service, "user"), mode="legacy") as user:
            page = await call(user, "get_note", path="Long.md")
            plan = await call(user, "plan_note_split", path="Project.md", max_bytes=19)
            assert page["next_cursor"] and plan["applicable"]
            prior = work.rename(work.parent / "prior")
            shutil.copytree(prior, work)
            assert (await user.call_tool_mcp("get_note", {"path": "Inbox"})).is_error
            assert (await call(user, "get_note", path="Inbox"))["vault"] == "work"
            assert old_index != runtime.config.db_path
            assert runtime.operations is executor
            assert runtime.config.active is not old_active
            assert runtime.config.active.token != old_active.token
            assert old_active.lock.file.closed
            assert (await user.call_tool_mcp("get_note", {
                "path": "Long.md", "cursor": page["next_cursor"]})).is_error
            assert (await user.call_tool_mcp("append_to_note", {"path": "Inbox", "content": "old"})).is_error
        async with Client(build_shared_server(service, "user")) as fresh:
            assert (await fresh.call_tool_mcp("apply_note_split", {
                "path": "Project.md", "plan_id": plan["plan_id"], "max_bytes": 19,
                "expected_revision": plan["revision"]})).is_error
            assert await call(fresh, "append_to_note", path="Inbox", content="new") == {
                "vault": "work", "appended": True}
            assert "old" not in (work / "Inbox.md").read_text()
            assert (prior / "Inbox.md").read_text() == "prior"


def test_missing_journal_cannot_silently_clear_ownership(setup):
    work, _, _, start = setup
    with start() as service:
        service.runtimes["work"].lock.begin("a" * 32)
    with start() as service:
        assert not service.runtimes["work"].ready
        assert service.runtimes["other"].ready
    with pytest.raises(ValueError):
        RootLock(work, shared=False)


async def test_detached_peer_cannot_enter_another_vault(setup):
    work, other, _, start = setup
    with start() as service:
        other.rename(work / "Nested")
        async with Client(build_shared_server(service, "user")) as user:
            result = await user.call_tool_mcp("get_note", {"path": "Nested/A.md"})
            assert result.is_error and "hello other" not in str(result)


async def test_unmanaged_links_are_excluded_from_single_vault_reads(setup):
    from some_vault_some_mcp.server import build_server
    from some_vault_some_mcp.vault.paths import walk_vault
    work, other, _, _ = setup
    (work / "Alias.md").hardlink_to(other / "A.md")
    assert "Alias.md" not in walk_vault(str(work))
    async with Client(build_server(VaultMcpConfig(vault_path=str(work)), None)) as client:
        assert (await client.call_tool_mcp("get_note", {"path": "Alias"})).is_error


async def test_reconnected_peer_still_reserves_old_tree(setup):
    work, other, _, start = setup
    with start() as service:
        work.rename(other / "Nested")
        work.mkdir()
        (work / "Fresh.md").write_text("replacement")
        runtime = service.runtimes["work"]
        assert not runtime.valid()
        await runtime.reconnect()
        assert runtime.ready
        async with Client(build_shared_server(service, "viewer")) as user:
            result = await user.call_tool_mcp("get_note", {"path": "Nested/Hidden.md"})
            assert result.is_error and "classified" not in str(result)


async def test_discovery_rechecks_changed_roots(setup):
    work, _, data, start = setup
    data["vaults"]["other"]["features"]["daily_notes"] = False
    with start() as service:
        async with Client(build_shared_server(service, "user"), mode="legacy") as client:
            assert "get_daily_note" in {t.name for t in await client.list_tools()}
            detached = work.rename(work.parent / "unavailable")
            assert "get_daily_note" not in {t.name for t in await client.list_tools()}
            detached.rename(work)
            assert "get_daily_note" in {t.name for t in await client.list_tools()}


def test_windows_local_entries_reject_offline_and_redirects():
    from some_vault_some_mcp.vault.paths import local_entry

    assert local_entry(0x400, 0x9000301A)
    assert not local_entry(0x400, 0xA0000003)
    assert not local_entry(0x1400, 0x9000301A)
    assert not local_entry(0x400400, 0x9000301A)

@pytest.mark.asyncio
async def test_single_vault_scan_allows_atomic_edits_and_retries_after_transaction(setup, monkeypatch):
    from contextlib import closing
    from unittest.mock import Mock
    from some_vault_some_mcp.server import build_server
    from some_vault_some_mcp.core import watcher

    root, *_ = setup
    with closing(RootLock(root, shared=False)) as lock, closing(RootLock(root, shared=False)) as peer:
        config = VaultMcpConfig(vault_path=str(root))
        config.active.lock = lock
        with peer.single_vault(config):
            async with Client(build_server(config, None)) as client:
                await client.call_tool("append_to_note", {"path": "Inbox.md", "content": "captured"})
                assert "captured" in (root / "Inbox.md").read_text()
            with pytest.raises(BlockingIOError), lock.single_vault(config, transaction=True):
                pytest.fail("transaction overlapped a scan")
        with peer.single_vault(config, write=True), pytest.raises(BlockingIOError), lock.single_vault(config, write=True):
            pytest.fail("two concurrent writers")

        index = Mock()
        monkeypatch.setattr(watcher, "incremental_index", index)
        handler = watcher._VaultEventHandler(str(root), str(root.parent / "db"), None)
        handler.index_options = {"single_vault_config": config}
        try:
            with peer.single_vault(config, transaction=True):
                handler._pending.add("Inbox.md")
                handler._flush()
                assert handler._pending == {"Inbox.md"} and not handler.is_buffering
                index.assert_not_called()
            handler._flush()
            assert index.call_args.kwargs["only_files"] == {"Inbox.md"}
        finally:
            handler.stop()


@pytest.mark.asyncio
async def test_shared_canvas_links_policy_privacy_symlinks_and_features(setup, tmp_path, monkeypatch):
    work, _, data, start = setup
    (work / "Public").mkdir()
    (work / "Private").mkdir()
    # Oversized canvas (> max_source_bytes=256) and uppercase .CANVAS with fake wikilink
    (work / "Public" / "Board.canvas").write_text('{"text":"' + "x" * 300 + '"}')
    (work / "Public" / "Upper.CANVAS").write_text('{"text":"[[not-a-note]]"}')
    (work / "Private" / "Board.canvas").write_text("{}")
    (work / "Private" / "Secret.canvas").write_text("{}")
    # Closer denied Private/Board.canvas vs allowed Public/Board.canvas
    (work / "Private" / "PublicRef.md").write_text(
        "[[Board.canvas]] [[Private/Secret.canvas]] [[Upper.CANVAS]] "
        "[[SymIn.canvas]] [[SymOut.canvas]] [[Hard.canvas]] [[Hidden.canvas]] [[AliasHidden.canvas]]\n"
    )
    # Hidden tagged .canvas.md and aliased note must not leak via .md fallthrough
    (work / "Public" / "Hidden.canvas.md").write_text("#private\nsecret")
    (work / "Public" / "TaggedAlias.md").write_text("---\naliases: [AliasHidden.canvas]\n---\n#private\nsecret")
    outside = work.parent / "outside.canvas"
    outside.write_text("{}")
    os.symlink(work / "Public" / "Board.canvas", work / "Public" / "SymIn.canvas")
    os.symlink(outside, work / "Public" / "SymOut.canvas")
    os.link(work / "Private" / "Secret.canvas", work / "Public" / "Hard.canvas")

    # discover-only on Public/ (no read on .canvas), read on Private/PublicRef.md and Public/TaggedAlias.md
    # (so TaggedAlias.md would resolve as an alias if excluded_tags failed), denied on Private/*.canvas
    data["vaults"]["work"]["privacy"] = {"excluded_tags": ["private"]}
    data["identities"]["user"]["access"]["work"] = [
        {"folder": "Public/", "allow": ["discover"]},
        {"note": "Public/TaggedAlias.md", "allow": ["read"]},
        {"note": "Private/PublicRef.md", "allow": ["read"]},
    ]
    with start() as service:
        service.runtimes["work"].config.max_source_bytes = 256
        async with Client(build_shared_server(service, "user")) as user:
            broken = await call(user, "find_broken_links", vault="work")
            assert "partial" not in broken
            broken_targets = [r["target_link"] for r in broken["results"]]
            assert broken_targets == [
                "Private/Secret.canvas", "SymIn.canvas", "SymOut.canvas",
                "Hard.canvas", "Hidden.canvas", "AliasHidden.canvas",
            ]
            out = await call(user, "get_outlinks", vault="work", path="Private/PublicRef.md")
            assert "partial" not in out
            assert [e["resolved_path"] for e in out["valid"]] == ["Public/Board.canvas", "Public/Upper.CANVAS"]
            assert [e["target"] for e in out["broken"]] == broken_targets

    # Renamed list_files preserves canvas resolution
    overrides = tmp_path / "overrides.yaml"
    overrides.write_text("tools:\n  list_files:\n    name: canvases\n")
    monkeypatch.setenv("VAULT_MCP_OVERRIDES", str(overrides))
    with start() as service:
        async with Client(build_shared_server(service, "user")) as user:
            out = await call(user, "get_outlinks", vault="work", path="Private/PublicRef.md")
            assert [e["resolved_path"] for e in out["valid"]] == ["Public/Board.canvas", "Public/Upper.CANVAS"]

    # Disabled list_files blocks canvas resolution in both tools
    overrides.write_text("disabled:\n  - list_files\n")
    with start() as service:
        async with Client(build_shared_server(service, "user")) as user:
            broken = await call(user, "find_broken_links", vault="work")
            assert "Board.canvas" in [r["target_link"] for r in broken["results"]]
            out = await call(user, "get_outlinks", vault="work", path="Private/PublicRef.md")
            assert out["valid"] == []

    # features.canvas: false blocks canvas resolution in both tools even with full "/" access
    monkeypatch.delenv("VAULT_MCP_OVERRIDES")
    data["vaults"]["work"]["features"] = {"canvas": False}
    data["identities"]["user"]["access"]["work"] = [{"folder": "/", "allow": ["read", "discover"]}]
    with start() as service:
        async with Client(build_shared_server(service, "user")) as user:
            broken = await call(user, "find_broken_links", vault="work")
            assert "Board.canvas" in [r["target_link"] for r in broken["results"]]
            out = await call(user, "get_outlinks", vault="work", path="Private/PublicRef.md")
            assert out["valid"] == []


def test_missing_reindex_path_does_not_block_startup(setup, monkeypatch):
    import threading
    from some_vault_some_mcp.search import generations
    from some_vault_some_mcp.vault.view import VaultView
    from tests.integration.test_shared_search import Provider

    _, _, data, start = setup
    data["vaults"]["work"]["features"] = {"semantic_search": True}
    resolving = threading.Event()

    def wait_for_request(*args, **kwargs):
        assert resolving.wait(15)
        return False

    monkeypatch.setattr(generations, "has_compatible_index", wait_for_request)
    with start(provider=Provider()) as service:
        runtime = service.runtimes["work"]
        view = VaultView(runtime, "user", {})
        resolve = view.resolve

        def resolve_during_startup(path):
            resolving.set()
            runtime.index.worker.join(15)
            return resolve(path)

        monkeypatch.setattr(view, "resolve", resolve_during_startup)
        with pytest.raises(ValueError, match="NOT_FOUND"):
            runtime.index.reindex(view, "Missing")
        assert runtime.index.gate.is_ready and not runtime.index.watcher.is_buffering


def test_startup_waits_for_manual_reindex_during_watcher_creation(setup, monkeypatch):
    import threading
    from unittest.mock import Mock
    from some_vault_some_mcp.core import watcher
    from some_vault_some_mcp.vault.view import VaultView
    from tests.integration.test_shared_search import Provider

    _, _, data, start = setup
    data["vaults"]["work"]["features"] = {"semantic_search": True}
    validating, contended = threading.Event(), threading.Event()
    create = watcher.start_watcher

    def delayed_watcher(*args, **kwargs):
        assert validating.wait(15)
        return create(*args, **kwargs)

    monkeypatch.setattr(watcher, "start_watcher", delayed_watcher)
    with start(provider=Provider()) as service:
        runtime = service.runtimes["work"]
        view = VaultView(runtime, "user", {})
        index = runtime.index
        lock, valid = index._lock, runtime.valid

        def acquire(*, blocking):
            if lock.locked():
                contended.set()
            return lock.acquire(blocking=blocking)

        def validate():
            if threading.current_thread() is not index.worker:
                validating.set()
                assert contended.wait(15)
            return valid()

        with monkeypatch.context() as patch:
            patch.setattr(index, "_lock", Mock(wraps=lock, acquire=acquire))
            patch.setattr(runtime, "valid", validate)
            with pytest.raises(ValueError, match="INDEX_UNAVAILABLE"):
                index.reindex(view, "Inbox")
            index.worker.join(15)
        assert index.gate.is_ready and not index.watcher.is_buffering
