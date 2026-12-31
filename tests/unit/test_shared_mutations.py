"""Shared transaction authorization and recovery on a disposable vault."""

import errno
import os
from contextlib import closing
from types import SimpleNamespace

import pytest

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.core.note_source import EditError
from some_vault_some_mcp.mcp.responses import fits
from some_vault_some_mcp.vault.ownership import RootLock
from some_vault_some_mcp.core.split_storage import ROOT, Storage
from some_vault_some_mcp.core.split_transaction import managed_link
from some_vault_some_mcp.transactions.handlers import delete_shared, mutate
from some_vault_some_mcp.transactions.move import start_move
from some_vault_some_mcp.transactions.recovery import needs_recovery, outstanding, recover_shared
from some_vault_some_mcp.tools.split import durable_call
from some_vault_some_mcp.vault.storage import checked_path, logical_path
from some_vault_some_mcp.tools.write import move_note


ALL = frozenset(("read", "discover", "create", "edit", "delete_soft", "move", "share", "operator"))


class Crash(BaseException):
    pass


class View:
    def __init__(self, root, state_dir):
        self.root = root
        self.state_dir = state_dir
        self.vault = "work"
        self.identity = "owner"
        self.case_sensitive = True
        self.config = VaultMcpConfig(vault_path=str(root), excluded_dirs=["unlisted"], shared_vault="work")
        self.names = {"get_note_split_status": "split_report", "undo_note_split": "reverse_split"}
        self.budget = 490
        self.grants = {("owner", "/"): ALL, ("guest", "/"): frozenset()}
        self.policy = SimpleNamespace(identities=["owner", "guest"], actions=self.effective_actions,
                                      action_bounds=self.action_bounds)

    def action_bounds(self, identity, vault, rel):
        actions = self.effective_actions(identity, vault, rel)
        return actions, actions

    def ensure_available(self):
        assert self.root.is_dir()

    def path(self, rel, **kwargs):
        return checked_path(self.config, rel, **kwargs)

    def effective_actions(self, identity, vault, rel):
        assert vault == self.vault
        return self.grants.get((identity, rel), self.grants[identity, "/"])

    def actions(self, rel, *, strict_read=False):
        return self.effective_actions(self.identity, self.vault, rel if rel == "/" else logical_path(rel))

    def visible(self, rel):
        return "read" in self.actions(rel)

    def require(self, rel, *actions):
        if not self.actions(rel).issuperset(actions):
            raise ValueError("NOT_FOUND")

    def listed(self, rel):
        return "unlisted" not in rel.split("/")


@pytest.fixture
def view(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    return View(root, tmp_path / "work" / "state")


@pytest.mark.parametrize("before,after,needs_share", [
    ({"discover"}, {"discover", "read"}, True),
    (set(), {"discover"}, True),
    ({"discover", "read"}, {"discover"}, False),
    ({"discover", "read"}, {"discover", "read"}, False),
])
async def test_move_compares_each_read_and_discovery_audience(view, before, after, needs_share):
    (view.root / "Source.md").write_text("source")
    view.grants["owner", "/"] = ALL - {"share"}
    view.grants["guest", "Source.md"] = before
    view.grants["guest", "Dest.md"] = after
    args = {"old_path": "Source", "new_path": "Dest"}
    if needs_share:
        with pytest.raises(ValueError, match="NOT_FOUND"):
            await mutate(view, "move_note", args)
        assert not (view.root / ROOT).exists()
        view.grants["owner", "Source.md"] = ALL
    assert await mutate(view, "move_note", args) == {"moved": True}


async def test_move_listing_audience_opt_out_and_private_referrers(view):
    root = view.root
    for folder in ("unlisted", "Private"):
        (root / folder).mkdir()
    (root / "unlisted" / "Old.md").write_text("[[unlisted/Old|self]]")
    (root / "Private" / "Ref.md").write_text("prefix ![[unlisted/Old#anchor|alias]] suffix")
    view.grants["owner", "/"] = ALL - {"share", "operator"}
    view.grants["owner", "Private/Ref.md"] = frozenset()
    args = {"old_path": "unlisted/Old", "new_path": "New"}
    with pytest.raises(ValueError, match="NOT_FOUND"):
        await mutate(view, "move_note", args)
    view.grants["owner", "unlisted/Old.md"] = ALL
    with pytest.raises(ValueError, match="NOT_FOUND"):
        await mutate(view, "move_note", {**args, "update_links": False})
    assert await mutate(view, "move_note", args) == {"moved": True}
    assert (root / "New.md").read_text() == "[[New|self]]"
    assert (root / "Private" / "Ref.md").read_text() == "prefix ![[New#anchor|alias]] suffix"


async def test_move_uses_full_vault_resolution(view):
    root = view.root
    for folder in ("inbox", "Public"):
        (root / folder).mkdir()
    (root / "Work.md").write_text("hidden")
    (root / "Public" / "Work.md").write_text("public")
    (root / "inbox" / "idea.md").write_text("idea")
    ref = root / "inbox" / "ref.md"
    ref.write_text("[[Work]]")
    view.grants["owner", "Work.md"] = frozenset()
    assert await mutate(view, "move_note", {"old_path": "inbox/idea", "new_path": "inbox/Work"}) == {"moved": True}
    assert ref.read_text() == "[[Work]]"


async def test_move_reads_unrelated_note_without_requesting_replacement_metadata(view, monkeypatch):
    root = view.root
    (root / "A.md").write_bytes(b"source")
    (root / "Ref.md").write_bytes(b"[[A]]")
    (root / "Synced.md").write_bytes(b"locally available note")
    metadata = Storage.metadata_at

    def read_metadata(store, parent, leaf):
        if leaf == "Synced.md":
            raise EditError("UNSUPPORTED_FILESYSTEM", "Replacement attributes are unavailable.")
        return metadata(store, parent, leaf)

    monkeypatch.setattr(Storage, "metadata_at", read_metadata)
    assert await mutate(view, "move_note", {"old_path": "A", "new_path": "B"}) == {"moved": True}
    assert (root / "Ref.md").read_bytes() == b"[[B]]"
    assert (root / "Synced.md").read_bytes() == b"locally available note"


@pytest.mark.parametrize("failure", ["root", "journal", "crash", "artifact"])
async def test_move_mkdir_failure_retires_only_proven_empty_intent(view, tmp_path, monkeypatch, failure):
    root = view.root
    (root / "A.md").write_bytes(b"source")
    monkeypatch.setenv("VAULT_LOCK_DIR", str(tmp_path / "locks"))
    view.config.active.identity = root.stat()
    mkdir = Storage.mkdir

    def fail(store, name):
        if failure == "root" and name == ROOT:
            raise PermissionError(errno.EACCES, "transaction directory denied")
        if name == f"{ROOT}/.move":
            if failure == "crash":
                raise Crash
            if failure == "artifact":
                mkdir(store, name)
            raise OSError(errno.ENOSPC, "transaction directory full")
        mkdir(store, name)

    with closing(RootLock(root, shared=True, state_dir=view.state_dir)) as lock:
        view.config.active.lock = lock
        with lock.operation(write=True), monkeypatch.context() as patch:
            patch.setattr(Storage, "mkdir", fail)
            with pytest.raises(Crash if failure == "crash" else EditError):
                await mutate(view, "move_note", {"old_path": "A", "new_path": "B"})
    assert (root / "A.md").read_bytes() == b"source"
    assert not (root / "B.md").exists()
    with closing(RootLock(root, shared=True, state_dir=view.state_dir)) as lock:
        view.config.active.lock = lock
        if failure == "crash":
            with pytest.raises(ValueError, match="ownership"):
                with lock.operation(write=True):
                    pytest.fail("missing crash evidence was accepted")
            assert lock.ids == {"move"}
        else:
            with lock.operation(write=True):
                if failure == "artifact":
                    assert lock.ids == {"move"}
                    with pytest.raises(EditError):
                        recover_shared(view.config, view.state_dir)
                else:
                    assert not lock.ids
                    assert await mutate(view, "move_note", {"old_path": "A", "new_path": "B"}) == {"moved": True}


async def test_move_recovery_preflights_later_referrer_before_replacing_any(view, monkeypatch):
    root = view.root
    (root / "A.md").write_bytes(b"source")
    first = root / "First.md"
    last = root / "Last.md"
    for ref in (first, last):
        ref.write_bytes(b"[[A]]")
    move = Storage.move

    def crash_after_rename(store, src, dst, **options):
        move(store, src, dst, **options)
        if (src, dst) == ("A.md", "B.md"):
            raise Crash

    with monkeypatch.context() as patch, pytest.raises(Crash):
        patch.setattr(Storage, "move", crash_after_rename)
        await mutate(view, "move_note", {"old_path": "A", "new_path": "B"})
    last.write_bytes(b"external edit")
    journal = root / ROOT / ".move"
    evidence = {entry.name: entry.read_bytes() for entry in journal.iterdir()}
    for _ in range(2):
        with pytest.raises(EditError):
            recover_shared(view.config, view.state_dir)
        assert (root / "B.md").read_bytes() == b"source"
        assert first.read_bytes() == b"[[A]]"
        assert last.read_bytes() == b"external edit"
        assert {entry.name: entry.read_bytes() for entry in journal.iterdir()} == evidence


@pytest.mark.parametrize("interrupt", [
    "before-rename", "after-rename", "referrer", "self", "diverged", "returned-source",
])
async def test_move_restart_repairs_only_committed_changes(view, monkeypatch, interrupt):
    root = view.root
    (root / "A.md").write_text("[[A|self]]")
    (root / "Ref.md").write_text("[[A#anchor]]")
    original_move = Storage.move

    def crash(store, source, target, **kw):
        if interrupt == "before-rename" and (source, target) == ("A.md", "B.md"):
            raise Crash
        original_move(store, source, target, **kw)
        if ((source, target) == ("A.md", "B.md") and interrupt in {"after-rename", "diverged"} or
                source.startswith(f"{ROOT}/.move/repair-") and
                (interrupt, target) in {("referrer", "Ref.md"), ("self", "B.md"),
                                        ("returned-source", "Ref.md")}):
            raise Crash

    with monkeypatch.context() as patch, pytest.raises(Crash):
        patch.setattr(Storage, "move", crash)
        await mutate(view, "move_note", {"old_path": "A", "new_path": "B"})
    assert outstanding(view.config, view.state_dir)
    view.grants["owner", "/"] = frozenset()
    if interrupt == "returned-source":
        (root / "B.md").rename(root / "A.md")
        move = root / ROOT / ".move"
        evidence = {entry.name: entry.read_bytes() for entry in move.iterdir()}
        for _ in range(2):
            with pytest.raises(EditError):
                recover_shared(view.config, view.state_dir)
            assert (root / "A.md").read_text() == "[[A|self]]"
            assert (root / "Ref.md").read_text() == "[[B#anchor]]"
            assert {entry.name: entry.read_bytes() for entry in move.iterdir()} == evidence
        return
    if interrupt == "diverged":
        (root / "Ref.md").write_text("external change")
        with pytest.raises(EditError):
            recover_shared(view.config, view.state_dir)
        assert (root / "Ref.md").read_text() == "external change"
        assert outstanding(view.config, view.state_dir)
        return
    for _ in range(2):
        recover_shared(view.config, view.state_dir)
        assert not outstanding(view.config, view.state_dir)
        if interrupt == "before-rename":
            assert (root / "A.md").read_text() == "[[A|self]]"
            assert (root / "Ref.md").read_text() == "[[A#anchor]]"
            assert not (root / "B.md").exists()
        else:
            assert (root / "B.md").read_text() == "[[B|self]]"
            assert (root / "Ref.md").read_text() == "[[B#anchor]]"
            assert not (root / "A.md").exists()


async def test_move_preserves_case_temporary_when_referrer_diverged(view, monkeypatch):
    root = view.root
    (root / "A.md").write_bytes(b"[[A|self]]")
    ref = root / "Ref.md"
    ref.write_bytes(b"[[A#anchor]]")
    move = Storage.move

    def crash_after_temporary(store, src, dst, **kwargs):
        move(store, src, dst, **kwargs)
        if dst == f"{ROOT}/.move/entry":
            raise Crash

    with monkeypatch.context() as patch, pytest.raises(Crash):
        patch.setattr(Storage, "move", crash_after_temporary)
        await durable_call(view.config, start_move, "A.md", "a.md", True, True, view.vault)
    ref.write_bytes(b"external change")
    with pytest.raises(EditError):
        recover_shared(view.config, view.state_dir)
    assert (root / ROOT / ".move/entry").read_bytes() == b"[[A|self]]"
    assert not (root / "A.md").exists()
    assert ref.read_bytes() == b"external change"


async def test_move_recovers_terminal_only_after_crash(view, monkeypatch):
    root = view.root
    (root / "A.md").write_bytes(b"source")
    move = Storage.move
    pending = set()
    synced = set()

    def finish(identifier):
        assert synced == {ROOT, f"{ROOT}/.move"}
        pending.remove(identifier)

    view.config.active.lock = SimpleNamespace(owner="work-state", begin=pending.add, finish=finish)

    def crash_after_marker(store, src, dst, **kwargs):
        move(store, src, dst, **kwargs)
        if dst == f"{ROOT}/.done-move":
            raise Crash

    with monkeypatch.context() as patch, pytest.raises(Crash):
        patch.setattr(Storage, "move", crash_after_marker)
        await mutate(view, "move_note", {"old_path": "A", "new_path": "B"})
    assert (root / ROOT / ".done-move").is_file()
    assert pending == {"move"}
    directories = {path: (root / path).stat() for path in (ROOT, f"{ROOT}/.move")}
    sync = Storage.sync

    def record_sync(parent):
        sync(parent)
        synced.update(path for path, info in directories.items() if os.path.samestat(Storage.parent_stat(parent), info))

    monkeypatch.setattr(Storage, "sync", staticmethod(record_sync))
    for _ in range(2):
        recover_shared(view.config, view.state_dir)
        assert not pending
        assert not outstanding(view.config, view.state_dir)
        assert (root / "B.md").read_bytes() == b"source"


async def _plan(view, path="A", **kwargs):
    args = {"path": path, "max_bytes": 14}
    return args, await mutate(view, "plan_note_split", {**args, **kwargs})


def _apply_args(args, plan):
    return {**args, "plan_id": plan["plan_id"], "expected_revision": plan["revision"]}


async def test_split_paging_ownership_renamed_status_and_hub_moves(view):
    root = view.root
    folder = root / "project"
    folder.mkdir()
    source = folder / "A.md"
    source.write_text("".join(f"# Topic {i}\n\nBody.\n\n" for i in range(16)))
    args, plan = await _plan(view, "project/A")
    assert plan["applicable"] and plan["undo_available"] and plan["next_cursor"]
    with pytest.raises((ValueError, EditError)):
        await mutate(view, "apply_note_split", {**_apply_args(args, plan), "path": "../A"})
    view.names.clear()
    with pytest.raises(EditError) as error:
        await mutate(view, "apply_note_split", _apply_args(args, plan))
    assert error.value.code == "DISABLED" and not (root / ROOT).exists()
    view.names["get_note_split_status"] = "split_report"
    receipt = await mutate(view, "apply_note_split", _apply_args(args, plan))
    assert receipt["state"] == "HUB_COMMITTED" and fits(receipt, 490)
    detail_args = {"split_id": receipt["split_id"]}
    status = await mutate(view, "get_note_split_status", detail_args)
    assert status["source_path"] == "project/A.md" and status["child_count"] == plan["child_count"]
    assert fits(status, 490) and not {"backup", "paths", "next_cursor"}.intersection(status)
    children = sorted(path.relative_to(root).as_posix() for path in folder.glob("*-part.md"))
    assert len(children) == plan["child_count"] and all(managed_link(view.config, p) for p in children)
    assert not needs_recovery(view.config, view.state_dir)
    assert outstanding(view.config, view.state_dir)
    view.grants["guest", "/"] = ALL
    view.identity = "guest"
    assert (await mutate(view, "get_note_split_status", {}))["splits"] == []
    for operation in ("get_note_split_status", "undo_note_split", "finalize_note_split"):
        with pytest.raises(EditError, match="not found"):
            await mutate(view, operation, {"split_id": receipt["split_id"]})
    view.identity = "owner"
    assert (await mutate(view, "finalize_note_split", {"split_id": receipt["split_id"]}))["state"] == "FINALIZED"
    assert not outstanding(view.config, view.state_dir)
    child = children[0]
    assert await mutate(view, "move_note", {"old_path": child, "new_path": "parts/New child"}) == {"moved": True}
    assert "../parts/New%20child.md" in source.read_text()
    assert await mutate(view, "move_note", {"old_path": "project/A", "new_path": "moved/Hub"}) == {"moved": True}
    hub = (root / "moved" / "Hub.md").read_text()
    assert "../parts/New%20child.md" in hub
    for remaining in children[1:]:
        assert f"../{remaining}" in hub


@pytest.mark.parametrize("broader", [False, True])
async def test_split_compares_full_actions_for_all_identities(view, broader):
    (view.root / "A.md").write_text("temporary")
    view.grants["guest", "A-0001-part.md" if broader else "A.md"] = frozenset({"append"})
    with pytest.raises(EditError, match="preserve path permissions"):
        await _plan(view)


async def test_hidden_blocker_and_policy_change_refuse_split(view):
    source = view.root / "A.md"
    source.write_text("# Topic\n\nBody.\n")
    args, plan = await _plan(view)
    hidden = view.root / ".obsidian"
    hidden.mkdir()
    (hidden / "marker.md").write_text("[[A#marker]]")
    _, blocked = await _plan(view)
    assert blocked["blockers"] == ["SPLIT_REFUSED"] and not blocked["findings"]
    assert "marker" not in str(blocked)
    with pytest.raises(EditError) as error:
        await mutate(view, "apply_note_split", _apply_args(args, plan))
    assert error.value.code == "STALE_PLAN" and not (view.root / ROOT).exists()
    (hidden / "marker.md").unlink()
    view.grants["guest", "A.md"] = frozenset({"append"})
    with pytest.raises(EditError, match="preserve path permissions"):
        await mutate(view, "apply_note_split", _apply_args(args, plan))


@pytest.mark.parametrize("point", ["child", "handoff", "undo", "finalize"])
async def test_split_recovers_recorded_action_after_revocation(view, monkeypatch, point):
    raw = "# Topic\n\nBody.\n"
    source = view.root / "A.md"
    source.write_text(raw)
    args, plan = await _plan(view)
    apply_args = _apply_args(args, plan)
    if point in {"undo", "finalize"}:
        receipt = await mutate(view, "apply_note_split", apply_args)

    publish, move, remove = Storage.publish, Storage.move, Storage.remove

    def publish_and_crash(store, stage, path):
        publish(store, stage, path)
        if path != "A.md":
            raise Crash

    def move_and_crash(store, src, dst, **kwargs):
        move(store, src, dst, **kwargs)
        if point == "handoff" and dst.endswith("/original") or point == "undo" and dst.endswith("/q0"):
            raise Crash

    def remove_and_crash(store, path, **kwargs):
        remove(store, path, **kwargs)
        if path.endswith("/backup"):
            raise Crash

    with monkeypatch.context() as patch, pytest.raises(Crash):
        if point == "child":
            patch.setattr(Storage, "publish", publish_and_crash)
        elif point in {"handoff", "undo"}:
            patch.setattr(Storage, "move", move_and_crash)
        else:
            patch.setattr(Storage, "remove", remove_and_crash)
        if point in {"undo", "finalize"}:
            await mutate(view, f"{point}_note_split", {"split_id": receipt["split_id"]})
        else:
            await mutate(view, "apply_note_split", apply_args)

    assert needs_recovery(view.config, view.state_dir)
    view.grants["owner", "/"] = frozenset()
    for _ in range(2):
        recover_shared(view.config, view.state_dir)
        assert not needs_recovery(view.config, view.state_dir)
        assert (await mutate(view, "get_note_split_status", {}))["splits"] == []
    assert (source.read_text() == raw) == (point in {"child", "undo"})
    view.grants["owner", "/"] = ALL
    statuses = (await mutate(view, "get_note_split_status", {}))["splits"]
    assert [item["state"] for item in statuses] == {"child": [], "handoff": ["HUB_COMMITTED"],
                                                  "undo": ["UNDONE"], "finalize": []}[point]


async def test_shared_split_initial_intent_can_be_retired_before_publication(view, monkeypatch):
    source = view.root / "A.md"
    source.write_text("original")
    args, plan = await _plan(view)
    move = Storage.move

    def crash_before_arming(store, src, dst, **kwargs):
        if src.startswith(f"{ROOT}/.initial-"):
            raise Crash
        return move(store, src, dst, **kwargs)

    with monkeypatch.context() as patch, pytest.raises(Crash):
        patch.setattr(Storage, "move", crash_before_arming)
        await mutate(view, "apply_note_split", _apply_args(args, plan))

    assert needs_recovery(view.config, view.state_dir)
    for _ in range(2):
        recover_shared(view.config, view.state_dir)
        assert not outstanding(view.config, view.state_dir)
        assert source.read_text() == "original"


async def test_move_rejects_unrecoverable_referrer_before_writing(view):
    original = view.root / "A.md"
    original.write_text("source")
    private = view.root / ("Team Notes.md" if os.name == "nt" else "Team: Notes.md")
    private.write_text("[[A|private]]")
    if os.name == "nt":
        # A colon would create an alternate data stream, invisible to the note scan.
        private.with_suffix(".bak").hardlink_to(private)
    view.grants["owner", private.name] = frozenset()

    with pytest.raises(EditError) as error:
        await mutate(view, "move_note", {"old_path": "A", "new_path": "new-folder/B"})

    assert error.value.code == "MOVE_REFUSED"
    assert private.name not in str(error.value)
    assert original.read_text() == "source"
    assert private.read_text() == "[[A|private]]"
    assert not (view.root / "new-folder").exists()
    assert not outstanding(view.config, view.state_dir)


async def test_move_recovery_syncs_already_replaced_referrer_parent(view, monkeypatch):
    (view.root / "A.md").write_text("source")
    private = view.root / "private"
    private.mkdir()
    referrer = private / "referrer.md"
    referrer.write_text("[[A]]")
    before = private.stat()
    sync = Storage.sync

    def crash_after_replacement(parent):
        if os.path.samestat(Storage.parent_stat(parent), before) and referrer.read_text() == "[[B]]":
            raise Crash
        sync(parent)

    with monkeypatch.context() as patch:
        patch.setattr(Storage, "sync", staticmethod(crash_after_replacement))
        with pytest.raises(Crash):
            await mutate(view, "move_note", {"old_path": "A", "new_path": "B"})
        assert referrer.read_text() == "[[B]]"
        assert outstanding(view.config, view.state_dir)

        with pytest.raises(Crash):
            recover_shared(view.config, view.state_dir)
        assert outstanding(view.config, view.state_dir)

    recover_shared(view.config, view.state_dir)
    assert not outstanding(view.config, view.state_dir)
    assert referrer.read_text() == "[[B]]"


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("move_hub", [False, True])
async def test_move_rewrites_first_hub_bullet_after_bom(view, shared, move_hub):
    root = view.root
    hub = root / "Hub.md"
    hub.write_bytes(b"\xef\xbb\xbf- [Part 1](First.md)\r\n- [Part 2](Second.md)\r\n")
    (root / "First.md").write_text("first")
    (root / "Second.md").write_text("second")
    if move_hub:
        old, new = "Hub", "folder/Hub"
        expected_bullets = b"- [Part 1](../First.md)\r\n- [Part 2](../Second.md)\r\n"
        hub = root / "folder" / "Hub.md"
    else:
        old, new = "First", "Renamed"
        expected_bullets = b"- [Part 1](Renamed.md)\r\n- [Part 2](Second.md)\r\n"
    if shared:
        await mutate(view, "move_note", {"old_path": old, "new_path": new})
    else:
        await move_note(str(root), old, new)
    assert hub.read_bytes() == b"\xef\xbb\xbf" + expected_bullets


async def test_split_plan_reports_undo_only_when_registered(view):
    (view.root / "A.md").write_text("source")
    _, plan = await _plan(view)
    assert plan["undo_available"] is True

    del view.names["undo_note_split"]
    _, plan = await _plan(view)
    assert plan["applicable"] is True
    assert plan["undo_available"] is False


def _delete_snapshot(view, path):
    view.config.active.identity = view.root.stat()
    target = view.root / path
    return target.stat(), target.read_bytes()


async def test_shared_delete_preserves_trash_collisions_and_permanent_mode(view):
    folder = view.root / "nested"
    folder.mkdir()
    source = folder / "A.md"
    trash = view.root / ".trash" / "nested"
    for raw in ("first", "second"):
        source.write_text(raw)
        await delete_shared(view, "nested/A.md", _delete_snapshot(view, "nested/A.md"), False)
        assert not source.exists()
    assert (trash / "A.md").read_text() == "first"
    assert sorted(path.read_text() for path in trash.iterdir()) == ["first", "second"]

    source.write_text("permanent")
    await delete_shared(view, "nested/A.md", _delete_snapshot(view, "nested/A.md"), True)
    assert not source.exists()
    assert sorted(path.read_text() for path in trash.iterdir()) == ["first", "second"]


@pytest.mark.parametrize("permanent", [False, True])
async def test_shared_delete_rejects_substitute_root(view, permanent):
    (view.root / "A.md").write_text("source")
    review = _delete_snapshot(view, "A.md")
    original = view.root.rename(view.root.with_name("original"))
    view.root.mkdir()
    (view.root / "A.md").write_text("source")

    with pytest.raises((ValueError, EditError)):
        await delete_shared(view, "A.md", review, permanent)

    assert (original / "A.md").read_text() == "source"
    assert (view.root / "A.md").read_text() == "source"
    assert not (original / ".trash").exists()
    assert not (view.root / ".trash").exists()


@pytest.mark.parametrize("trash_link", [".trash", ".trash/nested"])
async def test_shared_delete_rejects_linked_trash_directories(view, trash_link):
    (view.root / "nested").mkdir()
    source = view.root / "nested" / "A.md"
    source.write_text("source")
    review = _delete_snapshot(view, "nested/A.md")
    outside = view.root.with_name("outside")
    outside.mkdir()
    target = view.root / trash_link
    target.parent.mkdir(exist_ok=True)
    target.symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="INVALID_ARGUMENT"):
        await delete_shared(view, "nested/A.md", review, False)

    assert source.read_text() == "source"
    assert not list(outside.iterdir())


async def test_shared_delete_rejects_replaced_trash_before_publication(view, monkeypatch):
    (view.root / "nested").mkdir()
    source = view.root / "nested" / "A.md"
    source.write_text("source")
    trash = view.root / ".trash" / "nested"
    original = trash.with_name("original")
    original_move = Storage.move

    def replace_trash(store, *args, **kwargs):
        trash.rename(original)
        trash.mkdir()
        original_move(store, *args, **kwargs)

    monkeypatch.setattr(Storage, "move", replace_trash)
    with pytest.raises(EditError, match="Preserve the journal"):
        await delete_shared(view, "nested/A.md", _delete_snapshot(view, "nested/A.md"), False)

    assert source.read_text() == "source"
    assert not list(original.iterdir())
    assert not list(trash.iterdir())


@pytest.mark.parametrize("permanent", [False, True])
async def test_shared_delete_rejects_same_bytes_replacement_at_publication(view, monkeypatch, permanent):
    source = view.root / "A.md"
    source.write_text("source")
    operation = "remove" if permanent else "move"
    deleted = getattr(Storage, operation)

    def replace_source(store, *args, **kwargs):
        source.rename(view.root / "original.md")
        source.write_text("source")
        deleted(store, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Storage, operation, replace_source)
        with pytest.raises(ValueError, match="STALE_REVISION"):
            await delete_shared(view, "A.md", _delete_snapshot(view, "A.md"), permanent)

    assert source.read_text() == "source"
    assert (view.root / "original.md").read_text() == "source"
    assert not (view.root / ".trash" / "A.md").exists()
