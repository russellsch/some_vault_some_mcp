"""Guarded publication and move interleavings on disposable vaults."""

import asyncio
import os
import stat
from pathlib import Path

import pytest

from some_vault_some_mcp.core import atomic_write as atomic
from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.core.note_source import EditError
from some_vault_some_mcp.core.split_storage import Storage
from some_vault_some_mcp.tools import write

pytestmark = pytest.mark.asyncio


async def test_guarded_replacement_preserves_bytes_and_mode(tmp_path, monkeypatch):
    target = tmp_path / "old.md"
    target.write_bytes(b"before")
    target.chmod(0o640)
    original_mode = stat.S_IMODE(target.stat().st_mode)
    new = b"\xef\xbb\xbfabc\r\ndef\nxyz"
    set_metadata = Storage._set_metadata
    events = []

    def apply_metadata(store, file, parent, leaf, metadata):
        assert store.read_at(parent, leaf, len(new))[1] == new
        if os.name == "posix":
            assert not os.fstat(file).st_mode & 0o077
        events.append("populated")
        set_metadata(store, file, parent, leaf, metadata)

    def verify():
        assert target.read_bytes() == b"before"
        events.append("checked")

    monkeypatch.setattr(Storage, "_set_metadata", apply_metadata)
    await atomic.atomic_replace_bytes(str(target), new, verify)
    assert events == ["populated", "checked"]
    assert target.read_bytes() == new
    assert stat.S_IMODE(target.stat().st_mode) == original_mode
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize("failure", ["metadata", "verify", "verify-readonly", "replace"])
async def test_publication_failure_removes_only_own_stage(tmp_path, monkeypatch, failure):
    target = tmp_path / "old.md"
    target.write_bytes(b"before")
    other = tmp_path / ".someone.tmp"
    other.write_bytes(b"unrelated")

    def fail(*args, **kwargs):
        raise OSError("injected")

    if failure == "verify-readonly":
        target.chmod(stat.S_IREAD)
    if failure in {"metadata", "replace"}:
        method = "_set_metadata" if failure == "metadata" else "move_at"
        monkeypatch.setattr(Storage, method, fail)
    with pytest.raises(OSError, match="injected"):
        await atomic.atomic_replace_bytes(
            str(target), b"after", fail if failure.startswith("verify") else lambda: None
        )
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == {
        "old.md": b"before", ".someone.tmp": b"unrelated"
    }


@pytest.mark.parametrize("change", ["identity", "bytes", "metadata"])
async def test_publication_preserves_a_divergent_stage(tmp_path, change):
    target = tmp_path / "target.md"
    target.write_bytes(b"before")
    staging = tmp_path / atomic.STAGES
    exchanged = staging / "exchanged"

    def alter_stage():
        staged, = staging.iterdir()
        if change == "identity":
            staged.rename(exchanged)
            staged.write_bytes(b"after")
        elif change == "bytes":
            staged.write_bytes(b"other")
        else:
            staged.chmod(stat.S_IREAD)

    with pytest.raises(EditError) as error:
        await atomic.atomic_replace_bytes(str(target), b"after", alter_stage)
    assert error.value.code == "WRITE_STAGE_CHANGED"
    assert target.read_bytes() == b"before"
    retained = [entry for entry in staging.iterdir() if entry != exchanged]
    stage, = retained
    assert stage.read_bytes() == (b"other" if change == "bytes" else b"after")
    if change == "identity":
        assert exchanged.read_bytes() == b"after"
    if change == "metadata":
        assert not stage.stat().st_mode & stat.S_IWRITE


async def test_pinned_publication_does_not_touch_replacement_parent(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    parent = vault / "notes"
    parent.mkdir(parents=True)
    target = parent / "target.md"
    target.write_bytes(b"before")
    config = VaultMcpConfig(vault_path=str(vault))
    config.active.identity = vault.stat()
    original = Storage.move_at
    displaced = tmp_path / "displaced"

    def substitute(store, *args, **kwargs):
        if os.name == "nt":
            # Windows pins ancestor names with a handle that denies deletion.
            with pytest.raises(OSError):
                parent.rename(displaced)
        else:
            parent.rename(displaced)
            parent.mkdir()
            target.write_bytes(b"replacement")
        original(store, *args, **kwargs)

    monkeypatch.setattr(Storage, "move_at", substitute)
    token = atomic.write_root.set(config)
    try:
        if os.name == "nt":
            await atomic.atomic_replace_bytes(str(target), b"after", lambda: None)
            assert target.read_bytes() == b"after"
        else:
            with pytest.raises(EditError):
                await atomic.atomic_replace_bytes(str(target), b"after", lambda: None)
            assert target.read_bytes() == b"replacement"
            assert (displaced / target.name).read_bytes() == b"before"
    finally:
        atomic.write_root.reset(token)


@pytest.mark.parametrize("change", ["destination", "append", "recreate", "delete", "raw"])
async def test_move_rechecks_after_waiting_for_referrer(tmp_path, monkeypatch, change):
    vault = str(tmp_path)
    (tmp_path / "a.md").write_bytes(b"target")
    ref = tmp_path / "0.md"  # Sorts first so waiting does not retain the destination lock.
    original = b"[[a]]\r\n"
    ref.write_bytes(original)
    renamed = asyncio.Event()
    move = write.exclusive_move

    def notify(*args):
        move(*args)
        renamed.set()

    monkeypatch.setattr(write, "exclusive_move", notify)
    async with asyncio.timeout(5):
        async with atomic.file_locks(str(ref)):
            task = asyncio.create_task(write.move_note(vault, "a", "b"))
            await renamed.wait()
            assert not task.done()
            if change == "destination":
                await write.move_note(vault, "b", "c", update_links=False)
                await write.create_note(vault, "b", "other")
            elif change == "append":
                await atomic.atomic_write(str(ref), "[[a]]\nadded")
            elif change == "recreate":
                await atomic.atomic_replace_bytes(str(ref), original, lambda: None)
            elif change == "delete":
                ref.unlink()
            else:
                ref.write_bytes(b"[[a]]\n")
            expected = ref.read_bytes() if ref.exists() else None
        result = await task
    assert result["updated_referrers"] == []
    assert [item["path"] for item in result["failed_referrers"]] == ["0.md"]
    assert (ref.read_bytes() if ref.exists() else None) == expected
    if change == "destination":
        assert (tmp_path / "c.md").read_bytes() == b"target"
        assert (tmp_path / "b.md").read_bytes() == b"other"


async def test_case_only_move_and_opposite_lock_order(tmp_path):
    source = tmp_path / "A.md"
    source.write_bytes(b"before")
    vault = str(tmp_path)
    async with asyncio.timeout(5):
        await write.move_note(vault, "A", "a", update_links=False)
        assert "a.md" in os.listdir(tmp_path)
        async with atomic.file_locks(str(source)):
            writer = asyncio.create_task(write.append_to_note(vault, "a", "after"))
            await asyncio.sleep(0)
            assert not writer.done()
        await writer
        assert (tmp_path / "a.md").read_bytes().splitlines() == [b"before", b"after"]
        async with atomic.file_locks(str(tmp_path / "b.md")):
            first = asyncio.create_task(write.move_note(vault, "a", "b", update_links=False))
            await asyncio.sleep(0)
            second = asyncio.create_task(write.move_note(vault, "b", "a", update_links=False))
            await asyncio.sleep(0)
            assert not first.done() and not second.done()
        await asyncio.gather(first, second)
    assert (tmp_path / "a.md").exists()


async def test_hard_link_aliases_share_lock(tmp_path):
    note = tmp_path / "note.md"
    note.write_bytes(b"original")
    alias = tmp_path / "alias.md"
    os.link(note, alias)
    async with asyncio.timeout(5):
        async with atomic.file_locks(str(note)):
            task = asyncio.create_task(write.append_to_note(str(tmp_path), "alias", "more"))
            await asyncio.sleep(0)
            assert not task.done()
        await task
    assert note.read_bytes() == b"original"
    assert alias.read_bytes().splitlines() == [b"original", b"more"]


async def test_distinct_case_sensitive_referrer(tmp_path):
    (tmp_path / "A.md").write_bytes(b"target")
    referrer = tmp_path / "a.md"
    if referrer.exists():
        pytest.skip("Needs distinct case-sensitive files")
    referrer.write_bytes(b"[[A]]")
    result = await write.move_note(str(tmp_path), "A", "B")
    assert result["failed_referrers"] == []
    assert referrer.read_bytes() == b"[[B]]"


async def test_move_without_inode_keeps_locks(tmp_path, monkeypatch):
    source = tmp_path / "A.md"
    source.write_bytes(b"target")
    (tmp_path / "ref.md").write_bytes(b"[[A]]")
    real_stat = os.stat
    original = write.exclusive_move
    checks = []

    def stat_without_inode(path, *args, **kwargs):
        info = real_stat(path, *args, **kwargs)
        if str(path) == str(source) and isinstance(path, str):
            monkeypatch.setattr(os, "stat", real_stat)
            return os.stat_result((info.st_mode, 0, *info[2:]))
        return info

    def check_locks(*args):
        checks.append(atomic._locks[asyncio.get_running_loop(), atomic._key(str(tmp_path / "ref.md"))].locked())
        original(*args)

    monkeypatch.setattr(write, "exclusive_move", check_locks)
    monkeypatch.setattr(os, "stat", stat_without_inode)
    await write.move_note(str(tmp_path), "A", "B")
    assert checks == [True]
    assert (tmp_path / "ref.md").read_bytes() == b"[[B]]"



@pytest.mark.skipif(os.name != "nt", reason="Windows read-only stage cleanup")
async def test_cleanup_after_readonly_chmod(tmp_path):
    path = tmp_path / "protected.md"
    path.write_bytes(b"old")
    path.chmod(stat.S_IREAD)

    def fail():
        raise OSError("stale")

    try:
        with pytest.raises(OSError, match="stale"):
            await atomic.atomic_replace_bytes(str(path), b"new", fail)
        assert list(tmp_path.iterdir()) == [path] and path.read_bytes() == b"old"
    finally:
        path.chmod(stat.S_IWRITE)
