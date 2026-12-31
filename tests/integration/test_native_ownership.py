"""Native subprocess checks for vault ownership, crash boundaries and upgrade refusal."""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest
from fastmcp import Client

from some_vault_some_mcp import cli
from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.core.note_source import revision
from some_vault_some_mcp.core.note_split import build_plan
from some_vault_some_mcp.vault.ownership import RootLock
from some_vault_some_mcp.core.split_storage import ROOT, Storage, identity
from some_vault_some_mcp.core.split_transaction import _encode, recover_note_splits
from some_vault_some_mcp.server import build_server


ORIGINAL = b"# Alpha\n\nFirst.\n\n# Beta\n\nSecond.\n"
BLOCKED = 29
INTERRUPTED = 41


@pytest.fixture
def vault(tmp_path):
    home = tmp_path.resolve()
    root = home / "vault"
    root.mkdir()
    (root / "Crash.md").write_bytes(ORIGINAL)
    (root / "Probe.md").write_bytes(b"probe")
    policy = {
        "index_root": str(home / "state"),
        "features": {"semantic_search": False},
        "vaults": {"work": {"path": str(root)}},
        "identities": {"user": {"token_env": "NATIVE_TEST_TOKEN", "access": {
            "work": [{"folder": "/", "allow": ["read"]}],
        }}},
    }
    (home / "policy.json").write_text(json.dumps(policy), encoding="utf-8")
    return root


def _child(root, mode, action):
    env = {key: value for key, value in os.environ.items()
           if key != "LANCE_DB_PATH" and not key.startswith(("VAULT_", "MCP_", "some_vault_some_mcp_"))}
    home = root.parent
    env["VAULT_LOCK_DIR"] = str(home / "locks")
    if mode == "shared":
        env.update(VAULT_CONFIG=str(home / "policy.json"), VAULT_IDENTITY="user")
    else:
        env.update(VAULT_PATH=str(root), VAULT_ENABLE_NOTE_SPLIT_APPLY="true",
                   VAULT_NOTE_SPLIT_GRAMMAR="basic-v1", LANCE_DB_PATH=str(home / "index.lance"))
    return [sys.executable, str(Path(__file__).resolve()), mode, action], env


def _run(root, mode, action="probe", *, expect=0):
    command, env = _child(root, mode, action)
    process = subprocess.run(command, env=env, capture_output=True, text=True, timeout=45)
    assert process.returncode == expect, (mode, action, process.stdout, process.stderr)


def test_native_process_ownership(vault):
    for holder, admitted, denied in (
        ("single_vault", ("single_vault",), ("shared",)),
        ("shared", (), ("single_vault", "shared")),
    ):
        command, env = _child(vault, holder, "hold")
        ready = vault.parent / "ready"
        with (vault.parent / "holder.log").open("w+", encoding="utf-8") as log:
            process = subprocess.Popen(command, env=env, stdout=log, stderr=log)
            try:
                deadline = time.monotonic() + 30
                while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                log.seek(0)
                assert ready.is_file() and process.poll() is None, log.read()
                for mode in admitted:
                    _run(vault, mode)
                for mode in denied:
                    _run(vault, mode, expect=BLOCKED)
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=10)
                ready.unlink(missing_ok=True)
        _run(vault, "shared" if holder == "single_vault" else "single_vault")


def _snapshot(root):
    return {path.relative_to(root).as_posix(): (path.stat().st_ino, path.stat().st_nlink, path.read_bytes())
            for path in root.rglob("*") if path.is_file()}


@pytest.mark.parametrize("point", ["child-published", "owner-cleared"])
def test_native_split_crash_transitions(vault, point):
    source = vault / "Crash.md"
    original_inode = source.stat().st_ino
    plan = build_plan(VaultMcpConfig(vault_path=str(vault)), source.name, 19)
    _run(vault, "single_vault", point, expect=INTERRUPTED)

    journals = vault / ROOT
    entry, = journals.iterdir() if point == "child-published" else journals.glob(".done-*")
    record = vault.parent / "locks" / RootLock.key(vault)
    if point == "child-published":
        assert json.loads(record.read_bytes())["ids"] == [entry.name]
        assert source.read_bytes() == ORIGINAL and source.stat().st_ino == original_inode
        child = next(iter(plan.children))
        assert (vault / child).samefile(entry / "o1")
    else:
        assert record.read_bytes() == b""
        assert source.read_bytes() == plan.hub and source.stat().st_ino != original_inode
        assert not list((journals / entry.name[6:]).iterdir())

    before = _snapshot(vault)
    _run(vault, "single_vault", expect=BLOCKED)  # Navigation cannot adopt pending work.
    assert _snapshot(vault) == before
    for _ in range(2):
        _run(vault, "single_vault", "recover")
        assert not list(journals.iterdir()) and record.read_bytes() == b""
        expected = {"Probe.md": b"probe", source.name: ORIGINAL}
        if point == "owner-cleared":
            expected.update({source.name: plan.hub, **plan.children})
        contents = _snapshot(vault)
        assert all(links == 1 for _, links, _ in contents.values())
        assert {name: data for name, (_, _, data) in contents.items()} == expected
        if point == "child-published":
            assert source.stat().st_ino == original_inode


def test_native_unbound_journal_preserved(vault, monkeypatch):
    monkeypatch.setenv("VAULT_LOCK_DIR", str(vault.parent / "locks"))
    config = VaultMcpConfig(vault_path=str(vault))
    plan = build_plan(config, "Crash.md", 19)
    split_id = "1" * 32
    folder = f"{ROOT}/{split_id}"
    files = {}
    with Storage(vault) as store:
        store.mkdir(ROOT)
        store.mkdir(folder)
        source = store.stat(plan.path)
        outputs = {f"o{i}": raw for i, raw in enumerate([plan.hub, *plan.children.values()])}
        for slot, raw in {"backup": ORIGINAL, **outputs}.items():
            store.create(f"{folder}/{slot}", raw)
            files[slot] = dict(inode=identity(store.stat(f"{folder}/{slot}")), hash=revision(raw), size=len(raw))
        for i, path in enumerate(plan.children, 1):
            store.publish(f"{folder}/o{i}", path)
        store.move(plan.path, f"{folder}/original")
        files["original"] = dict(inode=identity(source), hash=plan.revision, size=len(ORIGINAL))
        # Renderer-v2 record fields used at f93be86, before storage witness and owner ID tracking.
        journal = dict(version=2, id=split_id, state="SOURCE_MOVED", seq=15,
                       paths=[plan.path, *plan.children], files=files, count=len(plan.children),
                       pending=None, creating=None,
                       plan=plan.plan_id, manifest=plan.manifest, target=19, dirs=dict(store.directories),
                       source=files["original"], metadata=[source.st_uid, source.st_gid, source.st_mode],
                       xattrs={}, owner=None)
        store.create(f"{folder}/journal.json", _encode(journal))

    before = _snapshot(vault)
    assert plan.path not in before
    for _ in range(2):
        recover_note_splits(config)
        _run(vault, "single_vault", "recover", expect=BLOCKED)
        _run(vault, "shared", expect=BLOCKED)
        assert _snapshot(vault) == before


async def _exercise(app, action):
    async with Client(app) as client:
        if action in ("probe", "hold", "recover"):
            result = await client.call_tool_mcp("get_note", {"path": "Probe.md"})
            if result.is_error:
                raise SystemExit(BLOCKED)
            assert "probe" in result.content[0].text
            if action == "hold":
                (Path(os.environ["VAULT_LOCK_DIR"]).parent / "ready").touch()
                await asyncio.sleep(180)
            return

        async def call(tool, **params):
            result = await client.call_tool_mcp(tool, params)
            assert not result.is_error, result.content
            return json.loads(result.content[0].text)

        args = dict(path="Crash.md", max_bytes=19)
        plan = await call("plan_note_split", **args)
        receipt = await call("apply_note_split", **args, plan_id=plan["plan_id"],
                             expected_revision=plan["revision"])
        if action == "owner-cleared":
            await call("finalize_note_split", split_id=receipt["split_id"])
        raise AssertionError("Expected injected process loss")


def _worker(mode, action):
    if action == "child-published":
        publish = Storage.publish

        def interruption(self, stage, path):
            publish(self, stage, path)
            os._exit(INTERRUPTED)

        Storage.publish = interruption
    if action == "owner-cleared":
        finish = RootLock.finish

        def interruption(self, key):
            finish(self, key)
            os._exit(INTERRUPTED)

        RootLock.finish = interruption

    def transport(_config, app):
        asyncio.run(_exercise(app, action))

    cli._run_transport = transport
    cli._serve_single_vault = lambda args, config: transport(config, build_server(
        config, None, navigation_only=args.navigation_only))
    sys.argv = [sys.argv[0], "serve", "--transport", "stdio"]
    if action in ("probe", "hold"):
        sys.argv.append("--navigation-only")
    try:
        cli.main()
    except ValueError as error:
        if "Inspect original storage" not in str(error) and "requires writable recovery" not in str(error):
            raise
        raise SystemExit(BLOCKED) from None
    except SystemExit as error:
        if mode == "single_vault" and str(error.code).startswith("Vault unavailable:"):
            raise SystemExit(BLOCKED) from None
        raise


if __name__ == "__main__":
    _worker(*sys.argv[1:])
