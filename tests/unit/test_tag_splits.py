"""Split privacy and recovery on disposable vaults."""

import platform
from types import SimpleNamespace

import pytest

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.core.note_source import EditError
from some_vault_some_mcp.core.note_split import build_plan
from some_vault_some_mcp.core.privacy import classify
from some_vault_some_mcp.core.split_references import metadata
from some_vault_some_mcp.core.split_storage import ROOT, Storage
from some_vault_some_mcp.core.split_transaction import Transaction, recover_note_splits
from some_vault_some_mcp.shared_mutations import mutate
from some_vault_some_mcp.shared_policy import ACTIONS
from some_vault_some_mcp.shared_view import View

pytestmark = pytest.mark.skipif(platform.system() != "Linux", reason="Linux split storage")
NAMES = {key: key for key in (
    "plan_note_split", "apply_note_split", "get_note_split_status", "undo_note_split", "finalize_note_split"
)}
SOURCE = "# First\n\nA paragraph with #old and #new.\n\n# Second\n\nAnother paragraph.\n"


class Crash(BaseException):
    pass


def view(root, *, protected=frozenset({"private"}), excluded=frozenset(), legacy=False, budget=4096):
    config = VaultMcpConfig(vault_path=str(root), protected_tags=protected,
                            excluded_tags=excluded if legacy else frozenset(),
                            enable_note_split_apply=True, note_split_grammar="basic-v1",
                            max_read_response_bytes=budget)
    policy = None if legacy else SimpleNamespace(
        identities=["owner", "guest"], actions=lambda *_: ACTIONS, permits_tool=lambda *_: True,
        exclusions=lambda user, _: excluded if user == "owner" else protected,
    )
    runtime = SimpleNamespace(policy=policy, vault="local" if legacy else "work", config=config,
                              state_dir=None, features={}, provider=None, ready=True)
    return View(runtime, "owner", NAMES)


def apply_args(args, plan):
    return {**args, "plan_id": plan["plan_id"], "expected_revision": plan["revision"]}


async def test_inline_classification_is_propagated_and_authorized_undo_restores_bytes(tmp_path):
    source = tmp_path / "A.md"
    original = b"\xef\xbb\xbf---\r\nTags: work, family\r\nstatus: current\r\n---\r\n" + (
        "# First\r\n\r\nCurrent notes (#Private/Medical).\r\n\r\n# Second\r\n\r\nMore notes.\r\n"
    ).encode()
    source.write_bytes(original)
    owner = view(tmp_path)
    guest = View(owner.runtime, "guest", NAMES)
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
    for path in status["paths"]:
        raw = (tmp_path / path).read_bytes()
        assert metadata(raw)[1]["Tags"] == ["work", "family", "private/medical"]
        assert classify(raw, owner.config.protected_tags) == {"private/medical"}
        assert not guest.visible(path)
    assert (await mutate(owner, "undo_note_split", status_args))["state"] == "UNDONE"
    assert source.read_bytes() == original
    assert all(not (tmp_path / path).exists() for path in status["paths"][1:])
    assert (await mutate(owner, "finalize_note_split", status_args))["state"] == "FINALIZED"


@pytest.mark.parametrize("legacy", [False, True])
async def test_hidden_child_revokes_status_cursor_and_mutations(tmp_path, legacy):
    source = tmp_path / "A.md"
    source.write_text("".join(f"# Topic {i}\n\nPublic words.\n\n" for i in range(45)))
    owner = view(tmp_path, excluded=frozenset({"private"}), legacy=legacy, budget=1024)
    args = {"path": source.name, "max_bytes": 25}
    plan = await mutate(owner, "plan_note_split", args)
    receipt = await mutate(owner, "apply_note_split", apply_args(args, plan))
    assert receipt["state"] == "HUB_COMMITTED"
    id_args = {"split_id": receipt["split_id"]}
    page = await mutate(owner, "get_note_split_status", id_args)
    assert page["next_cursor"]
    child = tmp_path / page["paths"][1]
    child.write_bytes(child.read_bytes() + b"\n#private\n")
    journal = tmp_path / ROOT / receipt["split_id"]
    before = {p.name: p.read_bytes() for p in journal.iterdir()}

    assert (await mutate(owner, "get_note_split_status", {}))["splits"] == []
    for name, params in (
        ("get_note_split_status", id_args),
        ("get_note_split_status", {**id_args, "cursor": page["next_cursor"]}),
        ("undo_note_split", id_args),
        ("finalize_note_split", id_args),
    ):
        with pytest.raises(EditError) as error:
            await mutate(owner, name, params)
        assert error.value.code == "NOT_FOUND"
    assert {p.name: p.read_bytes() for p in journal.iterdir()} == before


@pytest.mark.parametrize("legacy", [False, True])
async def test_hidden_findings_preserve_plan_and_cursor_until_a_blocker(tmp_path, legacy):
    source = tmp_path / "A.md"
    original = "".join(f"# Topic {i}\n\nPublic words.\n\n" for i in range(19))
    source.write_text(original)
    hidden = tmp_path / "Hidden.md"
    hidden.write_text("#private [[A]]\n")
    owner = view(tmp_path, excluded=frozenset({"private"}), legacy=legacy,
                 budget=900 if legacy else 512)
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
    source.write_text(SOURCE)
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
    assert (split_id / "backup").read_bytes() == SOURCE.encode()
