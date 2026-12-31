"""Opt in with python tests/cross_version_recovery.py OLD_VENV_PYTHON NEW_VENV_PYTHON."""

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

SOURCE = b"# Heading\n\nBody.\n\n# Section\n\nNext.\n"
CRASH = 73


def snapshot(root):
    result = {}
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        if relative.parts[0] == ".git":
            continue
        info = path.stat()
        result[str(relative)] = (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
                                 info.st_nlink, info.st_mtime_ns, path.read_bytes() if path.is_file() else None)
    return result


def exercise(writer, reader, case):
    with TemporaryDirectory() as folder:
        home = Path(folder)
        root = home / "work"
        root.mkdir()
        claim = root.stat()

        def run(python, stage, expected=0):
            env = dict(PATH=os.environ["PATH"], HOME=folder, GIT_CONFIG_NOSYSTEM="1",
                       VAULT_LOCK_DIR=str(home / "locks"), TMPDIR=folder, TMP=folder, TEMP=folder)
            if os.name == "nt":
                env.update(USERPROFILE=folder, SystemRoot=os.environ["SystemRoot"])
            result = subprocess.run([python, "-I", __file__, "--child", case, stage],
                                    env=env, cwd=home, timeout=90)
            assert result.returncode == expected, (python, case, stage, result.returncode)

        run(writer, "prepare", 0 if case == "split" else CRASH)
        if case == "before":
            evidence = snapshot(root)
            run(reader, "readonly")
            assert snapshot(root) == evidence
        if case == "after":
            copy = home / "copy"
            shutil.copytree(root, copy)
            evidence = snapshot(copy)
            run(reader, "copy")
            assert snapshot(copy) == evidence
        for stage in ("first", "second"):
            run(reader, stage)
            assert os.path.samestat(claim, root.stat())
            current = snapshot(root), snapshot(home / "state")
            if stage == "first":
                recovered = current
            else:
                assert recovered == current
        if case == "split":
            run(reader, "undo")
        print(f"passed {writer} -> {reader} ({case})", flush=True)


async def child(case, stage):
    from copy import copy
    from fastmcp import Client
    from some_vault_some_mcp.config import VaultMcpConfig
    from some_vault_some_mcp.core.split_storage import ROOT, Storage
    from importlib.util import find_spec
    if find_spec("some_vault_some_mcp.shared_runtime"):
        from some_vault_some_mcp.shared_runtime import Service
        from some_vault_some_mcp.shared_server import build_shared_server
        from some_vault_some_mcp.shared_policy import load_shared
        from some_vault_some_mcp.core.autosave import AutosaveWorker, REF
    else:
        from some_vault_some_mcp.vault.runtime import Service
        from some_vault_some_mcp.mcp.server import build_shared_server
        from some_vault_some_mcp.permissions.config import load_shared
        from some_vault_some_mcp.vault.autosave import AutosaveWorker, REF

    home = Path.cwd()
    assert home == Path.home() and os.environ["VAULT_LOCK_DIR"] == str(home / "locks")
    root = home / ("copy" if stage == "copy" else "work")
    journal = root / ROOT
    source = root / "A.md"
    ref = root / "Ref.md"

    def git(*args):
        return subprocess.check_output(["git", "-C", root, *args]).strip()

    async def call(client, name, **args):
        reply = await client.call_tool_mcp(name, args)
        assert not reply.is_error, reply.content
        return json.loads(reply.content[0].text)

    if stage == "prepare":
        git("init", "-q", "-b", "main")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.invalid")
        source.write_bytes(SOURCE if case == "split" else b"[[A|self]]")
        source.chmod(0o640)
        ref.write_bytes(b"unrelated" if case == "split" else b"[[A#anchor]]")
        git("add", "Ref.md")
        git("commit", "-qm", "initial")
        (home / "index").write_bytes((root / ".git/index").read_bytes())
        (home / "head").write_bytes(git("rev-parse", "HEAD"))

    config = home / "config.yml"
    allow = ["read", "edit", "create", "move", "delete_soft"]
    config.write_text(json.dumps(dict(
        default_vault="work", index_root=str(home / "state"), features={"semantic_search": False},
        vaults={"work": {"path": str(root)}},
        identities={name: dict(token_env=name.upper() + "_TOKEN",
                               access={"work": [{"folder": "/", "allow": allow}]})
                    for name in ("owner", "guest")},
    )))
    with Service(load_shared(str(config)), VaultMcpConfig(), navigation_only=stage == "readonly") as service:
        runtime = service.runtimes["work"]
        if stage in ("copy", "readonly"):
            assert not runtime.ready
            return
        assert runtime.ready
        async with Client(build_shared_server(service, "owner")) as owner:
            if stage == "prepare":
                if case == "split":
                    args = dict(path=source.name, max_bytes=19)
                    plan = await call(owner, "plan_note_split", **args)
                    assert plan["applicable"] and plan["undo_available"] and plan["child_count"] == 2, plan
                    receipt = await call(owner, "apply_note_split", **args, plan_id=plan["plan_id"],
                                         expected_revision=plan["revision"])
                    assert receipt["state"] == "HUB_COMMITTED"
                    (home / "sid").write_text(receipt["split_id"])
                else:
                    move = Storage.move

                    def interrupt(store, src, dst, **options):
                        if (src, dst) != ("A.md", "B.md"):
                            return move(store, src, dst, **options)
                        assert (journal / ".move/journal").is_file()
                        assert len(list((journal / ".move").glob("repair-*"))) == 2
                        if case == "after":
                            move(store, src, dst, **options)
                        assert ref.read_bytes() == b"[[A#anchor]]"
                        os._exit(CRASH)

                    Storage.move = interrupt
                    await call(owner, "move_note", old_path="A.md", new_path="B.md")
                    raise AssertionError("move fault missed")
                return

            if case == "split":
                sid = (home / "sid").read_text()
                status = await call(owner, "get_note_split_status", split_id=sid)
                assert status["state"] == "HUB_COMMITTED" and status["source_path"] == source.name
                assert status["child_count"] == 2
                backup, = journal.rglob("backup")
                assert backup.read_bytes() == SOURCE
                async with Client(build_shared_server(service, "guest")) as guest:
                    assert (await call(guest, "get_note_split_status"))["splits"] == []
                if stage == "undo":
                    assert (await call(owner, "undo_note_split", split_id=sid))["state"] == "UNDONE"
                    assert source.read_bytes() == SOURCE
                    if os.name != "nt":
                        assert source.stat().st_mode & 0o777 == 0o640
                    assert set(root.glob("*.md")) == {source, ref}
                    return
            else:
                name, absent = ("A", "B") if case == "before" else ("B", "A")
                note = root / f"{name}.md"
                assert note.read_bytes() == f"[[{name}|self]]".encode()
                if os.name != "nt":
                    assert note.stat().st_mode & 0o777 == 0o640
                assert ref.read_bytes() == f"[[{name}#anchor]]".encode()
                assert not (root / f"{absent}.md").exists()
                assert not (journal / ".move").exists() and not (journal / ".done-move").exists()

        autosave_config = copy(runtime.config)
        autosave_config.git_auto_commit_enabled = True
        worker = AutosaveWorker(autosave_config,
                                state_dir=runtime.state_dir, verify_root=runtime._check)
        worker.run_once()
        assert worker.status()["state"] == "idle", worker.status()
        assert set(git("ls-tree", "-r", "--name-only", REF).splitlines()) == {
            os.fsencode(p.name) for p in root.glob("*.md")}
        assert git("symbolic-ref", "HEAD") == b"refs/heads/main"
        assert git("rev-parse", "HEAD") == (home / "head").read_bytes()
        assert (root / ".git/index").read_bytes() == (home / "index").read_bytes()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        asyncio.run(child(*sys.argv[2:]))
    else:
        old, new = map(os.path.abspath, sys.argv[1:])
        for pair in ((old, new), (new, old)):
            for scenario in ("before", "after", "split"):
                exercise(*pair, scenario)
