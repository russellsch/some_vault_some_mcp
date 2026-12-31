"""Deterministic external saves at the boundary between validation and publication."""

import os

import pytest

from some_vault_some_mcp.search import generations
from some_vault_some_mcp.core import indexer, watcher
from some_vault_some_mcp.core.embeddings import MockProvider
from some_vault_some_mcp.core.note_source import EditError, revision
from some_vault_some_mcp.core.split_storage import ROOT, Storage
from some_vault_some_mcp.transactions.handlers import delete_shared
from some_vault_some_mcp.mcp.server import Gateway
from tests.integration.test_shared_server import setup
from tests.unit.test_shared_mutations import _delete_snapshot, view
from tests.unit.test_split_transaction import ORIGINAL, apply, vault


def external_save(path, content):
    temp = path.with_name(".incoming.tmp")
    temp.write_bytes(content)
    temp.replace(path)


def before_move(monkeypatch, leaf, action):
    move = Storage.move_at

    def interleave(store, src, name, dst, target, **options):
        if target == leaf:
            action()
        return move(store, src, name, dst, target, **options)

    monkeypatch.setattr(Storage, "move_at", interleave)


async def request(setup, tool, **args):
    _, _, data, start = setup
    data["privacy"] = {"excluded_tags": ["private"]}
    if tool == "move_note":
        data["identities"]["user"]["access"]["work"][0]["allow"].append("move")
    with start() as service:
        gateway = Gateway(service, "user", {tool: tool})
        return await gateway.result(tool, args)


async def test_stale_edit_after_same_size_same_mtime_save(setup):
    note = setup[0] / "Inbox.md"
    stamp = note.stat().st_mtime_ns
    token = revision(note.read_bytes())
    external_save(note, b"other")
    os.utime(note, ns=(stamp, stamp))
    result = await request(setup, "edit_note", path=note.name, old_string="other",
                           new_string="lost", expected_revision=token)
    assert result["code"] == "STALE_REVISION"
    assert note.read_bytes() == b"other"


@pytest.mark.parametrize("tool,args", [
    ("edit_note", {"old_string": "prior", "new_string": "mine"}),
    ("prepend_to_note", {"content": "mine"}),
    ("update_frontmatter", {"properties": '{"status":"done"}'}),
])
async def test_late_external_save_survives_replacement(setup, monkeypatch, tool, args):
    note = setup[0] / "Inbox.md"
    before_move(monkeypatch, note.name, lambda: external_save(note, b"other"))
    result = await request(setup, tool, path=note.name, **args)
    assert note.read_bytes() == b"other"
    assert result["code"] == "STALE_REVISION"


@pytest.mark.parametrize("permanent", [False, True])
@pytest.mark.parametrize("disappears", [False, True])
async def test_delete_rechecks_source(view, monkeypatch, permanent, disappears):
    note = view.root / "Inbox.md"
    note.write_bytes(b"prior")

    def change():
        if disappears:
            note.unlink()
        else:
            external_save(note, b"other")

    if permanent:
        remove = Storage.remove_at

        def interleave(store, fd, name, **options):
            if name == note.name:
                change()
            return remove(store, fd, name, **options)

        monkeypatch.setattr(Storage, "remove_at", interleave)
    else:
        before_move(monkeypatch, note.name, change)
    with pytest.raises(EditError) as error:
        await delete_shared(view, note.name, _delete_snapshot(view, note.name), permanent)
    if disappears:
        assert not note.exists()
    else:
        assert note.read_bytes() == b"other"
    assert error.value.code == "STALE_REVISION"
    assert not (note.parent / ".trash" / note.name).exists()


@pytest.mark.parametrize("tool", ["create_note", "move_note"])
async def test_late_destination_is_never_overwritten(setup, monkeypatch, tool):
    root = setup[0]
    target = root / "New.md"
    before_move(monkeypatch, target.name, lambda: external_save(target, b"mine"))
    args = (dict(path=target.name, content="agent") if tool == "create_note"
            else dict(old_path="Inbox", new_path="New"))
    result = await request(setup, tool, **args)
    assert result["kind"] == "error"
    assert target.read_bytes() == b"mine"
    assert (root / "Inbox.md").read_bytes() == b"prior"


async def test_late_referrer_save_preserves_new_bytes_and_move_evidence(setup, monkeypatch):
    root = setup[0]
    ref = root / "Ref.md"
    ref.write_bytes(b"[[Inbox]]")
    before_move(monkeypatch, ref.name, lambda: external_save(ref, b"updated [[Inbox]]"))
    result = await request(setup, "move_note", old_path="Inbox", new_path="New")
    assert ref.read_bytes() == b"updated [[Inbox]]"
    assert result["code"] == "MOVE_RECOVERY_REQUIRED"
    assert (root / "New.md").read_bytes() == b"prior"
    assert (root / ROOT / ".move" / "journal").exists()


@pytest.mark.parametrize("incoming,expected,error", [
    ([b"prior\npeer"], b"prior\npeer\nagent", None),
    ([b"prior\npeer", b"prior\npeer2"], b"prior\npeer2", "STALE_REVISION"),
    ([b"prior\n#private"], b"prior\n#private", "NOT_FOUND"),
    ([b"unrelated"], b"unrelated", "STALE_REVISION"),
])
async def test_append_recomputes_once_and_rechecks_privacy(setup, monkeypatch, incoming, expected, error):
    note = setup[0] / "Inbox.md"
    saves = iter(incoming)

    def publish():
        if (content := next(saves, None)) is not None:
            external_save(note, content)

    before_move(monkeypatch, note.name, publish)
    result = await request(setup, "append_to_note", path=note.name, content="agent")
    assert note.read_bytes() == expected
    if error:
        assert result["code"] == error
    else:
        assert result["appended"]


async def test_late_deletion_does_not_resurrect_note(setup, monkeypatch):
    note = setup[0] / "Inbox.md"
    before_move(monkeypatch, note.name, note.unlink)
    result = await request(setup, "edit_note", path=note.name, old_string="prior", new_string="mine")
    assert not note.exists()
    assert result["code"] == "STALE_REVISION"


async def test_conflict_copy_does_not_block_original_or_bypass_tag_filter(setup):
    root = setup[0]
    conflict = root / "Inbox.sync-conflict-20261224-143022-ABCDEF.md"
    conflict.write_bytes(b"#private\nolder copy")
    assert (await request(setup, "get_note", path=conflict.name))["code"] == "NOT_FOUND"
    result = await request(setup, "append_to_note", path="Inbox", content="agent")
    assert result["appended"]
    assert (root / "Inbox.md").read_bytes() == b"prior\nagent"
    assert conflict.read_bytes() == b"#private\nolder copy"


async def test_uncertain_append_is_never_replayed(setup, monkeypatch):
    note = setup[0] / "Inbox.md"
    move = Storage.move_at

    def after_move(store, src, name, dst, leaf, **options):
        move(store, src, name, dst, leaf, **options)
        if leaf == note.name:
            external_save(note, note.read_bytes() + b"\npeer")

    monkeypatch.setattr(Storage, "move_at", after_move)
    result = await request(setup, "append_to_note", path=note.name, content="agent")
    assert note.read_bytes() == b"prior\nagent\npeer"
    assert result["code"] == "WRITE_OUTCOME_UNCERTAIN"


async def test_split_does_not_replace_incoming_child(vault, monkeypatch):
    root, _, plan = vault
    child = list(plan.children)[-1]
    publish = Storage.publish

    def interleave(store, stage, path):
        if path == child:
            external_save(root / child, b"external")
        return publish(store, stage, path)

    monkeypatch.setattr(Storage, "publish", interleave)
    assert (await apply(vault))["state"] == "NEEDS_ATTENTION"
    assert (root / child).read_bytes() == b"external"
    assert (root / plan.path).read_bytes() == ORIGINAL


def test_index_converges_after_burst_of_external_saves(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    note = root / "Active.md"
    obsolete = root / "Gone.md"
    note.write_bytes(b"old")
    obsolete.write_bytes(b"removed")
    db = str(tmp_path / "db.lance")
    provider = MockProvider()
    indexer.full_index(str(root), db, provider)
    handler = watcher._VaultEventHandler(str(root), db, provider)
    try:
        for value in (b"first", b"second", b"final"):
            external_save(note, value)
            handler._on_event(str(note))
        obsolete.unlink()
        handler._on_event(str(obsolete))
        handler._flush()
        assert not handler.is_buffering
        rows = generations._get_table(generations._get_db(db)).to_arrow().to_pylist()
        assert [(r["file_path"], r["content"]) for r in rows] == [(note.name, "final")]
    finally:
        handler.stop()


@pytest.mark.parametrize("cleanup", [False, True])
async def test_swapped_write_stage_is_neither_published_nor_removed(tmp_path, monkeypatch, cleanup):
    from some_vault_some_mcp.core.atomic_write import STAGES, atomic_replace_bytes

    note = tmp_path / "A.md"
    note.write_bytes(b"original")
    directory = tmp_path / STAGES

    def swap():
        stage, = directory.iterdir()
        external_save(stage, b"incoming")

    def verify():
        if cleanup:
            raise EditError("STALE_REVISION", "abandon this write")

    if cleanup:
        remove = Storage.remove_at

        def interleave(store, fd, name, **options):
            if not options.get("directory"):
                swap()
            return remove(store, fd, name, **options)

        monkeypatch.setattr(Storage, "remove_at", interleave)
    else:
        before_move(monkeypatch, note.name, swap)
    with pytest.raises(EditError) as error:
        await atomic_replace_bytes(str(note), b"prepared", verify)
    assert note.read_bytes() == b"original"
    assert [entry.read_bytes() for entry in directory.iterdir()] == [b"incoming"]
    assert error.value.code == ("STALE_REVISION" if cleanup else "WRITE_STAGE_CHANGED")
