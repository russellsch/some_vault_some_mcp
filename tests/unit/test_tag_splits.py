"""Split privacy and recovery on disposable vaults."""

from types import SimpleNamespace

import pytest

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.core.note_source import EditError
from some_vault_some_mcp.core.note_split import build_plan
from some_vault_some_mcp.core.privacy import classify
from some_vault_some_mcp.core.split_references import metadata
from some_vault_some_mcp.core.split_storage import ROOT, Storage
from some_vault_some_mcp.core.split_transaction import Transaction, recover_note_splits
from some_vault_some_mcp.transactions.handlers import mutate
from some_vault_some_mcp.permissions.policy import ACTIONS
from some_vault_some_mcp.vault.view import VaultView

NAMES = {key: key for key in (
    "plan_note_split", "apply_note_split", "get_note_split_status", "undo_note_split", "finalize_note_split"
)}
SOURCE_HEADER = b"---\nstatus: on  # Ask Zoe before release\n---\n"
SOURCE = "# First\n\nA paragraph with #old and #new.\n\n# Second\n\nAnother paragraph.\n"


class Crash(BaseException):
    pass


def view(root, *, protected=frozenset({"private"}), excluded=frozenset(), single_vault=False, budget=4096):
    config = VaultMcpConfig(vault_path=str(root), protected_tags=protected, shared_vault=None if single_vault else "work",
                            excluded_tags=excluded if single_vault else frozenset(),
                            enable_note_split_apply=True, note_split_grammar="basic-v1",
                            max_read_response_bytes=budget)
    policy = None if single_vault else SimpleNamespace(
        identities=["owner", "guest"], actions=lambda *_: ACTIONS, permits_tool=lambda *_, trash_disabled=False: True,
        action_bounds=lambda *_: (ACTIONS, ACTIONS),
        exclusions=lambda user, _: excluded if user == "owner" else protected,
    )
    runtime = SimpleNamespace(policy=policy, vault="local" if single_vault else "work", config=config,
                              state_dir=None, features={}, provider=None, ready=True,
                              activation="test", valid=root.is_dir)
    return VaultView(runtime, "owner", NAMES)


def apply_args(args, plan):
    return {**args, "plan_id": plan["plan_id"], "expected_revision": plan["revision"]}


async def test_inline_classification_is_propagated_and_authorized_undo_restores_bytes(tmp_path):
    source = tmp_path / "A.md"
    status_line = b"status: on  # Ask Zoe before release\r\n"
    original = b"\xef\xbb\xbf---\r\nTags: work, family  # Existing tags\r\n" + status_line + b"---\r\n" + (
        "# First\r\n\r\nCurrent notes (#Private/Medical).\r\n\r\n# Second\r\n\r\nMore notes.\r\n"
    ).encode()
    source.write_bytes(original)
    owner = view(tmp_path)
    guest = VaultView(owner.runtime, "guest", NAMES)
    args = {"path": source.name, "max_bytes": 36}
    plan = await mutate(owner, "plan_note_split", args)
    assert plan["applicable"] and plan["child_count"] > 1
    assert plan["hub_preview"].startswith("- [Part 1]")
    source.write_bytes(original + b"external edit\r\n")
    with pytest.raises(EditError) as error:
        await mutate(owner, "apply_note_split", apply_args(args, plan))
    assert error.value.code == "STALE_PLAN"
    assert source.read_bytes() == original + b"external edit\r\n"
    assert not (tmp_path / ROOT).exists()

    source.write_bytes(original)
    receipt = await mutate(owner, "apply_note_split", apply_args(args, plan))
    assert receipt["state"] == "HUB_COMMITTED"
    status_args = {"split_id": receipt["split_id"]}
    status = await mutate(owner, "get_note_split_status", status_args)
    with Storage(owner.root) as store:
        recorded = Transaction(store, owner.config, receipt["split_id"]).load().d
    assert recorded["manifest"]["propagation"] == ["private/medical"]
    assert plan["plan_id"] != recorded["plan"]
    assert source.read_bytes().startswith(b"\xef\xbb\xbf---\r\n")
    assert b"  # Existing tags\r\n" + status_line in source.read_bytes()
    assert status["source_path"] == source.name and status["child_count"] == plan["child_count"]
    for path in recorded["paths"]:
        raw = (tmp_path / path).read_bytes()
        assert metadata(raw)[1]["Tags"] == ["work", "family", "private/medical"]
        assert classify(raw, owner.config.protected_tags) == {"private/medical"}
        assert not guest.visible(path)
    assert (await mutate(owner, "undo_note_split", status_args))["state"] == "UNDONE"
    assert source.read_bytes() == original
    assert all(not (tmp_path / path).exists() for path in recorded["paths"][1:])
    assert (await mutate(owner, "finalize_note_split", status_args))["state"] == "FINALIZED"


@pytest.mark.parametrize(("header", "preserved"), [
    (b"---\n{status: ON, tags: [work, family]} # preserved\n---\n",
     b"{status: ON, tags: [private, work, family]} # preserved"),
    (b"---\nstatus: True\ntags:\n  - work # preserved\n  - family\n---\n",
     b"status: True\ntags:\n  - private\n  - work # preserved\n  - family"),
    (b"---\ntags:\n- work # preserved\n- family\nstatus: True\n---\n",
     b"tags:\n- private\n- work # preserved\n- family\nstatus: True"),
    (b"---\n  status: ON # keep indentation\n---\n",
     b"  status: ON # keep indentation\n  tags: [private]"),
    (b"---\nstatus: ON # already classified\ntags: [work, private]\n---\n",
     b"---\nstatus: ON # already classified\ntags: [work, private]\n---\n"),
])
def test_hub_keeps_yaml_spelling_whitespace_and_comments(tmp_path, header, preserved):
    source = tmp_path / "A.md"
    source.write_bytes(header + b"Inline #private.\n")
    plan = build_plan(view(tmp_path).config, source.name, shared=True)
    assert not plan.blockers
    assert preserved in plan.hub
    assert classify(plan.hub, frozenset({"private"})) == {"private"}


def test_tag_merge_refuses_to_change_aliased_unrelated_metadata(tmp_path):
    source = tmp_path / "A.md"
    source.write_bytes(b"---\ntags: &shared [work]\nstatus: *shared\n---\nInline #private.\n")
    plan = build_plan(view(tmp_path).config, source.name, shared=True)
    assert plan.blockers == ["SPLIT_REFUSED"]


async def test_incomplete_tag_inspection_warns_and_blocks_apply(tmp_path, monkeypatch):
    from some_vault_some_mcp.vault import view as shared_view

    owner = view(tmp_path, excluded=frozenset({"private"}))
    first = tmp_path / "First.md"
    second = tmp_path / "Second.md"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    args = {"path": first.name}
    plan = await mutate(owner, "plan_note_split", args)
    receipt = await mutate(owner, "apply_note_split", apply_args(args, plan))
    args = {"path": second.name}
    plan = await mutate(owner, "plan_note_split", args)
    read = shared_view.read_bytes

    def fail_once(config, path):
        if path == first.name:
            monkeypatch.setattr(shared_view, "read_bytes", read)
            raise OSError("temporary read failure")
        return read(config, path)

    monkeypatch.setattr(shared_view, "read_bytes", fail_once)
    pending = await mutate(owner, "get_note_split_status", {})
    assert pending["warning"] and not pending["splits"] and receipt["split_id"] not in str(pending)
    monkeypatch.setattr(shared_view, "read_bytes", fail_once)
    with pytest.raises(EditError) as error:
        await mutate(owner, "apply_note_split", apply_args(args, plan))
    assert error.value.code == "NEEDS_ATTENTION"
    assert second.read_bytes() == b"second"
    item, = (await mutate(owner, "get_note_split_status", {}))["splits"]
    assert item["split_id"] == receipt["split_id"]

    first.write_bytes(b"#private")
    pending = await mutate(owner, "get_note_split_status", {})
    assert not pending["splits"] and "warning" not in pending
    plan = await mutate(owner, "plan_note_split", args)
    assert (await mutate(owner, "apply_note_split", apply_args(args, plan)))["state"] == "HUB_COMMITTED"


@pytest.mark.parametrize("single_vault", [False, True])
async def test_hidden_child_revokes_status_and_mutations(tmp_path, single_vault):
    source = tmp_path / "A.md"
    source.write_text("".join(f"# Topic {i}\n\nPublic words.\n\n" for i in range(45)), newline="\n")
    owner = view(tmp_path, excluded=frozenset({"private"}), single_vault=single_vault, budget=1024)
    args = {"path": source.name, "max_bytes": 25}
    plan = await mutate(owner, "plan_note_split", args)
    receipt = await mutate(owner, "apply_note_split", apply_args(args, plan))
    assert receipt["state"] == "HUB_COMMITTED"
    id_args = {"split_id": receipt["split_id"]}
    status = await mutate(owner, "get_note_split_status", id_args)
    assert status["child_count"] == plan["child_count"] and "paths" not in status
    child = tmp_path / plan["children"][0]["filename"]
    child.write_bytes(child.read_bytes() + b"\n#private\n")
    journal = tmp_path / ROOT / receipt["split_id"]
    before = {p.name: p.read_bytes() for p in journal.iterdir()}

    assert (await mutate(owner, "get_note_split_status", {}))["splits"] == []
    for name, params in (
        ("get_note_split_status", id_args),
        ("undo_note_split", id_args),
        ("finalize_note_split", id_args),
    ):
        with pytest.raises(EditError) as error:
            await mutate(owner, name, params)
        assert error.value.code == "NOT_FOUND"
    assert {p.name: p.read_bytes() for p in journal.iterdir()} == before


@pytest.mark.parametrize("single_vault", [False, True])
async def test_hidden_findings_preserve_plan_and_cursor_until_a_blocker(tmp_path, single_vault):
    source = tmp_path / "A.md"
    original = "".join(f"# Topic {i}\n\nPublic words.\n\n" for i in range(19))
    source.write_text(original, newline="\n")
    hidden = tmp_path / "Hidden.md"
    hidden.write_text("#private [[A]]\n")
    owner = view(tmp_path, excluded=frozenset({"private"}), single_vault=single_vault,
                 budget=900 if single_vault else 512)
    args = {"path": source.name, "max_bytes": 25}
    first = await mutate(owner, "plan_note_split", args)
    assert first["applicable"] and first["next_cursor"] and not first["findings"]
    page_args = {**args, "cursor": first["next_cursor"]}
    second = await mutate(owner, "plan_note_split", page_args)

    hidden.write_text("(#private) A changed but safe reference [[A]].\n")
    assert await mutate(owner, "plan_note_split", args) == first
    assert await mutate(owner, "plan_note_split", page_args) == second

    hidden.write_text("#private [[A#Topic 0]]\n")
    blocked = await mutate(owner, "plan_note_split", args)
    assert "Hidden" not in str(blocked)
    assert blocked["blockers"] == ["SPLIT_REFUSED"] and not blocked["findings"]
    with pytest.raises(EditError) as error:
        await mutate(owner, "apply_note_split", apply_args(args, first))
    assert error.value.code == "SPLIT_REFUSED"
    assert source.read_text() == original and not (tmp_path / ROOT).exists()

    hidden.write_text("#private [[A]]\n")
    assert (await mutate(owner, "apply_note_split", apply_args(args, first)))["state"] == "HUB_COMMITTED"


@pytest.mark.parametrize("prior", [frozenset(), frozenset({"old"})])
async def test_restart_uses_recorded_renderer_after_handoff(tmp_path, monkeypatch, prior):
    source = tmp_path / "A.md"
    original = SOURCE_HEADER + SOURCE.encode()
    source.write_bytes(original)
    owner = view(tmp_path, protected=prior)
    args = {"path": source.name, "max_bytes": 43}
    plan = await mutate(owner, "plan_note_split", args)
    private = build_plan(owner.config, source.name, args["max_bytes"], shared=True)
    assert len(private.children) == 2
    move = Storage.move

    def crash(store, path, target, **kwargs):
        move(store, path, target, **kwargs)
        if path == source.name and target.endswith("/original"):
            raise Crash

    with monkeypatch.context() as patch, pytest.raises(Crash):
        patch.setattr(Storage, "move", crash)
        await mutate(owner, "apply_note_split", apply_args(args, plan))
    assert not source.exists()

    after = view(tmp_path, protected=frozenset({"new"}), excluded=frozenset({"new"}))
    recover_note_splits(after.config, "work")
    assert source.read_bytes() == private.hub
    assert SOURCE_HEADER.splitlines()[1] in source.read_bytes()
    assert {path: (tmp_path / path).read_bytes() for path in private.children} == private.children
    hidden, visible = private.children
    assert not after.visible(hidden)
    assert after.visible(visible) and after.visible(source.name)
    assert (await mutate(after, "get_note_split_status", {}))["splits"] == []

    # Even after the current outputs are public, the retained original stays hidden.
    child = tmp_path / hidden
    child.write_bytes(child.read_bytes().replace(b"#new", b"public"))
    assert after.visible(hidden)
    split_id, = (tmp_path / ROOT).iterdir()
    with pytest.raises(EditError) as error:
        await mutate(after, "finalize_note_split", {"split_id": split_id.name})
    assert error.value.code == "NOT_FOUND"
    assert (split_id / "backup").read_bytes() == original


@pytest.mark.parametrize("single_vault", [False, True])
@pytest.mark.parametrize("oversized", ["backup", "restored", "grown"])
async def test_oversized_split_stays_hidden_without_blocking_other_splits(tmp_path, single_vault, oversized):
    source = tmp_path / "A.md"
    original = "".join(f"# Part {i}\n\n{'x' * 1200}\n\n" for i in range(4)).encode()
    source.write_bytes(original)
    owner = view(tmp_path, excluded=frozenset({"private"}), single_vault=single_vault)
    args = {"path": source.name, "max_bytes": 1500}
    plan = await mutate(owner, "plan_note_split", args)
    receipt = await mutate(owner, "apply_note_split", apply_args(args, plan))
    key = {"split_id": receipt["split_id"]}
    if oversized == "restored":
        await mutate(owner, "undo_note_split", key)
    owner.config.max_source_bytes = 2048
    if oversized == "grown":
        owner.config.max_source_bytes = len(original) + 100
        source.write_bytes(b"x" * (owner.config.max_source_bytes + 1))
    if oversized == "backup":
        assert max(path.stat().st_size for path in tmp_path.glob("*.md")) < owner.config.max_source_bytes
    pending = await mutate(owner, "get_note_split_status", {})
    assert not pending["splits"] and "warning" not in pending
    for tool in ("get_note_split_status", "undo_note_split", "finalize_note_split"):
        with pytest.raises(EditError) as caught:
            await mutate(owner, tool, key)
        assert caught.value.code == "NOT_FOUND"
    assert (tmp_path / ROOT / key["split_id"] / "backup").read_bytes() == original
    (tmp_path / "Other.md").write_bytes(b"small")
    args = {"path": "Other.md"}
    plan = await mutate(owner, "plan_note_split", args)
    assert (await mutate(owner, "apply_note_split", apply_args(args, plan)))["state"] == "HUB_COMMITTED"


@pytest.mark.parametrize("slot", ["q0", "q1"])
async def test_retained_outputs_are_checked_after_child_path_reuse(tmp_path, monkeypatch, slot):
    from some_vault_some_mcp.core import privacy

    if slot == "q0":
        original = b"".join(f"# {n}\n\nx\n\n".encode() for n in range(8))
        target = 8
    else:
        original = b"# A\n\n" + b"x" * 40 + b"\n\n# B\n\nb\n"
        target = 47
    (tmp_path / "A.md").write_bytes(original)
    owner = view(tmp_path)
    args = {"path": "A.md", "max_bytes": target}
    plan = await mutate(owner, "plan_note_split", args)
    receipt = await mutate(owner, "apply_note_split", apply_args(args, plan))
    key = {"split_id": receipt["split_id"]}
    await mutate(owner, "undo_note_split", key)
    (tmp_path / plan["children"][0]["filename"]).write_bytes(b"public")
    journal = tmp_path / ROOT / key["split_id"]
    retained = journal / slot
    limit = retained.stat().st_size - 1
    assert len(original) <= limit
    assert all(p.stat().st_size <= limit for p in journal.glob("q*") if p != retained)
    monkeypatch.setattr(privacy, "MAX_SCAN_BYTES", limit)
    restarted = view(tmp_path, excluded=frozenset({"private"}))
    for tool in ("get_note_split_status", "finalize_note_split"):
        with pytest.raises(EditError) as caught:
            await mutate(restarted, tool, key)
        assert caught.value.code == "NOT_FOUND"
    assert retained.exists()
