"""Cursor scope and inventory changes through real list_files requests."""

import json
import shutil
from contextlib import closing

import pytest
from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.server import build_server
from some_vault_some_mcp.shared_server import Gateway, build_shared_server
from tests.integration.test_shared_server import call, setup
from tests.integration.test_tag_server import refuse, single_vault


async def first_page(client, **args):
    page = await call(client, "list_files", limit=1, **args)
    assert [f["path"] for f in page["files"]] == ["A.md"]
    assert page["next_cursor"]
    return page["next_cursor"]


async def last_page(client, token, **args):
    page = await call(client, "list_files", limit=1, cursor=token, **args)
    assert [f["path"] for f in page["files"]] == ["B.md"]
    assert page["next_cursor"] is None


async def invalid(client, token, **args):
    error = await refuse(client, "list_files", limit=1, cursor=token, **args)
    assert json.loads(error)["code"] == "INVALID_CURSOR"


async def test_shared_cursor_scope_and_replacement(setup, tmp_path):
    _, root, data, start = setup
    (root / "B.md").write_text("body")
    # Match both inventories so the query digest alone cannot enforce vault isolation.
    data["vaults"]["work"]["path"] = str(shutil.copytree(root, tmp_path / "copy"))
    with start() as service:
        server = build_shared_server(service, "user")
        async with Client(server) as client, Client(build_shared_server(service, "viewer")) as viewer:
            token = await first_page(client, vault="other")
            await last_page(client, token, vault="other")
            await invalid(viewer, token, vault="other")
            await invalid(client, token, vault="work")
            error = await refuse(client, "get_note", path="A.md", vault="other", cursor=token)
            assert json.loads(error)["code"] == "INVALID_CURSOR"

            prior = root.rename(tmp_path / "prior")
            shutil.copytree(prior, root)
            await refuse(client, "list_files", vault="other")
            await first_page(client, vault="other")
        async with Client(server) as fresh:
            await first_page(fresh, vault="other")
            await invalid(fresh, token, vault="other")


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("change", ["filter", "delete", "retag"])
async def test_cursor_binds_query_and_visible_paths(setup, shared, change):
    _, root, data, start = setup
    for name in ("A.md", "B.md"):
        (root / name).write_text("#one #two")
    # Keep the offset valid even after B disappears from the visible inventory.
    (root / "C.md").write_text("#other")
    data["identities"]["viewer"]["privacy"] = {"excluded_tags": ["private"]}

    async def check(client):
        token = await first_page(client, tags=["one"])
        await last_page(client, token, tags=["one"])
        if change == "filter":
            other = await first_page(client, tags=["two"])
            await last_page(client, other, tags=["two"])
            await invalid(client, token, tags=["two"])
        else:
            if change == "delete":
                (root / "B.md").unlink()
            else:
                (root / "B.md").write_text("#one #two #private")
            await invalid(client, token, tags=["one"])

    if shared:
        with start() as service:
            async with Client(build_shared_server(service, "viewer")) as client:
                await check(client)
    else:
        async with single_vault(root) as client:
            await check(client)


@pytest.mark.parametrize("filtered", [False, True])
async def test_local_cursor_after_restart(tmp_path, filtered):
    root = tmp_path / "vault"
    root.mkdir()
    for name in ("A.md", "B.md"):
        (root / name).write_text("body")
    config = VaultMcpConfig(vault_path=str(root), db_path=str(tmp_path / "db"),
                            excluded_tags=frozenset({"private"}) if filtered else frozenset())
    original = build_server(config, None)
    with closing(original._local_runtime):
        async with Client(original) as client:
            token = await first_page(client)
    restarted = build_server(config, None)
    with closing(restarted._local_runtime):
        async with Client(restarted) as client:
            if filtered:
                await invalid(client, token)
            else:
                await last_page(client, token)


def test_oldest_cursor_evicted_only_after_capacity(setup):
    _, _, _, start = setup
    with start() as service:
        gateway = Gateway(service, "user", {})
        scope = ("list_files", "work", service.runtimes["work"].activation)
        tokens = [gateway.save(scope, i) for i in range(4095)]
        assert gateway.restore(scope, tokens[0]) == 0
        # A note reader would also reject a listing cursor's format after decoding.
        with pytest.raises(ValueError, match="INVALID_CURSOR"):
            gateway.restore(("get_note", *scope[1:]), tokens[0])
        gateway.save(scope, 4095)
        assert gateway.restore(scope, tokens[0]) == 0
        newest = gateway.save(scope, 4096)
        assert len(gateway.cursors) == 4096
        with pytest.raises(ValueError, match="INVALID_CURSOR"):
            gateway.restore(scope, tokens[0])
        assert gateway.restore(scope, tokens[1]) == 1
        assert gateway.restore(scope, newest) == 4096
