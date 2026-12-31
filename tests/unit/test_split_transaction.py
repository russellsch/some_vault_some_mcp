"""All writes here are confined to pytest's disposable vaults."""

import errno
import os
import platform
import secrets
from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor

import pytest

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.core import split_storage as storage, split_transaction
from some_vault_some_mcp.core.note_source import EditError, read_snapshot
from some_vault_some_mcp.mcp.responses import fits
from some_vault_some_mcp.core.note_split import _build_plan, build_plan
from some_vault_some_mcp.vault.ownership import RootLock
from some_vault_some_mcp.core.split_transaction import Transaction
from some_vault_some_mcp.tools.split import (
    apply_note_split, finalize_note_split, get_note_split_status,
    recover_note_splits, undo_note_split,
)

ORIGINAL = b"# First\r\n\r\nText.\r\n\r\n# Second\r\n\r\nMore.\r\n"
linux_only = pytest.mark.skipif(platform.system() != "Linux", reason="Linux confinement primitive")
posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX directory mode bits")


class Crash(BaseException):
    pass


@pytest.fixture
def vault(tmp_path):
    root = tmp_path.resolve() / "vault"
    root.mkdir()
    source = root / "Long.md"
    source.write_bytes(ORIGINAL)
    if os.name != "nt":
        source.chmod(0o640)
    config = VaultMcpConfig(vault_path=str(root), enable_note_split_apply=True, note_split_grammar="basic-v1")
    return root, config, build_plan(config, source.name, max_bytes=22)


async def apply(vault):
    _, config, plan = vault
    return await apply_note_split(config, plan.path, plan.plan_id, plan.revision, max_bytes=22)



def legacy_apply(config, plan):
    def run(store, config):
        tx = Transaction(store, config, secrets.token_hex(16))
        return tx.apply(plan, plan.manifest["max_bytes"])

    return storage.confined(config, run)


async def test_transaction(vault):
    root, config, plan = vault
    source = root / plan.path
    before = source.stat()
    receipt = await apply(vault)
    sid = receipt["split_id"]
    assert receipt["state"] == "HUB_COMMITTED"
    config.enable_note_split_apply = False
    config.note_split_grammar = ""
    recover_note_splits(config)
    assert get_note_split_status(config)["splits"] == [{"state": "HUB_COMMITTED", "split_id": sid}]
    detail = get_note_split_status(config, sid)
    assert (root / detail["backup"]).read_bytes() == ORIGINAL
    assert (root / detail["backup"]).stat().st_ino != before.st_ino
    journal = root / storage.ROOT / sid
    with storage.Storage(root) as store:
        with store.directory(f"{storage.ROOT}/{sid}"):
            for file in journal.iterdir():
                if file.name != "original":
                    store.private_file(f"{storage.ROOT}/{sid}/{file.name}", file.stat())
    if os.name != "nt":
        assert (journal / "original").stat().st_mode & 0o077 == 0o040
    for path, raw in {plan.path: plan.hub, **plan.children}.items():
        assert (root / path).read_bytes() == raw
        assert os.path.samefile(root / path, journal / f"o{[plan.path, *plan.children].index(path)}")
        assert not read_snapshot(config.vault_path, path).editable
    (root / "Unrelated.md").write_text("unrelated")
    assert (await undo_note_split(config, sid))["state"] == "UNDONE"
    assert source.read_bytes() == ORIGINAL
    assert source.stat().st_ino == before.st_ino
    assert source.stat().st_mode == before.st_mode
    assert not any((root / path).exists() for path in plan.children)
    assert (await finalize_note_split(config, sid))["state"] == "FINALIZED"
    assert not get_note_split_status(config)["splits"]


@pytest.mark.parametrize("kind", ["hub", "child"])
async def test_replaced_output_blocks_undo_but_not_finalize(vault, kind):
    root, config, plan = vault
    sid = (await apply(vault))["split_id"]
    path = root / (plan.path if kind == "hub" else next(iter(plan.children)))
    raw = path.read_bytes()
    path.unlink()
    path.write_bytes(raw)
    with pytest.raises(EditError) as error:
        await undo_note_split(config, sid)
    assert error.value.code == "OUTPUT_CHANGED"
    assert (await finalize_note_split(config, sid))["state"] == "FINALIZED"
    assert path.read_bytes() == raw
    for name in [plan.path, *plan.children]:
        assert read_snapshot(config.vault_path, name).editable


@contextmanager
def _late_writer(path):
    if os.name != "nt":
        with path.open("ab") as stream:
            yield stream
        return
    import ctypes
    import msvcrt
    from ctypes import wintypes

    create = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    handle = create(str(path), 0x40000000, 7, None, 3, 0x80, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError()
    with os.fdopen(msvcrt.open_osfhandle(handle, os.O_APPEND | os.O_BINARY), "ab") as stream:
        yield stream


@pytest.mark.parametrize("kind", ["original", "hub", "child", "detached", "backup"])
async def test_private_late_write_survives(vault, kind):
    root, config, plan = vault
    source = root / plan.path
    with _late_writer(source) as original:
        sid = (await apply(vault))["split_id"]
        journal = root / storage.ROOT / sid
        if kind == "original":
            original.write(b"late")
            original.flush()
            assert (await undo_note_split(config, sid))["state"] == "NEEDS_ATTENTION"
        elif kind == "backup":
            (journal / "backup").write_bytes(b"late")
        else:
            path = source if kind == "hub" else root / next(iter(plan.children))
            with _late_writer(path) as handle:
                if kind == "detached":
                    if os.name == "nt":
                        path.rename(root / "detached.bak")
                    else:
                        path.unlink()
                    path.write_bytes(b"new content")
                else:
                    assert (await undo_note_split(config, sid))["state"] == "UNDONE"
                handle.write(b"late")
        if kind != "original":
            assert (await finalize_note_split(config, sid))["state"] == "NEEDS_ATTENTION"
        recover_note_splits(config)
        assert get_note_split_status(config, sid)["state"] == "NEEDS_ATTENTION"
        assert any(f.read_bytes().endswith(b"late") for f in journal.iterdir())


@pytest.mark.parametrize("referrer", ["Ref.md", "Ref.canvas"])
async def test_undo_checks_surviving_references(vault, referrer):
    root, config, plan = vault
    sid = (await apply(vault))["split_id"]
    child = next(iter(plan.children))
    (root / referrer).write_text(f"[child]({child})" if referrer.endswith(".md") else
                                 '{"nodes":[{"id":"test","x":0,"y":0,"width":100,"height":100,"type":"file","file":"' + child + '"}],"edges":[]}')
    with pytest.raises(EditError):
        await undo_note_split(config, sid)
    assert get_note_split_status(config, sid)["state"] == "HUB_COMMITTED"
    assert (root / child).exists()


async def test_same_content_race(vault, monkeypatch):
    root, config, plan = vault
    publish = storage.Storage.publish
    last = list(plan.children)[-1]

    def race(store, stage, path):
        if path == last:
            (root / path).write_bytes(plan.children[path])
        publish(store, stage, path)

    monkeypatch.setattr(storage.Storage, "publish", race)
    result = await apply(vault)
    assert result["state"] == "NEEDS_ATTENTION"
    recover_note_splits(config)
    assert (root / last).read_bytes() == plan.children[last]
    assert (root / plan.path).read_bytes() == ORIGINAL


async def test_substitution_during_quarantine(vault, monkeypatch):
    root, config, plan = vault
    sid = (await apply(vault))["split_id"]
    move = storage.Storage.move
    first = next(iter(plan.children))

    def race(store, src, dst, **kwargs):
        if src == first:
            (root / src).unlink()
            (root / src).write_bytes(b"replacement")
        move(store, src, dst, **kwargs)

    monkeypatch.setattr(storage.Storage, "move", race)
    assert (await undo_note_split(config, sid))["state"] == "NEEDS_ATTENTION"
    assert (root / first).read_bytes() == b"replacement"
    assert (root / plan.path).read_bytes() == ORIGINAL


@pytest.mark.parametrize("swap", ["symlink", "directory"])
@pytest.mark.parametrize("named", [False, pytest.param(True, marks=linux_only)])
async def test_swapped_destination_cannot_receive_link_outside_vault(vault, monkeypatch, swap, named):
    if named:
        monkeypatch.setattr(storage, "_confine", lambda fd: False)
    root, config, _ = vault
    folder = root / "destination"
    folder.mkdir()
    outside = root.parent / "outside"
    (root / "Long.md").rename(folder / "Long.md")
    plan = build_plan(config, "destination/Long.md", 22)
    link = os.link

    def swap_folder():
        folder.rename(outside)
        if swap == "symlink":
            folder.symlink_to(outside)
        else:
            folder.mkdir()

    attempted = False

    def swap_after_open(src, dst, **kwargs):
        nonlocal attempted
        if not attempted:
            attempted = True
            if os.name == "nt":
                with pytest.raises(PermissionError):
                    external.submit(swap_folder).result()
            else:
                external.submit(swap_folder).result()
        link(src, dst, **kwargs)

    monkeypatch.setattr(os, "link", swap_after_open)
    with ThreadPoolExecutor(1) as external:
        external.submit(lambda: None).result()  # The external actor runs outside the confined thread.
        result = await apply_note_split(config, plan.path, plan.plan_id, plan.revision, 22)
    if os.name == "nt":
        assert result["state"] == "HUB_COMMITTED"
        assert not outside.exists()
    else:
        assert result["state"] == "NEEDS_ATTENTION"
        assert (outside / "Long.md").read_bytes() == ORIGINAL
        assert list(outside.iterdir()) == [outside / "Long.md"]
        if swap == "directory":
            assert list(folder.iterdir()) == []


async def test_incomplete_preflight_scan_blocks_apply(vault, monkeypatch):
    root, _, _ = vault
    entries = split_transaction._entries

    def fail_once(store):
        monkeypatch.setattr(split_transaction, "_entries", entries)
        raise OSError("Cannot read transaction storage")

    monkeypatch.setattr(split_transaction, "_entries", fail_once)
    with pytest.raises(EditError) as error:
        await apply(vault)
    assert error.value.code == "NEEDS_ATTENTION"
    assert (root / "Long.md").read_bytes() == ORIGINAL and not (root / storage.ROOT).exists()


@pytest.mark.parametrize("budget", [512, 513])
async def test_apply_keeps_pending_ids_discoverable(vault, budget):
    root, config, _ = vault
    config.max_read_response_bytes = budget
    # Four committed IDs and one read-only recovery state need 513 bytes.
    for i in range(4):
        path = f"Short{i}.md"
        (root / path).write_text("Short note.")
        await apply((root, config, build_plan(config, path, 22)))
    pending = get_note_split_status(config)
    pending_plan = (root, config, build_plan(config, "Long.md", 22))
    if budget == 513:
        receipt = await apply(pending_plan)
        result = get_note_split_status(config)
        item = next(item for item in result["splits"] if item["split_id"] == receipt["split_id"])
        item["state"] = "RECOVERY_BLOCKED_READ_ONLY"
        assert fits(result, budget) and not fits(result, budget - 1)
        return
    with pytest.raises(EditError) as error:
        await apply(pending_plan)
    assert error.value.code == "LIMIT_EXCEEDED"
    assert get_note_split_status(config) == pending
    assert (root / "Long.md").read_bytes() == ORIGINAL


def test_discovery_limit_and_unknown_journal(vault):
    root, config, _ = vault
    journals = root / storage.ROOT
    with storage.Storage(root) as store:
        store.mkdir(storage.ROOT)
    (journals / "never-echo").mkdir()
    for i in range(15):
        (journals / f"{i:032x}").mkdir(mode=0o700)
    result = get_note_split_status(config)
    assert len(result["splits"]) == 15 and "next_cursor" not in result
    assert result["warning"] and "never-echo" not in str(result)
    assert all(item["state"] == "NEEDS_ATTENTION" for item in result["splits"])
    config.max_read_response_bytes = 512
    with pytest.raises(EditError) as error:
        get_note_split_status(config)
    assert error.value.code == "LIMIT_EXCEEDED"
    detail = get_note_split_status(config, result["splits"][0]["split_id"])
    assert detail["advice"] and "source_path" not in detail and "child_count" not in detail
    with pytest.raises(EditError):
        get_note_split_status(config, "../Long.md")


@pytest.mark.parametrize("point", ["first_child", "handoff", "hub", "restored", "quarantined", "deleting"])
@pytest.mark.parametrize("legacy_cross_folder", [False, True])
async def test_resume_after_crash(vault, monkeypatch, point, legacy_cross_folder):
    root, config, plan = vault
    if legacy_cross_folder:
        (root / "children").mkdir()
        plan = _build_plan(config, plan.path, 22, version=1, destination_folder="children")
    publish, move, remove = storage.Storage.publish, storage.Storage.move, storage.Storage.remove

    def interrupted_publish(store, src, dst):
        publish(store, src, dst)
        if point == "first_child" and dst in plan.children or point == "hub" and dst == plan.path:
            raise Crash

    def interrupted_move(store, src, dst, **kwargs):
        move(store, src, dst, **kwargs)
        if (point == "handoff" and dst.endswith("/original") or
                point == "restored" and src.endswith("/original") or
                point == "quarantined" and dst.endswith("/q1")):
            raise Crash

    def interrupted_remove(store, path, **kwargs):
        remove(store, path, **kwargs)
        if point == "deleting":
            raise Crash

    with monkeypatch.context() as patch, pytest.raises(Crash):
        patch.setattr(storage.Storage, "publish", interrupted_publish)
        patch.setattr(storage.Storage, "move", interrupted_move)
        patch.setattr(storage.Storage, "remove", interrupted_remove)
        result = legacy_apply(config, plan) if legacy_cross_folder else await apply(vault)
        sid = result["split_id"]
        if point == "deleting":
            await finalize_note_split(config, sid)
        else:
            await undo_note_split(config, sid)
    recover_note_splits(config)
    config.enable_note_split_apply = False
    first = get_note_split_status(config)
    recover_note_splits(config)
    assert get_note_split_status(config) == first
    if point in ("first_child", "deleting"):
        assert not first["splits"]
    else:
        state = "UNDONE" if point in ("restored", "quarantined") else "HUB_COMMITTED"
        assert first["splits"][0]["state"] == state
    if point in ("restored", "quarantined", "first_child"):
        assert (root / plan.path).read_bytes() == ORIGINAL
        assert not any((root / name).exists() for name in plan.children)
    else:
        assert (root / plan.path).read_bytes() == plan.hub


@pytest.mark.parametrize("phase", ["apply", "rollback", "undo", "finalize"])
@pytest.mark.parametrize("named", [False, True])
def test_crash_at_every_sync(tmp_path, monkeypatch, phase, named):
    """Simulate process loss after each sync boundary, including journal replacement."""
    from some_vault_some_mcp.core import split_transaction as tx

    if named:
        if platform.system() != "Linux":
            pytest.skip("Native storage already uses named stages")
        monkeypatch.setattr(storage, "_confine", lambda fd: False)
    for position in range(1, 300):
        root = tmp_path.resolve() / str(position)
        root.mkdir()
        source = root / "Long.md"
        source.write_bytes(ORIGINAL)
        config = VaultMcpConfig(vault_path=str(root), enable_note_split_apply=True, note_split_grammar="basic-v1")
        plan = build_plan(config, source.name, max_bytes=22)
        assert len(plan.children) == 2
        calls = 0

        def interrupt(fd):
            nonlocal calls
            calls += 1
            if calls == position:
                raise Crash

        def run():
            return storage.confined(config, tx.apply, plan.path, plan.plan_id, plan.revision, 22)

        validate = tx.Transaction.validate

        def fail_validation(self):
            if self.d["count"] == len(plan.children):
                raise EditError("STALE_PLAN", "Simulate an unrelated edit.")
            validate(self)

        with monkeypatch.context() as patch:
            # The end-to-end tests above exercise real fsync. This loop varies interruption order.
            patch.setattr(os, "fsync", lambda fd: None)
            if phase in ("undo", "finalize"):
                sid = run()["split_id"]
            if phase == "rollback":
                patch.setattr(tx.Transaction, "validate", fail_validation)
            patch.setattr(os, "fsync", interrupt)
            try:
                if phase in ("apply", "rollback"):
                    run()
                else:
                    storage.confined(config, tx.change, sid, phase)
            except Crash:
                pass
            except EditError as error:
                assert phase == "rollback" and error.code == "STALE_PLAN"
                break
            else:
                break
        entries = get_note_split_status(config)["splits"]
        before = entries[0]["state"] if entries else None
        if phase == "undo":
            expected = "HUB_COMMITTED" if before == "HUB_COMMITTED" else "UNDONE"
        elif phase == "finalize":
            expected = "HUB_COMMITTED" if before == "HUB_COMMITTED" else None
        elif before == "NEEDS_ATTENTION":
            assert not (root / storage.ROOT / entries[0]["split_id"] / "journal.json").exists()
            expected = "NEEDS_ATTENTION"
        elif phase in ("apply", "rollback") and any(
                file.stat().st_size == 0 for file in (root / storage.ROOT).glob("*/*")
                if file.is_file()):
            # A named stage can exist before its intended bytes are durable.
            # Recovery preserves it because the recorded revision is unproven.
            expected = "NEEDS_ATTENTION"
        elif phase == "apply" and (not source.exists() or source.read_bytes() == plan.hub):
            expected = "HUB_COMMITTED"
        else:
            expected = None
        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", lambda fd: None)
            recover_note_splits(config)
            status = get_note_split_status(config)
            recover_note_splits(config)
            assert get_note_split_status(config) == status
            assert "warning" not in status, (phase, position, status)
            states = [item["state"] for item in status["splits"]]
            assert states == ([expected] if expected else []), (phase, position, status)
            committed = expected == "HUB_COMMITTED" or phase == "finalize"
            assert source.read_bytes() == (plan.hub if committed else ORIGINAL)
            for child, raw in plan.children.items():
                if committed:
                    assert (root / child).read_bytes() == raw
                else:
                    assert not (root / child).exists()
            if expected is None and phase in ("apply", "rollback"):
                assert run()["state"] == "HUB_COMMITTED"
    else:
        pytest.fail("Fault injection did not reach an uninterrupted run")


@linux_only
async def test_unsupported_confinement_and_stale_plan(vault, monkeypatch):
    root, config, _ = vault
    with monkeypatch.context() as patch:
        patch.setattr(storage, "_confine", lambda fd: storage.unsupported())
        with pytest.raises(EditError) as error:
            await apply(vault)
        assert error.value.code == "UNSUPPORTED_FILESYSTEM"
    (root / "New.md").write_text("unrelated edit")
    with pytest.raises(EditError) as error:
        await apply(vault)
    assert error.value.code == "STALE_PLAN"
    assert not (root / storage.ROOT).exists()


@posix_only
async def test_read_only_recovery_visible(vault, monkeypatch):
    root, config, _ = vault
    publish = storage.Storage.publish

    def crash(store, stage, path):
        publish(store, stage, path)
        raise Crash

    with monkeypatch.context() as patch, pytest.raises(Crash):
        patch.setattr(storage.Storage, "publish", crash)
        await apply(vault)
    folder = next((root / storage.ROOT).iterdir())
    folder.chmod(0o500)
    try:
        if os.access(folder, os.W_OK):
            pytest.skip("Current account bypasses directory permission checks")
        recover_note_splits(config)
        assert get_note_split_status(config)["splits"][0]["state"] == "RECOVERY_BLOCKED_READ_ONLY"
    finally:
        folder.chmod(0o700)
    recover_note_splits(config)
    assert not get_note_split_status(config)["splits"]


async def test_single_vault_detachment_lookup_preview_and_finalize(vault):
    from some_vault_some_mcp.core.note_navigation import find_in_note
    from some_vault_some_mcp.notes.edit import edit_note
    from some_vault_some_mcp.tools.write import append_to_note

    root, config, plan = vault
    sid = (await apply(vault))["split_id"]
    child = next(iter(plan.children))
    await append_to_note(config.vault_path, child, "added text")
    hit = find_in_note(config.vault_path, child, "added text")
    assert hit["matches"]
    preview = await edit_note(config.vault_path, child, "added text", "edited", dry_run=True)
    assert preview["kind"] == "preview"
    with pytest.raises(EditError) as error:
        await undo_note_split(config, sid)
    assert error.value.code == "OUTPUT_CHANGED"
    assert (await finalize_note_split(config, sid))["state"] == "FINALIZED"
    assert (root / child).read_bytes().endswith(b"added text")


async def test_scan_limit_rechecked_before_undo(vault):
    root, config, plan = vault
    sid = (await apply(vault))["split_id"]
    peak = max(len(plan.original), len(plan.hub)) + sum(map(len, plan.children.values()))
    config.split_scan_max_file_bytes = config.split_scan_max_total_bytes = peak - 1
    with pytest.raises(EditError) as error:
        await undo_note_split(config, sid)
    assert error.value.code == "SCAN_INCOMPLETE"
    assert get_note_split_status(config, sid)["state"] == "HUB_COMMITTED"
    assert (root / plan.path).read_bytes() == plan.hub
    config.split_scan_max_total_bytes = peak
    assert (await undo_note_split(config, sid))["state"] == "UNDONE"


async def test_external_source_write_at_handoff(vault, monkeypatch):
    root, config, plan = vault
    move = storage.Storage.move
    with _late_writer(root / plan.path) as writer:
        def race(store, src, dst, **kwargs):
            move(store, src, dst, **kwargs)
            if src == plan.path:
                writer.write(b"late write")
                writer.flush()

        monkeypatch.setattr(storage.Storage, "move", race)
        result = await apply(vault)
    assert result["state"] == "NEEDS_ATTENTION"
    journal = root / storage.ROOT / result["split_id"]
    assert (journal / "original").read_bytes() == ORIGINAL + b"late write"
    assert (journal / "backup").read_bytes() == ORIGINAL


async def test_repeated_cancellation_waits_for_worker(vault, monkeypatch):
    import asyncio
    import threading

    _, config, _ = vault
    entered, release = threading.Event(), threading.Event()
    publish = storage.Storage.publish

    def pause(store, stage, path):
        entered.set()
        assert release.wait(5)
        publish(store, stage, path)

    monkeypatch.setattr(storage.Storage, "publish", pause)
    request = asyncio.create_task(apply(vault))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        for _ in range(2):
            request.cancel()
            await asyncio.sleep(0)
            assert not request.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert get_note_split_status(config)["splits"][0]["state"] == "HUB_COMMITTED"


@pytest.mark.parametrize("failure", ["attached", "replacement", "reoccupied", "changed_slot"])
async def test_restore_revalidates_every_child_before_cleanup(vault, monkeypatch, failure):
    root, config, plan = vault
    sid = (await apply(vault))["split_id"]
    first, last = [root / name for name in plan.children]
    journal = root / storage.ROOT / sid
    move = storage.Storage.move
    stop = {"attached": "/q0", "replacement": "/Long.md",
            "reoccupied": "/q1", "changed_slot": "/q1"}[failure]

    def interrupted(store, src, dst, **kwargs):
        move(store, src, dst, **kwargs)
        if ("/" + dst).endswith(stop):
            raise Crash

    with monkeypatch.context() as patch, pytest.raises(Crash):
        patch.setattr(storage.Storage, "move", interrupted)
        await undo_note_split(config, sid)
    if failure == "attached":
        assert not (root / plan.path).exists()
        last.write_bytes(b"late edit")
    elif failure == "replacement":
        last.unlink()
        last.write_text(f"[keep]({first.name})")
    elif failure == "reoccupied":
        first.write_text(f"[keep]({last.name})")
    else:
        (journal / "q1").write_bytes(b"late edit")
    for _ in range(2):
        recover_note_splits(config)
        assert get_note_split_status(config, sid)["state"] == "NEEDS_ATTENTION"
        assert (root / plan.path).read_bytes() == ORIGINAL
        assert last.exists()
        if failure in ("attached", "replacement"):
            assert first.read_bytes() == plan.children[first.name]
        if failure == "reoccupied":
            assert first.read_text() == f"[keep]({last.name})"


@pytest.mark.parametrize("stop", ["marker", "empty_removed", "next"])
@posix_only
async def test_read_only_journal_progress_remains_discoverable(vault, monkeypatch, stop):
    root, config, plan = vault
    sid = (await apply(vault))["split_id"]
    journals = root / storage.ROOT
    folder = journals / sid
    move, remove = storage.Storage.move, storage.Storage.remove

    def interrupted_move(store, src, dst, **kwargs):
        if stop == "next" and src.endswith("/next"):
            raise Crash
        move(store, src, dst, **kwargs)
        if stop == "marker" and dst.endswith(".done-" + sid):
            raise Crash

    def interrupted_remove(store, path, **kwargs):
        remove(store, path, **kwargs)
        if stop == "empty_removed" and path.endswith("/" + sid):
            raise Crash

    with monkeypatch.context() as patch, pytest.raises(Crash):
        patch.setattr(storage.Storage, "move", interrupted_move)
        patch.setattr(storage.Storage, "remove", interrupted_remove)
        await finalize_note_split(config, sid)
    protected = folder if stop == "next" else journals
    protected.chmod(0o500)
    try:
        if os.access(protected, os.W_OK):
            pytest.skip("Current account bypasses directory permission checks")
        recover_note_splits(config)
        discovery = get_note_split_status(config)
        assert "warning" not in discovery
        assert discovery["splits"] == [{"split_id": sid, "state": "RECOVERY_BLOCKED_READ_ONLY"}]
        detail = get_note_split_status(config, sid)
        assert detail["state"] == "RECOVERY_BLOCKED_READ_ONLY"
        assert detail["source_path"] == plan.path and detail["child_count"] == len(plan.children)
        assert ("backup" in detail) == (stop == "next")
    finally:
        protected.chmod(0o700)
    recover_note_splits(config)
    assert not get_note_split_status(config)["splits"]


async def test_started_undo_scan_failure_is_sticky(vault, monkeypatch):
    root, config, plan = vault
    sid = (await apply(vault))["split_id"]
    move = storage.Storage.move
    canvas = root / "broken.canvas"

    def insert_broken_canvas(store, src, dst, **kwargs):
        move(store, src, dst, **kwargs)
        if dst == plan.path:
            canvas.write_text("{")

    monkeypatch.setattr(storage.Storage, "move", insert_broken_canvas)
    result = await undo_note_split(config, sid)
    assert result["kind"] == "error" and result["code"] == "NEEDS_ATTENTION"
    assert result["split_id"] == sid
    canvas.write_text('{"nodes": [], "edges": []}')
    for _ in range(2):
        recover_note_splits(config)
        assert get_note_split_status(config, sid)["state"] == "NEEDS_ATTENTION"
        assert (root / plan.path).read_bytes() == plan.original
        for name, expected in plan.children.items():
            assert (root / name).read_bytes() == expected


@pytest.mark.parametrize("exclude_on_restart", [False, True])
async def test_recovery_isolates_recreated_directories(vault, monkeypatch, exclude_on_restart):
    from some_vault_some_mcp.vault.paths import configure_excluded_dirs
    from some_vault_some_mcp.core import split_transaction as tx

    root, config, _ = vault
    folder = root / "notes"
    folder.mkdir()
    source = folder / "Long.md"
    (root / "Long.md").rename(source)
    ids = iter(["1" * 32, "2" * 32])
    monkeypatch.setattr(tx.secrets, "token_hex", lambda n: next(ids))
    first = await apply((root, config, build_plan(config, "notes/Long.md", max_bytes=22)))
    assert (await undo_note_split(config, first["split_id"]))["state"] == "UNDONE"
    folder.rename(root / "old")
    folder.mkdir()
    source.write_bytes(ORIGINAL + b"Second generation.")
    plan = build_plan(config, "notes/Long.md", max_bytes=22)

    def interrupt(self):
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(tx.Transaction, "commit", interrupt)
        with pytest.raises(Crash):
            await apply((root, config, plan))
    assert not source.exists()
    if exclude_on_restart:
        config.excluded_dirs = ["notes"]
        configure_excluded_dirs(config.excluded_dirs)
    assert get_note_split_status(config, "2" * 32)["state"] == "SOURCE_MOVED"
    for _ in range(2):
        recover_note_splits(config)
        assert source.read_bytes() == plan.hub
        assert (root / "old/Long.md").read_bytes() == ORIGINAL
        assert get_note_split_status(config, "2" * 32)["state"] == "HUB_COMMITTED"
        assert get_note_split_status(config, first["split_id"])["state"] == "UNDONE"


@pytest.mark.parametrize("failure", ["root", "journal", "crash"])
async def test_split_mkdir_failure_retires_only_proven_empty_intent(vault, tmp_path, monkeypatch, failure):
    root, config, plan = vault
    monkeypatch.setenv("VAULT_LOCK_DIR", str(tmp_path / "locks"))
    config.active.identity = root.stat()
    mkdir = storage.Storage.mkdir

    def fail(store, path):
        if failure == "root" and path == storage.ROOT:
            raise PermissionError(errno.EACCES, "transaction directory denied")
        if path.startswith(storage.ROOT + "/"):
            if failure == "crash":
                raise Crash
            raise OSError(errno.ENOSPC, "transaction directory full")
        mkdir(store, path)

    with closing(RootLock(root, shared=False)) as lock:
        config.active.lock = lock
        with lock.operation(write=True), monkeypatch.context() as patch:
            patch.setattr(storage.Storage, "mkdir", fail)
            with pytest.raises(Crash if failure == "crash" else EditError):
                await apply(vault)
    assert (root / plan.path).read_bytes() == ORIGINAL
    assert not any((root / path).exists() for path in plan.children)
    with closing(RootLock(root, shared=False)) as lock:
        config.active.lock = lock
        if failure == "crash":
            with pytest.raises(ValueError, match="ownership"):
                with lock.operation(write=True):
                    pytest.fail("missing crash evidence was accepted")
            assert len(lock.ids) == 1
        else:
            with lock.operation(write=True):
                assert not lock.ids
                assert (await apply(vault))["state"] == "HUB_COMMITTED"


@linux_only
async def test_unsupported_anonymous_files_leave_no_journal(vault, monkeypatch):
    import errno

    root, config, _ = vault
    original_open = os.open

    def no_tmpfile(path, flags, *args, **kwargs):
        if flags & os.O_TMPFILE == os.O_TMPFILE:
            raise OSError(errno.EOPNOTSUPP, "Anonymous files unavailable")
        return original_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", no_tmpfile)
        with pytest.raises(EditError) as error:
            await apply(vault)
        assert error.value.code == "UNSUPPORTED_FILESYSTEM"
    assert not get_note_split_status(config)["splits"]
    assert (root / "Long.md").read_bytes() == ORIGINAL
    assert (await apply(vault))["state"] == "HUB_COMMITTED"


async def test_existing_journal_survives_index_exclusions(vault):
    from some_vault_some_mcp.vault.paths import configure_excluded_dirs

    root, config, _ = vault
    (root / "notes").mkdir()
    (root / "Long.md").rename(root / "notes/Long.md")
    plan = build_plan(config, "notes/Long.md", max_bytes=22)
    sid = (await apply((root, config, plan)))["split_id"]
    configure_excluded_dirs(["notes"])
    recover_note_splits(config)
    detail = get_note_split_status(config, sid)
    assert detail["source_path"] == plan.path and detail["child_count"] == len(plan.children)
    assert (await undo_note_split(config, sid))["state"] == "UNDONE"
    assert (await finalize_note_split(config, sid))["state"] == "FINALIZED"
    with pytest.raises(EditError, match="allowed note names"):
        build_plan(config, plan.path)


@pytest.mark.parametrize("detached", [False, True])
async def test_large_edited_child_finalize(vault, detached):
    root, config, plan = vault
    sid = (await apply(vault))["split_id"]
    child = root / next(iter(plan.children))
    child.write_bytes(b"X" * (config.max_source_bytes + 1))
    if detached:
        child.unlink()
        child.write_text("replacement")
        assert (await finalize_note_split(config, sid))["state"] == "NEEDS_ATTENTION"
        assert (root / storage.ROOT / sid / "o1").stat().st_size > config.max_source_bytes
        assert child.read_text() == "replacement"
    else:
        assert get_note_split_status(config, sid)["state"] == "HUB_COMMITTED"
        with pytest.raises(EditError) as error:
            await undo_note_split(config, sid)
        assert error.value.code == "OUTPUT_CHANGED"
        assert (await finalize_note_split(config, sid))["state"] == "FINALIZED"
        assert child.read_bytes() == b"X" * (config.max_source_bytes + 1)


@pytest.mark.parametrize("undo", [False, True])
async def test_failed_finalize_is_not_a_success_receipt(vault, monkeypatch, undo):
    import errno

    root, config, _ = vault
    sid = (await apply(vault))["split_id"]
    if undo:
        await undo_note_split(config, sid)

    def no_space(*args):
        raise OSError(errno.ENOSPC, "Out of space")

    with monkeypatch.context() as patch:
        patch.setattr(storage.Storage, "create", no_space)
        with pytest.raises(EditError) as exc:
            await finalize_note_split(config, sid)
        assert exc.value.code == "SPLIT_FAILED"
    detail = get_note_split_status(config, sid)
    assert detail["state"] == ("UNDONE" if undo else "HUB_COMMITTED")
    assert (root / detail["backup"]).read_bytes() == ORIGINAL
    assert (await finalize_note_split(config, sid))["state"] == "FINALIZED"


async def test_status_omits_long_child_paths_from_legacy_journal(vault):
    root, config, _ = vault
    folder = "x" * 240
    (root / folder).mkdir()
    plan = _build_plan(config, "Long", 22, version=1, destination_folder=folder)
    sid = legacy_apply(config, plan)["split_id"]
    config.max_read_response_bytes = 512
    detail = get_note_split_status(config, sid)
    assert fits(detail, 512) and "backup" in detail and "advice" in detail
    assert detail["source_path"] == plan.path and detail["child_count"] == len(plan.children)
    assert "paths" not in detail and "next_cursor" not in detail


@pytest.mark.parametrize("undo", [False, True])
@pytest.mark.parametrize("persistent", [False, True])
async def test_recovery_syncs_visible_source_before_success(vault, monkeypatch, undo, persistent):
    import errno

    root, config, _ = vault
    source = root / "Long.md"
    plan = build_plan(config, source.name, 22)

    async def publish():
        return await apply_note_split(config, source.name, plan.plan_id, plan.revision, 22)

    if undo:
        sid = (await publish())["split_id"]
    expected = ORIGINAL if undo else plan.hub
    sync = storage.Storage.sync
    attempts = 0

    def fail_after_move(fd):
        nonlocal attempts
        if os.path.samestat(storage.Storage.parent_stat(fd), root.stat()) and source.exists() and source.read_bytes() == expected:
            attempts += 1
            if persistent or attempts == 1:
                raise OSError(errno.EIO, "directory sync failed")
        sync(fd)

    monkeypatch.setattr(storage.Storage, "sync", staticmethod(fail_after_move))
    receipt = await undo_note_split(config, sid) if undo else await publish()
    assert attempts >= 2
    assert source.read_bytes() == expected
    if persistent:
        assert receipt["state"] == "NEEDS_ATTENTION"
        assert (root / storage.ROOT / receipt["split_id"] / "backup").read_bytes() == ORIGINAL
    else:
        assert receipt["state"] == ("UNDONE" if undo else "HUB_COMMITTED")


@posix_only
async def test_read_only_child_folder_blocks_undo_recovery(vault):
    root, config, _ = vault
    children = root / "children"
    children.mkdir()
    plan = _build_plan(config, "Long.md", 22, version=1, destination_folder="children")
    sid = legacy_apply(config, plan)["split_id"]
    children.chmod(0o500)
    try:
        if os.access(children, os.W_OK):
            pytest.skip("Current account bypasses directory permission checks")
        assert (await undo_note_split(config, sid))["state"] == "RECOVERY_BLOCKED_READ_ONLY"
        recover_note_splits(config)
        assert get_note_split_status(config)["splits"][0]["state"] == "RECOVERY_BLOCKED_READ_ONLY"
        assert get_note_split_status(config, sid)["state"] == "RECOVERY_BLOCKED_READ_ONLY"
    finally:
        children.chmod(0o700)
    recover_note_splits(config)
    assert get_note_split_status(config, sid)["state"] == "UNDONE"


async def test_unapplied_v1_handle_requires_replanning(vault):
    root, config, plan = vault
    legacy = _build_plan(config, plan.path, 22, version=1)
    with pytest.raises(EditError) as error:
        await apply_note_split(config, legacy.path, legacy.plan_id, legacy.revision, 22)
    assert error.value.code == "STALE_PLAN"
    assert list(root.iterdir()) == [root / plan.path]
    assert (root / plan.path).read_bytes() == ORIGINAL


async def test_recovery_rejects_mismatched_storage_witness(vault, monkeypatch):
    from some_vault_some_mcp.core import split_transaction as tx

    root, config, _ = vault
    move = storage.Storage.move

    def interrupt(store, source, destination, **kwargs):
        move(store, source, destination, **kwargs)
        if destination.endswith("/original"):
            raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(storage.Storage, "move", interrupt)
        with pytest.raises(Crash):
            await apply(vault)
    snapshot = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    with monkeypatch.context() as patch:
        patch.setattr(tx, "root_witness", lambda path: "different-storage")
        recover_note_splits(config)
        assert get_note_split_status(config)["splits"][0]["state"] == "NEEDS_ATTENTION"
        assert {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()} == snapshot
    recover_note_splits(config)
    assert get_note_split_status(config)["splits"][0]["state"] == "HUB_COMMITTED"


@pytest.mark.skipif(os.name != "nt", reason="Windows file sharing")
async def test_source_sharing_conflict_leaves_original(vault):
    root, config, plan = vault
    source = root / plan.path
    with source.open("rb"):
        with pytest.raises(EditError):
            await apply(vault)
    recover_note_splits(config)
    assert source.read_bytes() == ORIGINAL
    assert not any((root / path).exists() for path in plan.children)
    assert not get_note_split_status(config)["splits"]


def test_staged_creation_matches_native_parent_metadata(vault):
    root, _, _ = vault
    fd = os.open(root / "native.md", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(b"native")

    with storage.Storage(root) as store:
        store.mkdir(storage.ROOT)
        metadata = store.metadata_for_create(store.fd)
        native = store.metadata("native.md")
        if os.name == "nt":
            # ID marks an inherited ACE without changing its access on this file.
            # The published ACL must still preserve the exact staged descriptor below.
            assert {**metadata, "security": metadata["security"].replace(";ID;", ";;")} == {
                **native, "security": native["security"].replace(";ID;", ";;")
            }
        else:
            assert metadata == native
        stage = f"{storage.ROOT}/stage"
        store.create(stage, b"staged", metadata=metadata)
        store.move(stage, "published.md")
        assert store.metadata("published.md") == metadata
    assert (root / "published.md").read_bytes() == b"staged"


async def test_terminal_only_recovery_retires_pending_owner_after_evidence(vault):
    root, config, _ = vault
    transactions = root / storage.ROOT

    class Owner:
        pending = None

        def begin(self, split_id):
            assert not transactions.exists()
            self.pending = split_id

        def finish(self, split_id):
            assert (transactions / f".done-{split_id}").is_file()
            if self.pending is not None:
                assert self.pending == split_id
                self.pending = None
                raise Crash

    config.active.lock = Owner()
    sid = (await apply(vault))["split_id"]
    with pytest.raises(Crash):
        await finalize_note_split(config, sid)
    marker = transactions / f".done-{sid}"
    assert marker.exists()
    with storage.Storage(root) as store:
        store.mkdir(f"{storage.ROOT}/{'0' * 32}")
    recover_note_splits(config)
    assert marker.exists()
    (transactions / ("0" * 32)).rmdir()
    recover_note_splits(config)
    recover_note_splits(config)
    assert not list(transactions.iterdir())



async def test_transient_handoff_error_finishes_hub(vault, monkeypatch):
    import errno

    root, config, plan = vault
    move = storage.Storage.move

    def interrupted(store, src, dst, **kwargs):
        move(store, src, dst, **kwargs)
        if dst.endswith("/original"):
            raise OSError(errno.EIO, "Interrupted original handoff")

    monkeypatch.setattr(storage.Storage, "move", interrupted)
    result = await apply(vault)
    assert result["state"] == "HUB_COMMITTED"
    assert (root / plan.path).read_bytes() == plan.hub
    assert (root / storage.ROOT / result["split_id"] / "original").read_bytes() == ORIGINAL
    recover_note_splits(config)
    assert get_note_split_status(config, result["split_id"])["state"] == "HUB_COMMITTED"


@pytest.mark.parametrize("folder_first", [False, True])
async def test_terminal_sync_failure_preserves_owner(vault, monkeypatch, folder_first):
    import errno

    root, config, _ = vault
    transactions = root / storage.ROOT
    move = storage.Storage.move
    sync = storage.Storage.sync

    class Owner:
        pending = None

        def begin(self, split_id):
            self.pending = split_id

        def finish(self, split_id):
            assert self.pending == split_id
            self.pending = None

    config.active.lock = Owner()
    sid = (await apply(vault))["split_id"]
    marker = transactions / f".done-{sid}"

    def interrupted(store, src, dst, **kwargs):
        move(store, src, dst, **kwargs)
        if dst.endswith(f".done-{sid}"):
            raise Crash

    with monkeypatch.context() as patch, pytest.raises(Crash):
        patch.setattr(storage.Storage, "move", interrupted)
        await finalize_note_split(config, sid)

    blocked = transactions / sid if folder_first else transactions

    def fail_sync(parent):
        if os.path.samestat(storage.Storage.parent_stat(parent), blocked.stat()):
            raise OSError(errno.EIO, "Terminal directory sync failed")
        sync(parent)

    with monkeypatch.context() as patch:
        patch.setattr(storage.Storage, "sync", staticmethod(fail_sync))
        recover_note_splits(config)
        assert marker.is_file() and config.active.lock.pending == sid
    recover_note_splits(config)
    assert not marker.exists() and config.active.lock.pending is None


@pytest.mark.parametrize("operation", ["move-source", "move-destination", "remove"])
@posix_only
def test_mutation_refuses_already_displaced_parent(vault, operation):
    root, _, _ = vault
    (root / "source").mkdir()
    (root / "target").mkdir()
    (root / "source/file").write_bytes(b"original")
    outside = root.parent / "outside"
    with storage.Storage(root) as store:
        with store.directory("source") as src, store.directory("target") as dst:
            name = "target" if operation == "move-destination" else "source"
            (root / name).rename(outside)
            (root / name).mkdir()
            with pytest.raises(EditError):
                if operation == "remove":
                    store.remove_at(src, "file")
                else:
                    store.move_at(src, "file", dst, "file")
    if operation == "move-destination":
        assert (root / "source/file").read_bytes() == b"original"
        assert not list(outside.iterdir())
    else:
        assert (outside / "file").read_bytes() == b"original"


def test_windows_hydrated_tag_keeps_supported_attributes_and_refuses_pin_loss():
    import stat
    from types import SimpleNamespace

    note = SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=0x420, st_reparse_tag=0x9000001A)
    assert storage._windows_write_attributes(note) == 0x20
    note.st_file_attributes |= 0x80000  # User requested an always-local file.
    assert storage._plain(note)
    with pytest.raises(EditError) as error:
        storage._windows_write_attributes(note)
    assert error.value.code == "UNSUPPORTED_FILESYSTEM"
    note.st_file_attributes |= 0x1000  # Offline
    assert not storage._plain(note)


def test_mac_acl_inheritance_for_regular_files():
    inherited = (
        "!#acl 1\n"
        "user:00112233-4455-6677-8899-AABBCCDDEEFF:::allow,file_inherit,limit_inherit:read,write\n"
        "group:00112233-4455-6677-8899-001122334455:::deny,directory_inherit:delete\n"
    )
    assert storage._mac_inherited_acl(inherited) == (
        "!#acl 1\nuser:00112233-4455-6677-8899-AABBCCDDEEFF:::allow,inherited:read,write\n"
    )
