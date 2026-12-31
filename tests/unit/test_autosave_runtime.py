import asyncio
import builtins
import json
import logging
import sys
import threading
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
import yaml
from fastmcp import Client

from some_vault_some_mcp import cli
from some_vault_some_mcp.transactions import recovery
from some_vault_some_mcp.config import VaultMcpConfig, load_config
from some_vault_some_mcp.vault.ownership import RootLock
from some_vault_some_mcp.server import build_server
from some_vault_some_mcp.permissions.config import load_shared
from some_vault_some_mcp.vault.runtime import Runtime, Service
from some_vault_some_mcp.mcp.server import build_shared_server


ENABLE_ENV = "VAULT_GIT_AUTO_COMMIT"
INTERVAL_ENV = "VAULT_GIT_AUTO_COMMIT_INTERVAL_SECONDS"
TIMER_OVERFLOW = int(threading.TIMEOUT_MAX) + 1


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for name in (
        "VAULT_CONFIG", "VAULT_PATH", "LANCE_DB_PATH", "VAULT_API_KEY", "VAULT_ALLOW_UNAUTH_SSE",
        "VAULT_EXCLUDED_TAGS", "VAULT_ENABLE_NOTE_EDITING", "VAULT_ENABLE_NOTE_SPLIT_APPLY",
        "VAULT_NOTE_SPLIT_GRAMMAR", "VAULT_MCP_OVERRIDES", "some_vault_some_mcp_OVERRIDES",
        ENABLE_ENV, INTERVAL_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VAULT_LOCK_DIR", str(tmp_path / "locks"))


@pytest.fixture
def shared_settings(tmp_path):
    work, personal = tmp_path / "work", tmp_path / "personal"
    work.mkdir()
    personal.mkdir()
    data = {
        "index_root": str(tmp_path / "index"),
        "features": {"semantic_search": False},
        "vaults": {"work": {"path": str(work)}, "personal": {"path": str(personal)}},
        "identities": {"tester": {"token_env": "TESTER_TOKEN"}},
    }
    return data, tmp_path / "policy.yaml"


def configured(settings):
    data, path = settings
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return load_shared(str(path))


@pytest.fixture
def worker_events(monkeypatch, request):
    events = []
    failure = getattr(request, "param", None)

    class Worker:
        def __init__(self, config, *, state_dir=None, verify_root=None, private_paths=()):
            self.config = config
            self.state_dir = state_dir
            self.verify_root = verify_root
            self.private_paths = set(private_paths)
            events.append(("create", config.shared_vault))
            if failure == "create":
                raise RuntimeError("worker construction failed")

        def start(self):
            self.verify_root()
            events.append(("start", self.config.shared_vault))
            if failure == "start":
                raise RuntimeError("worker startup failed")

        def stop(self):
            self.verify_root()
            events.append(("stop", self.config.shared_vault))

    module = ModuleType("some_vault_some_mcp.vault.autosave")
    module.AutosaveWorker = Worker
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return events


def test_single_vault_defaults_and_explicit_environment(monkeypatch):
    config = load_config()
    assert config.git_auto_commit_enabled is False
    assert config.git_auto_commit_interval_seconds == 300

    monkeypatch.setenv(ENABLE_ENV, " TRUE ")
    monkeypatch.setenv(INTERVAL_ENV, "17")
    config = load_config()
    assert config.git_auto_commit_enabled is True
    assert config.git_auto_commit_interval_seconds == 17


@pytest.mark.parametrize("name, value, error", [
    (ENABLE_ENV, "yes", ENABLE_ENV),
    (ENABLE_ENV, "1", ENABLE_ENV),
    (ENABLE_ENV, "", ENABLE_ENV),
    (INTERVAL_ENV, "1.5", INTERVAL_ENV),
    (INTERVAL_ENV, "-1", INTERVAL_ENV),
    (INTERVAL_ENV, "0", "interval_seconds"),
    (INTERVAL_ENV, str(TIMER_OVERFLOW), "interval_seconds"),
])
def test_single_vault_rejects_invalid_environment(monkeypatch, name, value, error):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=error):
        load_config()


@pytest.mark.parametrize("key, value", [
    ("enabled", 1),
    ("enabled", "true"),
    ("interval_seconds", False),
    ("interval_seconds", "10"),
    ("interval_seconds", 10.5),
    ("interval_seconds", None),
    ("interval_seconds", 0),
    ("interval_seconds", -1),
    ("interval_seconds", TIMER_OVERFLOW),
])
def test_config_and_policy_reject_invalid_values(shared_settings, key, value):
    with pytest.raises(ValueError, match=rf"git_auto_commit\.{key}"):
        VaultMcpConfig(**{f"git_auto_commit_{key}": value})

    data, _ = shared_settings
    data["vaults"]["work"]["git_auto_commit"] = {key: value}
    with pytest.raises(ValueError, match=rf"git_auto_commit\.{key}"):
        configured(shared_settings)


@pytest.mark.parametrize("name", [ENABLE_ENV, INTERVAL_ENV])
def test_shared_policy_rejects_single_vault_environment(monkeypatch, shared_settings, name):
    monkeypatch.setenv(name, "")
    with pytest.raises(ValueError, match=name):
        configured(shared_settings)


def test_shared_policy_rejects_unknown_autosave_keys(shared_settings):
    data, _ = shared_settings
    data["vaults"]["work"]["git_auto_commit"] = {"enabled": True, "extra": False}
    with pytest.raises(ValueError, match="git_auto_commit contains unknown settings"):
        configured(shared_settings)


@pytest.mark.parametrize("navigation_only", [False, True])
def test_shared_autosave_waits_for_recovery_and_stops_before_lock_release(
    monkeypatch, shared_settings, worker_events, tmp_path, navigation_only
):
    data, policy_file = shared_settings
    data["vaults"]["work"]["git_auto_commit"] = {"enabled": True, "interval_seconds": 42}
    override = tmp_path / "overrides.yaml"
    override.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("VAULT_MCP_OVERRIDES", str(override))
    policy = configured(shared_settings)

    recover_shared = recovery.recover_shared

    def recover(config, state_dir, vault):
        recover_shared(config, state_dir, vault)
        worker_events.append(("recovered", vault))

    monkeypatch.setattr(recovery, "recover_shared", recover)
    with Service(policy, VaultMcpConfig(), navigation_only=navigation_only) as service:
        work, personal = (service.runtimes[name] for name in ("work", "personal"))
        assert work.ready and personal.ready
        assert work.config.git_auto_commit_enabled is True
        assert work.config.git_auto_commit_interval_seconds == 42
        assert personal.config.git_auto_commit_enabled is False
        assert personal.config.git_auto_commit_interval_seconds == 300
        assert personal.autosave is None
        assert work.index.worker is None
        lock = work.lock
        if navigation_only:
            assert work.autosave is None
            assert not worker_events
        else:
            work.start_autosave()
            assert work.autosave.config is work.config
            assert work.autosave.state_dir == work.state_dir
            assert work.autosave.private_paths == {
                work.config.db_path, policy.index_root, str(policy_file), str(override),
            }
            assert [event for event, vault in worker_events if vault == "work"] == [
                "recovered", "create", "start",
            ]
    assert lock.file.closed
    if not navigation_only:
        assert worker_events[-1] == ("stop", "work")
        assert work.autosave is None


async def mcp_surface(server):
    async with Client(server) as client:
        return (
            {tool.name for tool in await client.list_tools()},
            {resource.uri for resource in await client.list_resources()},
            {template.uri_template for template in await client.list_resource_templates()},
        )


def test_single_vault_transport_cleans_up_on_failure_without_changing_mcp_surface(
    monkeypatch, tmp_path, worker_events
):
    root = tmp_path / "vault"
    root.mkdir()
    overrides = [tmp_path / "override.yaml", tmp_path / "legacy.yaml"]
    for name, path in zip(("VAULT_MCP_OVERRIDES", "some_vault_some_mcp_OVERRIDES"), overrides):
        monkeypatch.setenv(name, str(path))
    lock = RootLock(root, shared=False)
    try:
        config = VaultMcpConfig(vault_path=str(root), db_path=str(tmp_path / "index"))
        config.active.lock = lock
        disabled = build_server(config, None)
        try:
            expected = asyncio.run(mcp_surface(disabled))
        finally:
            disabled._local_runtime.close()

        config = replace(config, git_auto_commit_enabled=True)
        config.active.lock = lock
        server = build_server(config, None)
        runtime = server._local_runtime

        def fail_transport(_config, mcp):
            assert mcp is server
            assert runtime.autosave.private_paths == {config.db_path, *map(str, overrides)}
            assert runtime.autosave.state_dir is None
            assert worker_events == [("create", None), ("start", None)]
            assert asyncio.run(mcp_surface(mcp)) == expected
            raise RuntimeError("transport failed")

        monkeypatch.setattr(cli, "_run_transport", fail_transport)
        with pytest.raises(RuntimeError, match="transport failed"):
            cli._run_single_vault_transport(config, server)

        assert runtime.closed
        assert runtime.autosave is None
        assert worker_events[-1] == ("stop", None)
    finally:
        lock.close()


@pytest.mark.parametrize("enabled, navigation_only, reason", [
    (False, False, "not-enabled"),
    (True, True, "navigation-only"),
])
def test_inactive_autosave_reports_reason_without_import(
    monkeypatch, tmp_path, caplog, enabled, navigation_only, reason
):
    original_import = builtins.__import__

    def checked_import(name, *args, **kwargs):
        if name.split(".")[-1] == "autosave":
            pytest.fail("Inactive runtime imported the autosave worker")
        return original_import(name, *args, **kwargs)

    runtime = Runtime(
        None, "local", VaultMcpConfig(vault_path=str(tmp_path), git_auto_commit_enabled=enabled),
        None, navigation_only,
    )
    try:
        with monkeypatch.context() as patch, caplog.at_level(logging.INFO):
            patch.setattr(builtins, "__import__", checked_import)
            runtime.start_autosave()
        assert runtime.autosave is None
        assert f"Git autosave vault=local state=disabled reason={reason}" in caplog.messages
    finally:
        runtime.close()


async def read_live_note(server):
    async with Client(server) as client:
        result = await client.call_tool_mcp("get_note", {"path": "Live.md"})
        assert not result.is_error, result.content
        assert json.loads(result.content[0].text)["content"] == "Still serving."


@pytest.mark.parametrize("worker_events, stages", [
    ("create", ["create"]),
    ("start", ["create", "start", "stop"]),
], indirect=["worker_events"])
def test_shared_startup_failure_leaves_vault_serving_and_releases_lock(
    shared_settings, worker_events, stages, caplog
):
    data, _ = shared_settings
    data["default_vault"] = "work"
    data["vaults"]["work"]["git_auto_commit"] = {"enabled": True}
    data["identities"]["tester"]["access"] = {"work": [{"folder": "/", "allow": ["read"]}]}
    (Path(data["vaults"]["work"]["path"]) / "Live.md").write_text("Still serving.", encoding="utf-8")

    with Service(configured(shared_settings), VaultMcpConfig()) as service:
        runtime = service.runtimes["work"]
        lock = runtime.lock
        assert runtime.ready
        assert runtime.autosave is None
        asyncio.run(read_live_note(build_shared_server(service, "tester")))

    assert runtime.closed and lock.file.closed
    assert worker_events == [(stage, "work") for stage in stages]
    assert "Git autosave vault=work state=paused/error reason=start-failed" in caplog.messages


@pytest.mark.parametrize("worker_events, stages", [
    ("create", ["create"]),
    ("start", ["create", "start", "stop"]),
], indirect=["worker_events"])
def test_single_startup_failure_leaves_transport_serving_and_releases_lock(
    monkeypatch, tmp_path, worker_events, stages, caplog
):
    root = tmp_path / "vault"
    root.mkdir()
    (root / "Live.md").write_text("Still serving.", encoding="utf-8")
    monkeypatch.setenv("VAULT_PATH", str(root))
    monkeypatch.setenv("LANCE_DB_PATH", str(tmp_path / "index"))
    monkeypatch.setenv(ENABLE_ENV, "true")
    served = []

    def serve_without_index(_args, config):
        cli._run_single_vault_transport(config, build_server(config, None))

    def transport(config, server):
        runtime = server._local_runtime
        assert runtime.ready and runtime.autosave is None
        assert config.active.lock.verify()
        asyncio.run(read_live_note(server))
        served.append(runtime)

    monkeypatch.setattr(cli, "_serve_single_vault", serve_without_index)
    monkeypatch.setattr(cli, "_run_transport", transport)
    cli.serve(SimpleNamespace(transport="stdio", host=None, port=None, navigation_only=False, reindex_force=False))

    runtime, = served
    assert runtime.closed and runtime.config.active.lock.file.closed
    assert worker_events == [(stage, None) for stage in stages]
    assert "Git autosave vault=local state=paused/error reason=start-failed" in caplog.messages
