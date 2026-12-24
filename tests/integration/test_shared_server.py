"""Exercise shared dispatch through MCP, including the low-level SDK path."""

import json
import sys

import pytest
import yaml
from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.shared_policy import load_shared
from some_vault_some_mcp.shared_runtime import RootLock, Service
from some_vault_some_mcp.shared_server import build_shared_server
from some_vault_some_mcp.shared_storage import enroll_root


@pytest.fixture
def setup(tmp_path, monkeypatch):
    for key in ("VAULT_PATH", "LANCE_DB_PATH", "VAULT_API_KEY", "VAULT_ALLOW_UNAUTH_SSE",
                "VAULT_ENABLE_NOTE_EDITING", "VAULT_ENABLE_NOTE_SPLIT_APPLY", "VAULT_NOTE_SPLIT_GRAMMAR",
                "VAULT_MCP_OVERRIDES", "some_vault_some_mcp_OVERRIDES", "VAULT_EXCLUDED_DIRS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("VAULT_LOCK_DIR", str(tmp_path / "locks"))
    if not sys.platform.startswith("linux"):
        pytest.skip("Shared enrollment requires verified Linux file identities")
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
                "work": [{"folder": "/", "allow": ["read", "edit", "create", "append", "delete"]},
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

    def start(budget=12000):
        config.write_text(yaml.safe_dump(data))
        policy = load_shared(str(config))
        for vault in policy.vaults:
            try:
                enroll_root(policy, vault)
            except ValueError as exc:
                if "identity" in str(exc) or "identities" in str(exc) or "storage" in str(exc):
                    pytest.skip(f"Test volume lacks stable identifiers ({exc})")
                raise
        return Service(policy, VaultMcpConfig(max_read_response_bytes=budget))

    return work, other, data, start


async def call(client, name, **args):
    result = await client.call_tool_mcp(name, args)
    assert not result.is_error, result.content
    return json.loads(result.content[0].text)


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
            paths = {item["path"]: item for item in (await call(user, "list_notes"))["notes"]}
            assert set(paths) == {"Folder/A.md", "Name.md", "Inbox.md"}
            assert paths["Name.md"] == {"path": "Name.md", "type": "markdown"}
            for name in ("Name", "Hidden", "symlink", "linked", "../other/A"):
                assert (await user.call_tool_mcp("get_note", {"path": name})).is_error
            assert (await call(user, "list_notes", tags=["confidential"]))["notes"] == []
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
async def test_paging_and_vault_identity(setup):
    work, other, data, start = setup
    (work / "Folder" / "A.md").write_text("contents " * 1000)
    for i in range(6):
        path = work.parent / f"tmp{i}"
        path.mkdir()
        data["vaults"][path.name] = {"path": str(path)}
        data["identities"]["user"]["access"][path.name] = [{"folder": "/", "allow": ["read"]}]
    with start(512) as service:
        async with Client(build_shared_server(service, "user")) as user:
            result = await call(user, "list_vaults")
            ids = []
            while True:
                ids.extend(v["vault"] for v in result["vaults"])
                cursor = result["next_cursor"]
                if not cursor:
                    break
                result = await call(user, "list_vaults", cursor=cursor)
            assert ids == sorted(data["vaults"])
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


def test_legacy_shared_handoff(tmp_path, monkeypatch):
    monkeypatch.setenv("VAULT_LOCK_DIR", str(tmp_path / "locks"))
    root = tmp_path / "work"
    root.mkdir()
    first = RootLock(root, shared=False)
    second = RootLock(root, shared=False)
    with pytest.raises(OSError):
        RootLock(root, shared=True)
    first.close()
    second.close()
    if sys.platform == "win32":
        return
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
