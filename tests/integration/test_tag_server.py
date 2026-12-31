"""Hidden tags through real MCP dispatch, with live and indexed data."""

import json
from contextlib import asynccontextmanager

import pytest
from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.mcp.responses import FORMAT
from some_vault_some_mcp.server import build_server
from some_vault_some_mcp.mcp.server import build_shared_server
from tests.integration.test_search_navigation import _locators, _open, _search
from tests.integration.test_shared_server import call, setup
from tests.integration.test_shared_search import Provider

PRIVATE = frozenset({"private"})


async def refuse(client, name, **args):
    result = await client.call_tool_mcp(name, args)
    assert result.is_error, result.content
    return result.content[0].text


@asynccontextmanager
async def single_vault(path, *, navigation_only=False, provider=None, **options):
    config = VaultMcpConfig(vault_path=str(path), db_path=str(path.parent / "private.lance"),
                            excluded_tags=PRIVATE, protected_tags=PRIVATE, enable_note_editing=True, **options)
    if provider is not None:
        from some_vault_some_mcp.core.indexer import full_index
        full_index(config.vault_path, config.db_path, provider, shared_config=config)
    mcp = build_server(config, provider, navigation_only=navigation_only)
    try:
        async with Client(mcp) as user:
            yield user
    finally:
        mcp._local_runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("navigation_only", [False, True])
async def test_single_vault_short_pages_and_live_tag_changes(tmp_path, navigation_only):
    path = tmp_path / "vault"
    path.mkdir()
    (path / "Open.md").write_text("See [[Hidden]]")
    (path / "Hidden.md").write_text("#private\nsecret-text")
    long = path / "Long.md"
    long.write_text("page " * 500)
    (path / "Folder").mkdir()
    (path / "Folder" / "Short.md").write_text("short")
    literal_json = '{"kind":"note_page","content":"literal"}'
    (path / "Looks.md").write_text(literal_json)
    async with single_vault(path, navigation_only=navigation_only, max_read_response_bytes=1024) as user:
        tools = {t.name: t.input_schema for t in await user.list_tools()}
        assert "list_vaults" not in tools and all("vault" not in t["properties"] for t in tools.values())
        assert (await call(user, "get_note", path="Open", vault="other"))["content"] == "See [[Hidden]]"
        assert (await user.read_resource("obsidian://note/Open.md"))[0].text == "See [[Hidden]]"
        literal = await user.call_tool_mcp("get_note", {"path": "Looks"})
        assert json.loads(literal.content[0].text)["content"] == literal_json and FORMAT not in (literal.meta or {})
        spellings = ["Short"]
        if not (path / "Folder" / "short.md").exists():
            spellings.append("Folder/short")
        for spelling in spellings:
            result = await user.call_tool_mcp("get_note", {"path": spelling})
            fallback_page = json.loads(result.content[0].text)
            assert "kind" not in fallback_page
            assert fallback_page["resolved_path"] == "Folder/Short.md" and fallback_page["content"] == "short"
        hidden = await user.call_tool_mcp("get_note", {"path": "Hidden"})
        assert hidden.is_error and json.loads(hidden.content[0].text)["kind"] == "error"
        assert hidden.content[0].text == await refuse(user, "get_note", path="Missing")
        hidden_resource, = await user.read_resource("obsidian://note/Hidden.md")
        missing_resource, = await user.read_resource("obsidian://note/Missing.md")
        assert hidden_resource.meta[FORMAT] == missing_resource.meta[FORMAT] == "error"
        assert hidden_resource.text == missing_resource.text
        resource_page, = await user.read_resource("obsidian://note/Long.md")
        assert resource_page.meta[FORMAT] == "note_page"
        assert json.loads(resource_page.text)["next_cursor"]
        result = await user.call_tool_mcp("get_note", {"path": "Long", "max_bytes": 1024})
        assert len(result.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 1024
        page = json.loads(result.content[0].text)
        assert "kind" not in page and "vault" not in page and page["next_cursor"]
        long.write_text("#private\n" + long.read_text())
        blocked = await refuse(user, "get_note", path="Long.md", cursor=page["next_cursor"])
        assert json.loads(blocked)["code"] == "NOT_FOUND"
        await refuse(user, "find_in_note", path="Long", query="page")
        await refuse(user, "get_note", path="Long", vault="*")


@pytest.mark.asyncio
async def test_single_vault_index_must_be_outside_vault(tmp_path):
    cfg = VaultMcpConfig(vault_path=str(tmp_path), db_path=str(tmp_path / "index"), excluded_tags=PRIVATE)
    with pytest.raises(ValueError, match="outside"):
        build_server(cfg, None)
    assert not (tmp_path / "index").exists()
    async with single_vault(tmp_path, navigation_only=True) as user:
        assert await user.list_tools()


@pytest.mark.asyncio
async def test_shared_privacy_overrides_path_permissions_and_blind_append(setup):
    work, _, data, start = setup
    for name in ("user", "bot"):
        data["identities"][name]["privacy"] = {"excluded_tags": ["private"]}
    data["identities"]["user"]["access"]["work"].append({"note": "Inbox.md", "allow": ["delete_hard"]})
    data["identities"]["local"] = {"token_env": "LOCAL", "access": {
        "work": [{"folder": "/", "allow": ["read", "edit", "create", "append"]}]}}
    private = work / "Inbox.md"
    private.write_text("sensitive #Private/medical")
    (work / "Folder" / "A.md").write_text("public [[Inbox]]")
    (work / "Malformed.md").write_text("---\ntags: #private\n---\nsensitive")
    with start() as service:
        async with (Client(build_shared_server(service, "user")) as user,
                    Client(build_shared_server(service, "bot")) as bot,
                    Client(build_shared_server(service, "local")) as trusted):
            assert "sensitive" in str(await call(trusted, "get_note", path="Inbox"))
            assert (await call(user, "get_note", path="A"))["content"] == "public [[Inbox]]"
            for hidden in ("Inbox", "Malformed"):
                assert await refuse(user, "get_note", path=hidden) == await refuse(user, "get_note", path="missing")
            assert "Inbox" not in str(await call(user, "list_files"))
            assert "private" not in str(await call(user, "get_tags")).lower()
            edges = await call(user, "get_outlinks", path="Folder/A")
            assert edges["broken"][0]["target"] == "Inbox"
            await refuse(user, "create_daily_note", date="2026-01-02", template_path="Inbox")
            await refuse(user, "create_canvas", path="C", nodes='[{"type":"file","file":"Inbox"}]')
            assert not (work / "C.canvas").exists()
            await refuse(bot, "append_to_note", path="Inbox", content="x")
            await refuse(user, "delete_note", path="Inbox", permanent=True)
            await refuse(trusted, "edit_note", path="Inbox", old_string="medical", new_string="finance")
            await refuse(trusted, "update_frontmatter", path="Folder/A", properties='{"tags":["private"]}')
            await refuse(user, "create_note", path="New", content="secret #private")
            assert not (work / "New.md").exists()
            assert private.read_text() == "sensitive #Private/medical"
            await call(trusted, "edit_note", path="Inbox", old_string="sensitive", new_string="changed")
            assert private.read_text() == "changed #Private/medical"
            private.write_text("public now")
            assert "public now" in str(await call(user, "get_note", path="Inbox"))


@pytest.mark.asyncio
async def test_single_vault_read_write_and_ranked_search(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    (root / "Open.md").write_text("apple public")
    (root / "Private.md").write_text("apple classified #private")
    (root / "Malformed.md").write_bytes(b"apple\xff")
    async with single_vault(root, provider=Provider(), max_read_response_bytes=1024) as user:
        for mode in ("exact", "semantic", "hybrid"):
            result = await _search(user, mode, query="apple", budget=1024, top_k=1, vault="*")
            assert len(result["hits"]) == 1 and "apple public" in str(result)
            assert "truncated" not in result and "partial" not in result
            assert all(value not in str(result) for value in ("Private.md", "Malformed.md"))
            assert not _locators(result)
        assert await call(user, "vault_index_status") == {"search": "ready"}
        await refuse(user, "vault_reindex", path="Private.md")
        await refuse(user, "create_note", path="New", content="new #private")
        await refuse(user, "append_to_note", path="Open", content="#private")
        assert (root / "Open.md").read_text() == "apple public"
        await call(user, "create_note", path="New", content="ordinary")
        await call(user, "edit_note", path="New", old_string="ordinary", new_string="revised")
        assert (root / "New.md").read_text() == "revised"
        (root / "Open.md").write_text("apple\n" * 21)
        result = await _search(user, "exact", query="apple", budget=1024)
        assert "truncated" not in result and result["hits"][0]["matching_lines"] == 21
        assert all(m["line"] <= 20 for m in result["hits"][0]["matches"])


@pytest.mark.asyncio
async def test_shared_index_and_diagnostics_follow_live_classifications(setup):
    work, _, data, start = setup
    data["features"]["semantic_search"] = True
    data["identities"]["user"]["privacy"] = {"excluded_tags": ["private"]}
    data["identities"]["user"]["access"]["work"][0]["allow"] += ["diagnostics", "reindex"]
    data["identities"]["local"] = {"token_env": "LOCAL", "access": {
        "work": [{"folder": "/", "allow": ["read", "diagnostics"]}]}}
    (work / "Hidden.md").write_text("ordinary")
    withheld = work / "Private.md"
    withheld.write_text("hello first #private")
    (work / "Broken.md").write_bytes(b"hello\xff")
    with start(provider=Provider()) as service:
        for runtime in service.runtimes.values():
            runtime.index.worker.join(30)
            assert runtime.index.gate.is_ready
        async with (Client(build_shared_server(service, "user")) as user,
                    Client(build_shared_server(service, "local")) as trusted):
            assert await call(user, "vault_index_status") == {"search": "ready", "vault": "work"}
            assert "files" in await call(trusted, "vault_index_status")
            await refuse(user, "vault_reindex", path="Private.md")
            for mode in ("exact", "hybrid", "semantic"):
                result = await call(user, "search", query="hello", mode=mode, vault="*")
                assert "Private.md" not in str(result) and "Broken.md" not in str(result)
                assert "partial" not in result
                actual = await call(trusted, "search", query="hello", mode=mode)
                assert "Private.md" in str(actual) and actual["partial"]
            previous = await call(user, "search", query="hello", vault="*")
            withheld.write_text("hello changed #private")
            assert await call(user, "vault_reindex") == {"accepted": True, "vault": "work"}
            assert previous == await call(user, "search", query="hello", vault="*")
            (work / "Folder" / "A.md").write_text("hello #private")
            fresh = await call(user, "search", query="hello", vault="*")
            assert "Folder/A.md" not in str(fresh) and "partial" not in fresh


@pytest.mark.asyncio
async def test_single_vault_privacy_preserves_split_ownership_and_hidden_maintenance(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    (root / "A.md").write_text("".join(f"# Part {i}\n\nBody.\n\n" for i in range(4)), newline="\n")
    hidden = root / "Hidden.md"
    hidden.write_text("#private\n[[A]]")
    async def check_outputs(user, split_id):
        status = await call(user, "get_note_split_status", split_id=split_id)
        assert "backup" not in status and "vault" not in status
        paths = [status["source_path"], *(item["filename"] for item in plan["children"])]
        assert len(paths) == status["child_count"] + 1
        for path in paths:
            result = await user.call_tool_mcp("get_note", {"path": path})
            assert not result.is_error and "Part" in result.content[0].text

    options = dict(enable_note_split_apply=True, note_split_grammar="basic-v1")
    async with single_vault(root, **options) as user:
        args = {"path": "A.md", "max_bytes": 14}
        plan = await call(user, "plan_note_split", **args)
        assert plan["applicable"] and "Hidden" not in str(plan)
        receipt = await call(user, "apply_note_split", **args, plan_id=plan["plan_id"],
                             expected_revision=plan["revision"])
        await check_outputs(user, receipt["split_id"])
    async with single_vault(root, **options) as user:
        await check_outputs(user, receipt["split_id"])
        await call(user, "undo_note_split", split_id=receipt["split_id"])
        await call(user, "finalize_note_split", split_id=receipt["split_id"])
        result = await call(user, "move_note", old_path="A", new_path="B")
        assert result["moved"] and "Hidden" not in str(result)
        assert hidden.read_text() == "#private\n[[B]]"


@pytest.mark.asyncio
@pytest.mark.parametrize("permanent", [False, True])
async def test_filtered_delete_retains_a_newly_private_revision(tmp_path, monkeypatch, permanent):
    from some_vault_some_mcp.core.split_storage import Storage

    root = tmp_path / "vault"
    root.mkdir()
    note = root / "A.md"
    note.write_bytes(b"public")
    enter = Storage.__enter__

    def retag(store):
        note.write_bytes(b"#private")
        return enter(store)

    async with single_vault(root) as user:
        monkeypatch.setattr(Storage, "__enter__", retag)
        await refuse(user, "delete_note", path="A", permanent=permanent)
        assert note.read_bytes() == b"#private"
        assert not (root / ".trash").exists()


@pytest.mark.asyncio
async def test_access_explain_reads_authorized_managed_split_outputs(setup):
    from some_vault_some_mcp.permissions.checks import _decision
    from some_vault_some_mcp.permissions.inspection import explain

    root, _, data, start = setup
    data["privacy"] = {"excluded_tags": ["private"]}
    (root / "Project.md").write_bytes(b"# One\n\nFirst.\n\n# Two\n\nSecond.\n")
    params = dict(path="Project.md", max_bytes=16)
    with start() as service:
        async with Client(build_shared_server(service, "user")) as user:
            plan = await call(user, "plan_note_split", **params)
            receipt = await call(user, "apply_note_split", **params, plan_id=plan["plan_id"],
                                 expected_revision=plan["revision"])
            status = await call(user, "get_note_split_status", split_id=receipt["split_id"])
            assert "backup" not in status
            paths = [status["source_path"], *(item["filename"] for item in plan["children"])]
            assert len(paths) == status["child_count"] + 1
            for path in paths:
                report = explain(service.policy, "user", "work", path)
                assert report["privacy"] == "visible" and "read" in report["actions"]
                checked, reason = _decision(service.policy, "user", "work", path, 4096)
                assert reason is None and checked["actions"] == report["actions"]
                assert checked["privacy"] == "visible"
