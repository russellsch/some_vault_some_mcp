"""Use the same synthetic policy for operator checks and live MCP calls."""

import json
import sys

import pytest
import yaml
from fastmcp import Client

from some_vault_some_mcp import cli
from some_vault_some_mcp.shared_server import build_shared_server
from tests.integration.test_paged_reads import check_size
from tests.integration.test_shared_server import call, setup
from tests.integration.test_tag_server import refuse


@pytest.fixture
def check_access(tmp_path, monkeypatch, capsys, operator_env):
    monkeypatch.setenv("VAULT_CONFIG", str(tmp_path / "config.yml"))

    def check(identity, vault, path, *actions, privacy=None):
        expect = {"actions": sorted(actions)}
        if privacy:
            expect["privacy"] = privacy
        monkeypatch.setattr(sys, "argv", ["mcp", "access", "explain", "--identity", identity,
                                         "--vault", vault, "--path", path])
        cli.main()
        report = json.loads(capsys.readouterr().out)
        assert {key: report[key] for key in expect} == expect

        case = dict(name="path", identity=identity, vault=vault, path=path, expect=expect)
        suite = tmp_path / "permissions.yaml"
        suite.write_text(yaml.safe_dump({"tests": [case]}))
        monkeypatch.setattr(sys, "argv", ["mcp", "access", "test", str(suite)])
        with pytest.raises(SystemExit) as status:
            cli.main()
        result = capsys.readouterr()
        assert status.value.code == 0 and result.out.split()[:2] == ["PASS", "path"], result

    return check


@pytest.mark.parametrize("editing,grants", [(False, ["read", "edit"]), (True, ["read"])],
                         ids=["disabled-editing", "read-only"])
async def test_edit_requires_feature_and_grant(setup, check_access, editing, grants):
    work, _, data, start = setup
    data["features"]["editing"] = editing
    del data["vaults"]["other"]
    data["identities"] = {"user": dict(token_env="USER_TOKEN", access={"work": [{"folder": "/", "allow": grants}]})}
    with start() as service:
        check_access("user", "work", "Inbox.md", "discover", *grants)
        async with Client(build_shared_server(service, "user")) as client:
            assert not {"edit_note", "patch_note"} & {t.name for t in await client.list_tools()}
            assert (await call(client, "get_note", path="Inbox"))["content"] == "prior"
            await refuse(client, "edit_note", path="Inbox", old_string="prior", new_string="changed")
            assert (work / "Inbox.md").read_bytes() == b"prior"


async def test_blind_append(setup, check_access):
    work, _, _, start = setup
    with start() as service:
        check_access("bot", "work", "Inbox.md", "append")
        async with Client(build_shared_server(service, "bot")) as client:
            denied = await client.call_tool_mcp("get_note", {"path": "Inbox"})
            assert denied.is_error and "prior" not in denied.model_dump_json()
            receipt = await client.call_tool_mcp("append_to_note", {"path": "Inbox", "content": "new"})
            assert not receipt.is_error and "prior" not in receipt.model_dump_json()
            check_size(receipt, service.config.max_read_response_bytes)
            assert len(receipt.content) == 1 and receipt.structured_content is None
            assert json.loads(receipt.content[0].text) == {"appended": True, "vault": "work"}
            assert (work / "Inbox.md").read_bytes() == b"prior\nnew"


async def test_discover_without_metadata(setup, check_access):
    work, _, data, start = setup
    (work / "Visible.md").write_text("readable #confidential")
    data["identities"]["user"]["access"]["work"] = [
        {"note": "Name.md", "allow": ["discover"]}, {"note": "Visible.md", "allow": ["read"]}]
    with start() as service:
        check_access("user", "work", "Name.md", "discover")
        async with Client(build_shared_server(service, "user")) as client:
            rows = (await call(client, "list_files"))["files"]
            assert [f for f in rows if f["path"] == "Name.md"] == [{"path": "Name.md", "type": "markdown"}]
            filtered = await call(client, "list_files", tags=["confidential"])
            assert [f["path"] for f in filtered["files"]] == ["Visible.md"]
            error = await refuse(client, "get_note", path="Name")
            assert json.loads(error)["code"] == "NOT_FOUND" and "confidential" not in error


async def test_soft_delete_only(setup, check_access):
    work, _, data, start = setup
    data["identities"]["user"]["access"]["work"] = [{"folder": "/", "allow": ["read", "delete_soft"]}]
    with start() as service:
        check_access("user", "work", "Inbox.md", "discover", "read", "delete_soft")
        async with Client(build_shared_server(service, "user")) as client:
            error = await refuse(client, "delete_note", path="Inbox", permanent=True)
            assert json.loads(error)["code"] == "NOT_FOUND"
            assert (work / "Inbox.md").read_bytes() == b"prior"
            await call(client, "delete_note", path="Inbox")
            assert not (work / "Inbox.md").exists()
            assert (work / ".trash/Inbox.md").read_bytes() == b"prior"


async def test_identity_privacy(setup, check_access):
    work, _, data, start = setup
    (work / "Inbox.md").write_text("sensitive #private")
    for identity in ("user", "bot"):
        data["identities"][identity]["access"] = {"work": [{"folder": "/", "allow": ["read"]}]}
    data["identities"]["user"]["privacy"] = {"excluded_tags": ["private"]}
    with start() as service:
        check_access("user", "work", "Inbox.md", privacy="excluded")
        check_access("bot", "work", "Inbox.md", "discover", "read")
        async with (Client(build_shared_server(service, "user")) as restricted,
                    Client(build_shared_server(service, "bot")) as allowed):
            assert "Inbox.md" not in str(await call(restricted, "list_files"))
            assert (await call(restricted, "get_note", path="Name"))["content"] == "name only #confidential"
            error = await refuse(restricted, "get_note", path="Inbox")
            assert json.loads(error)["code"] == "NOT_FOUND"
            assert error == await refuse(restricted, "get_note", path="missing")
            assert "Inbox.md" in str(await call(allowed, "list_files"))
            assert (await call(allowed, "get_note", path="Inbox"))["content"] == "sensitive #private"


async def test_explicit_vault_rechecks_edit(setup, check_access):
    work, other, data, start = setup
    data["identities"]["user"]["access"]["work"] = [{"folder": "/", "allow": ["read", "edit"]}]
    (work / "A.md").write_text("hello work")
    with start() as service:
        check_access("user", "work", "A.md", "discover", "read", "edit")
        check_access("user", "other", "A.md", "discover", "read")
        async with Client(build_shared_server(service, "user")) as client:
            args = dict(path="A.md", old_string="hello", new_string="updated")
            await call(client, "edit_note", vault="work", **args)
            assert (work / "A.md").read_text() == "updated work"
            assert (await call(client, "get_note", vault="other", path="A.md"))["content"] == "hello other"
            assert json.loads(await refuse(client, "edit_note", vault="other", **args))["code"] == "NOT_FOUND"
            assert (other / "A.md").read_bytes() == b"hello other"


@pytest.mark.parametrize("code", ["VAULT_REQUIRED", "VAULT_NOT_AVAILABLE"])
async def test_no_safe_default(setup, check_access, code):
    work, _, data, start = setup
    (work / "A.md").write_text("hello work")
    if code == "VAULT_REQUIRED":
        del data["default_vault"]
        data["identities"]["user"]["access"]["work"] = [{"folder": "/", "allow": ["read"]}]
    else:
        del data["identities"]["user"]["access"]["work"]
    with start() as service:
        check_access("user", "other", "A.md", "discover", "read")
        if code == "VAULT_REQUIRED":
            check_access("user", "work", "A.md", "discover", "read")
        else:
            check_access("user", "work", "A.md")
        async with Client(build_shared_server(service, "user")) as client:
            assert (await call(client, "get_note", path="A.md", vault="other"))["content"] == "hello other"
            error = await refuse(client, "get_note", path="A.md")
            assert json.loads(error)["code"] == code and "hello" not in error
