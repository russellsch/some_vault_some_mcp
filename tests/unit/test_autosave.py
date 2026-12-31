"""Autosave tests use only temporary worktrees and isolated Git configuration."""
import os
import shutil
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.vault import autosave
from some_vault_some_mcp.vault.autosave import AutosaveWorker, REF, _Capture
from some_vault_some_mcp.vault.ownership import RootLock

pytestmark = pytest.mark.skipif(not shutil.which("git"), reason="requires Git")


def git(root, *args, data=None):
    return subprocess.check_output(["git", "-C", str(root), *args], input=data).strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.upper().startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("VAULT_LOCK_DIR", str(tmp_path / "locks"))
    root = tmp_path / "vault"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "commit", "--allow-empty", "-qm", "initial")
    return root


def worker_for(lock, **kwargs):
    config = VaultMcpConfig(vault_path=str(lock.root),
                            git_auto_commit_enabled=True, shared_vault="work" if lock.shared else None)
    config.active.lock = lock
    config.active.identity = lock.claim
    return AutosaveWorker(config, **kwargs)


@pytest.fixture
def worker(repo):
    with closing(RootLock(repo, shared=False)) as lock:
        yield worker_for(lock)


def test_baseline(worker, repo):
    _Capture(worker).run()
    first = git(repo, "rev-parse", REF)
    assert git(repo, "ls-tree", REF) == b""
    assert git(repo, "rev-list", "--parents", REF) == first
    (repo / "a.md").write_bytes(b"hello")
    _Capture(worker).run()
    tip = git(repo, "rev-parse", REF)
    assert first != tip
    assert git(repo, "show", REF + ":a.md") == b"hello"
    assert _Capture(worker_for(worker.lock)).run() is None
    assert git(repo, "rev-parse", REF) == tip


def snapshot(repo):
    return set(git(repo, "ls-tree", "-rz", "--name-only", REF).split(b"\0")) - {b""}


def test_scope_modes_and_index(repo, worker):
    odd = "-雪\tnew\nname" if os.name != "nt" else "-雪 new name"
    tracked = ["gone.md", "private.db/file", ".vault-mcp-stages/abandoned", "ignored/tracked",
               "sub/.trash/deleted", "sub/.vault-mcp-transactions/secret", ".src.move-0123456789abcdef.tmp"]
    for name in tracked:
        path = repo / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(b"tracked")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "files")
    (repo / ".gitignore").write_text("ignored/\n")
    (repo / "ignored/neighbor").write_bytes(b"ignored")
    (repo / ".obsidian").mkdir()
    (repo / ".obsidian/app.json").write_text("{}")
    (repo / "ignored/tracked").write_bytes(b"changed")
    (repo / "gone.md").rename(repo / odd)
    payload = bytes(range(256)) * 4150
    (repo / odd).write_bytes(payload)
    (repo / odd).chmod(0o755)
    worker.config.db_path = str(repo / "private.db")
    head = git(repo, "rev-parse", "HEAD")
    index = (repo / ".git/index").read_bytes()
    worker.run_once()
    assert worker.status()["state"] == "idle"
    assert snapshot(repo) == {os.fsencode(odd), b".gitignore", b"ignored/tracked", b".obsidian/app.json"}
    assert git(repo, "show", REF + ":" + odd) == payload
    assert git(repo, "show", REF + ":ignored/tracked") == b"changed"
    if os.name != "nt":
        assert git(repo, "ls-tree", REF, "--", odd).startswith(b"100755")
    (repo / odd).unlink()
    worker.run_once()
    assert os.fsencode(odd) not in snapshot(repo)
    assert git(repo, "rev-parse", "HEAD") == head
    assert (repo / ".git/index").read_bytes() == index
    assert not any(p.is_dir() for p in worker.lock.folder.iterdir())


def test_no_filters_hooks_or_signing(repo, worker, monkeypatch):
    marker = repo.parent / "ran"
    git(repo, "config", "filter.unsafe.clean", 'touch ../ran && cat')
    git(repo, "config", "filter.unsafe.smudge", 'touch ../ran && cat')
    git(repo, "config", "filter.unsafe.required", "true")
    git(repo, "config", "commit.gpgSign", "true")
    git(repo, "config", "gpg.program", "does-not-exist")
    for name in ("pre-commit", "post-commit", "reference-transaction", "post-index-change"):
        hook = repo / ".git/hooks" / name
        hook.write_text("#!/bin/sh\ntouch ../ran\nexit 1\n")
        hook.chmod(0o755)
    (repo / ".gitattributes").write_text("*.txt filter=unsafe text eol=lf\n")
    (repo / "note.txt").write_bytes(b"alpha\r\nbeta")
    with monkeypatch.context() as m:
        m.setenv("GIT_DIR", str(repo.parent / "alternate"))
        m.setenv("GIT_INDEX_FILE", str(repo.parent / "index"))
        worker.run_once()
    assert worker.status()["state"] == "idle"
    assert not marker.exists() and not (repo.parent / "index").exists()
    assert git(repo, "show", REF + ":note.txt") == b"alpha\r\nbeta"
    assert b"gpgsig" not in git(repo, "cat-file", "commit", REF)


@pytest.mark.parametrize("case", ["bare", "parent", "linked", "nested", "submodule", "partial", "shallow"])
def test_unsupported(repo, case):
    if case == "parent":
        repo = repo / "child"
        repo.mkdir()
    elif case == "linked":
        other = repo.parent / "other"
        git(repo, "worktree", "add", "-q", "-b", "other", str(other))
        repo = other
    elif case == "nested":
        git(repo, "init", "-q", "child")
        (repo / ".gitignore").write_text("child/\n")
    elif case == "submodule":
        git(repo, "update-index", "--add", "--cacheinfo", "160000", git(repo, "rev-parse", "HEAD"), "sub")
        git(repo, "commit", "-qm", "gitlink")
    elif case == "partial":
        git(repo, "config", "remote.origin.promisor", "true")
    elif case == "shallow":
        (repo / ".git/shallow").write_bytes(git(repo, "rev-parse", "HEAD") + b"\n")
    else:
        git(repo, "config", "core.bare", "true")
    with closing(RootLock(repo, shared=False)) as lock:
        worker = worker_for(lock)
        worker.run_once()
        assert worker.status()["state"] == "unsupported/not-repo"
        assert worker.status()["last_success_oid"] is None


@pytest.mark.parametrize("case", ["identity", "detached", "staged", "MERGE_HEAD", "BISECT_START", "sequencer",
                                  "REVERT_HEAD", "CHERRY_PICK_HEAD", "rebase-merge", REF + ".lock"])
def test_paused(repo, worker, case):
    if case == "identity":
        git(repo, "config", "--unset", "user.name")
    elif case == "detached":
        git(repo, "checkout", "--detach", "-q")
    elif case == "staged":
        (repo / "private.md").write_text("private")
        git(repo, "add", "private.md")
    else:
        path = repo / ".git" / case
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    worker.run_once()
    assert worker.status()["state"] == "paused/error"
    assert "private" not in repr(worker.status())
    assert not (repo / ".git" / REF).exists()
    if case.endswith(".lock"):
        assert path.exists()


@pytest.mark.parametrize("case", ["stage", "head", "disappear", "hardlink", "change", "swap"])
def test_capture_interruption(repo, worker, case, monkeypatch):
    path = repo / "private.md"
    path.write_text("before")
    outside = repo.parent / "outside"
    outside.write_text("never snapshot")
    original = _Capture.blob
    def change(self, *args):
        if case == "stage":
            git(repo, "add", "private.md")
        elif case == "head":
            git(repo, "commit", "--allow-empty", "-qm", "manual")
        elif case == "disappear":
            path.unlink()
        elif case == "hardlink":
            path.unlink()
            os.link(outside, path)
        elif case == "change":
            path.write_text("changed")
        else:
            path.unlink()
            path.symlink_to(outside)
        return original(self, *args)
    monkeypatch.setattr(_Capture, "blob", change)
    worker.run_once()
    assert worker.status()["state"] == "paused/error"
    assert not (repo / ".git" / REF).exists()
    if case == "stage":
        assert git(repo, "show", ":private.md") == b"before"
    if case in ("swap", "hardlink"):
        oid = git(repo, "hash-object", "--stdin", data=outside.read_bytes())
        assert not (repo / ".git/objects" / oid[:2].decode() / oid[2:].decode()).exists()



def test_timer_and_failed_start(worker, monkeypatch):
    disabled = AutosaveWorker(VaultMcpConfig())
    monkeypatch.setattr(_Capture, "run", lambda _: pytest.fail("disabled worker invoked Git"))
    disabled.start()
    disabled.run_once()
    assert disabled.status()["state"] == "disabled" and disabled._thread is None
    def fail_start(_):
        raise RuntimeError("no more threads")
    monkeypatch.setattr(autosave.threading.Thread, "start", fail_start)
    with pytest.raises(RuntimeError):
        worker.start()
    worker.stop()
    assert worker._thread is None
    events = []
    def wait(interval):
        events.append(interval)
        return len(events) == 5
    monkeypatch.setattr(worker._stop, "wait", wait)
    monkeypatch.setattr(worker, "run_once", lambda: events.append("tick"))
    worker._loop()
    assert events == [300, "tick", 300, "tick", 300]


def test_reenable_preserves_history(repo, worker):
    worker.run_once()
    first = worker.status()["last_success_oid"]
    worker.stop()
    (repo / "note").touch()
    worker.run_once()
    assert git(repo, "rev-parse", REF).decode() == first
    worker.start()
    worker.run_once()
    worker.stop()
    assert git(repo, "rev-parse", REF + "^").decode() == first
    assert worker.status()["state"] == "disabled"


@pytest.mark.parametrize("case", ["symbolic", "foreign", "masked", "private", "missing", "deleted"])
def test_history_on_restart(repo, worker, case):
    (repo / "file").write_text("earlier state")
    worker.run_once()
    first = git(repo, "rev-parse", REF)
    head = git(repo, "rev-parse", "HEAD")
    raw = git(repo, "cat-file", "commit", REF)
    assert head in raw and worker.lock.witness.encode() in raw and b"Vault-MCP-Autosave: 1" in raw
    (repo / "file").unlink()
    worker.run_once()
    worker = worker_for(worker.lock)
    if case == "symbolic":
        git(repo, "symbolic-ref", REF, "refs/heads/main")
    elif case in ("foreign", "masked"):
        git(repo, "update-ref", REF, head)
        if case == "masked":
            git(repo, "replace", head, first)
    elif case == "private":
        worker.config.db_path = str(repo / "file")
    elif case == "missing":
        oid = git(repo, "rev-parse", first.decode() + ":file").decode()
        obj = repo / ".git/objects" / oid[:2] / oid[2:]
        obj.chmod(0o600)  # Windows refuses to delete Git's read-only object files.
        obj.unlink()
    else:
        git(repo, "update-ref", "-d", REF)
    worker.run_once()
    if case == "deleted":
        assert worker.status()["state"] == "idle"
        assert git(repo, "rev-list", "--count", REF) == b"1"
    else:
        assert worker.status()["state"] == "paused/error"
    assert git(repo, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("case", ["stale", "same-oid-symbolic", "timeout", "shutdown"])
def test_prepare_races(repo, worker, monkeypatch, case):
    worker.run_once()
    original = _Capture.prepare
    old = git(repo, "rev-parse", REF)
    (repo / "note").touch()
    def race(self, proc, previous, candidate):
        if case == "stale":
            git(repo, "update-ref", REF, "HEAD")
        if case == "same-oid-symbolic":
            git(repo, "update-ref", "refs/heads/other", old)
            git(repo, "symbolic-ref", REF, "refs/heads/other")
        original(self, proc, previous, candidate)
        if case == "timeout":
            self.deadline = 0
        if case == "shutdown":
            self.worker._stop.set()
    monkeypatch.setattr(_Capture, "prepare", race)
    worker.run_once()
    assert worker.status()["state"] == "paused/error"
    assert not (repo / ".git" / (REF + ".lock")).exists()
    assert git(repo, "rev-parse", REF) == (git(repo, "rev-parse", "HEAD") if case == "stale" else old)
    if case == "same-oid-symbolic":
        assert git(repo, "symbolic-ref", REF) == b"refs/heads/other"


@pytest.mark.parametrize("lost", [False, True])
def test_lost_acknowledgment(repo, worker, monkeypatch, lost):
    def delayed(self, proc):
        proc.stdin.write(b"commit\n")
        proc.stdin.close()
        assert proc.wait(timeout=2) == 0
        if lost:
            git(repo, "update-ref", REF, "HEAD")
        raise TimeoutError
    monkeypatch.setattr(_Capture, "commit", delayed)
    worker.run_once()
    if lost:
        assert worker.status()["reason"] == "outcome-unknown"
        before = worker.status()
        worker.run_once()
        worker.stop()
        assert worker.status() == before
    else:
        assert worker.status()["state"] == "idle"
        assert worker.status()["last_success_oid"] == git(repo, "rev-parse", REF).decode()


@pytest.mark.parametrize("shared", [False, True])
def test_coordination(repo, monkeypatch, shared):
    state = repo.parent / "work/state"
    with closing(RootLock(repo, shared=shared, state_dir=state)) as lock:
        worker = worker_for(lock, state_dir=state)
        with lock.operation(write=False):
            worker.run_once()
            assert worker.status()["reason"] == "vault busy"
        if not shared:
            with lock.single_vault(worker.config, write=True):
                worker.run_once()
                assert worker.status()["reason"] == "vault busy"
        original = _Capture.tree
        def check(self):
            for write in (True, False):
                with pytest.raises(BlockingIOError), lock.operation(write=write):
                    pytest.fail("unexpected concurrent admission")
            return original(self)
        monkeypatch.setattr(_Capture, "tree", check)
        worker.run_once()
        assert worker.status()["state"] == "idle"
        (repo / ".vault-mcp-transactions/broken").mkdir(parents=True)
        worker.run_once()
        assert worker.status()["state"] == "paused/error"


def test_unsafe_links_and_aliases(worker, repo):
    outside = repo.parent / "outside"
    outside.write_text("secret")
    (repo / "file").symlink_to(outside)
    (repo / "dir").symlink_to(repo.parent, target_is_directory=True)
    worker.run_once()
    assert snapshot(repo) == set()
    os.link(outside, repo / "malicious")
    worker.run_once()
    assert worker.status()["reason"] == "unmanaged hard link"
    (repo / "malicious").unlink()
    objects = repo / ".git/objects"
    objects.rename(repo.parent / "objects")
    objects.symlink_to(repo.parent / "objects", target_is_directory=True)
    worker.run_once()
    assert worker.status()["state"] == "paused/error"


async def test_stable_split_binds_open_descriptor(worker, repo):
    from some_vault_some_mcp.core.note_split import build_plan
    from some_vault_some_mcp.core.split_transaction import managed_link
    from some_vault_some_mcp.tools.split import apply_note_split

    config = worker.config
    config.enable_note_split_apply = True
    config.note_split_grammar = "basic-v1"
    source = repo / "Long.md"
    source.write_bytes(b"# First\r\n\r\nText.\r\n\r\n# Second\r\n\r\nMore.\r\n")
    plan = build_plan(config, source.name, max_bytes=22)
    await apply_note_split(config, plan.path, plan.plan_id, plan.revision, max_bytes=22)
    child = next(p for p in repo.glob("*.md") if p != source)
    with source.open("rb") as other, child.open("rb") as live:
        assert managed_link(config, child.name, opened=os.fstat(live.fileno()))
        assert not managed_link(config, child.name, opened=os.fstat(other.fileno()))
    worker.run_once()
    assert worker.status()["state"] == "idle"
    assert snapshot(repo) == {os.fsencode(path.name) for path in repo.glob("*.md")}


@pytest.mark.parametrize("phase", ["prepare", "dispatch", "published"])
def test_parent_death_and_restart(repo, phase):
    import sys
    import time

    (repo / "note").write_text("complete")
    code = r"""
import os, sys
from some_vault_some_mcp.vault.autosave import AutosaveWorker, _Capture
from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.vault.ownership import RootLock
root, phase = sys.argv[1:]
lock = RootLock(root, shared=False)
cfg = VaultMcpConfig(vault_path=root, git_auto_commit_enabled=True)
cfg.active.lock = lock
cfg.active.identity = lock.claim
def die(self, proc):
    if phase != "prepare":
        proc.stdin.write(b"commit\n")
        proc.stdin.flush()
        if phase == "published":
            proc.stdin.close()
            assert proc.wait(timeout=3) == 0
    os._exit(44)
_Capture.commit = die
_Capture(AutosaveWorker(cfg)).run()
"""
    result = subprocess.run([sys.executable, "-c", code, str(repo), phase], timeout=12)
    assert result.returncode == 44
    lockfile = repo / ".git" / (REF + ".lock")
    deadline = time.monotonic() + 3
    while lockfile.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not lockfile.exists()
    if phase == "prepare":
        assert not (repo / ".git" / REF).exists()
    if phase == "published":
        assert git(repo, "show", REF + ":note") == b"complete"
    with closing(RootLock(repo, shared=False)) as lock:
        worker = worker_for(lock)
        worker.run_once()
        assert worker.status()["state"] == "idle"
        assert git(repo, "rev-list", "--count", REF) == b"1"
        assert git(repo, "show", REF + ":note") == b"complete"


def test_other_process_holds_gate(repo):
    import sys
    code = """
import sys
from some_vault_some_mcp.vault.ownership import _acquire
with _acquire(sys.argv[1], True):
    print("locked", flush=True)
    sys.stdin.readline()
"""
    state = repo.parent / "work/state"
    with closing(RootLock(repo, shared=True, state_dir=state)) as lock:
        with subprocess.Popen([sys.executable, "-c", code, str(lock.gate)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            try:
                assert child.stdout.readline().rstrip(b"\r\n") == b"locked"
                worker = worker_for(lock, state_dir=state)
                worker.run_once()
                assert worker.status()["reason"] == "vault busy"
            finally:
                child.stdin.close()
                child.wait(timeout=5)
        worker.run_once()
        assert worker.status()["state"] == "idle"


@pytest.mark.parametrize("case", ["timeout", "stop"])
def test_hanging_git_is_reaped(repo, worker, monkeypatch, case):
    import sys
    import threading

    children = []
    launched = threading.Event()
    popen = subprocess.Popen

    def hanging(cmd, **options):
        if "write-tree" in cmd:
            child = popen([sys.executable, "-c", "import time; time.sleep(60)"], **options)
            children.append(child)
            launched.set()
            return child
        return popen(cmd, **options)

    monkeypatch.setattr(subprocess, "Popen", hanging)
    monkeypatch.setattr(autosave, "BUDGET", 1.5)
    thread = threading.Thread(target=worker.run_once)
    thread.start()
    try:
        assert launched.wait(3)
        if case == "stop":
            worker.stop()
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert children[0].poll() is not None
        assert worker.status()["reason"] == ("attempt timed out" if case == "timeout" else None)
        assert not (repo / ".git" / REF).exists()
        assert not any(p.is_dir() for p in worker.lock.folder.iterdir())
        with worker.lock.single_vault(worker.config, transaction=True):
            pass
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()
        thread.join(timeout=3)


def test_nested_bare_repository(repo, worker):
    git(repo, "init", "--bare", "-q", "backup.git")
    (repo / "backup.git/hooks/local").write_text("sensitive")
    worker.run_once()
    assert worker.status()["state"] == "unsupported/not-repo"
    assert not (repo / ".git" / REF).exists()


@pytest.mark.parametrize("name", ["objects", "refs", "HEAD"])
def test_nested_bare_repository_with_symlink_metadata(repo, worker, name, monkeypatch):
    git(repo, "init", "--bare", "-q", "backup.git")
    nested = repo / "backup.git"
    entry = nested / name
    outside = repo.parent / name
    entry.rename(outside)
    try:
        entry.symlink_to(outside, target_is_directory=name != "HEAD")
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("creating symlinks requires Windows developer mode")
        raise
    if name != "HEAD":
        assert git(nested, "rev-parse", "--is-bare-repository") == b"true"
    target = outside.stat()
    opened = []
    original = os.open

    def track(path, *args, **kwargs):
        fd = original(path, *args, **kwargs)
        if os.path.samestat(os.fstat(fd), target):
            opened.append(path)
        return fd

    monkeypatch.setattr(os, "open", track)
    worker.run_once()
    assert not opened
    assert worker.status()["state"] == "unsupported/not-repo"
    assert not (repo / ".git" / REF).exists()


def test_ordinary_files_named_like_bare_repository_entries(repo, worker):
    (repo / "docs").mkdir()
    for name in ("HEAD", "objects", "refs"):
        (repo / "docs" / name).touch()
    worker.run_once()
    assert snapshot(repo) == {b"docs/HEAD", b"docs/objects", b"docs/refs"}


def test_case_only_rename_preserves_disk_spelling(repo, worker):
    git(repo, "config", "core.ignorecase", "true")
    (repo / "Test.md").write_text("initial")
    git(repo, "add", "Test.md")
    git(repo, "commit", "-qm", "tracked")
    worker.run_once()
    (repo / "Test.md").rename(repo / "temp")
    (repo / "temp").rename(repo / "test.md")
    (repo / "test.md").write_text("updated")
    (repo / ".gitignore").write_text("*.md\n")
    worker.run_once()
    assert worker.status()["state"] == "idle"
    assert snapshot(repo) == {b"test.md", b".gitignore"}
    assert git(repo, "show", REF + ":test.md") == b"updated"


def test_ambiguous_case_pauses(repo, worker):
    git(repo, "config", "core.ignorecase", "true")
    (repo / "Test.md").touch()
    if (repo / "test.md").exists():
        pytest.skip("case-insensitive filesystem")
    (repo / "test.md").touch()
    worker.run_once()
    assert worker.status()["state"] == "paused/error"
    assert not (repo / ".git" / REF).exists()


def test_untracked_disappears_after_scan(repo, worker, monkeypatch):
    note = repo / "private.md"
    note.write_text("before")
    worker.run_once()
    old = git(repo, "rev-parse", REF)
    original = _Capture.git

    def interrupt(self, *args, **kwargs):
        if args[:2] == ("ls-files", "--stage"):
            note.unlink()
        return original(self, *args, **kwargs)

    monkeypatch.setattr(_Capture, "git", interrupt)
    worker.run_once()
    assert not note.exists()
    assert worker.status()["state"] == "paused/error"
    assert git(repo, "rev-parse", REF) == old


def test_restart_reports_validated_snapshot_timestamp(repo, worker):
    from datetime import datetime, timezone
    worker.run_once()
    tip = git(repo, "rev-parse", REF)
    timestamp = int(git(repo, "show", "-s", "--format=%ct", REF))
    restarted = worker_for(worker.lock)
    restarted.run_once()
    assert restarted.status()["state"] == "idle"
    assert restarted.status()["last_success_oid"] == tip.decode()
    assert restarted.status()["last_success_time"] == datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
    assert git(repo, "rev-parse", REF) == tip


def test_literal_names_and_ignore_negation(repo, worker):
    name = ":(glob)note.md" if os.name != "nt" else "note.md"
    (repo / ".gitignore").write_text("*.txt\n!important.txt\n")
    for path in ("important.txt", "ignored.txt", name):
        (repo / path).touch()
    worker.run_once()
    assert snapshot(repo) == {b".gitignore", b"important.txt", os.fsencode(name)}
