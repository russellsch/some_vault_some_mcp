"""Tag-preserving moves and redacted reporting on disposable vaults."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.core.note_source import EditError
from some_vault_some_mcp.core.split_storage import ROOT, Storage
from some_vault_some_mcp.transactions.handlers import _move
from some_vault_some_mcp.transactions.recovery import needs_recovery, recover_shared
from some_vault_some_mcp.permissions.policy import ACTIONS
from some_vault_some_mcp.vault.view import VaultView
from some_vault_some_mcp.tools import write

TAGS = frozenset({"private"})


def _view(root, *, single_vault=False, protected=TAGS, trusted=False):
    config = VaultMcpConfig(vault_path=str(root), protected_tags=protected, shared_vault=None if single_vault else "work",
                           excluded_tags=protected if single_vault else frozenset())
    policy = None if single_vault else SimpleNamespace(
        identities=("owner",),
        actions=lambda *args: ACTIONS,
        action_bounds=lambda *_: (ACTIONS, ACTIONS),
        exclusions=lambda *args: frozenset() if trusted else protected,
    )
    runtime = SimpleNamespace(config=config, vault="work", policy=policy, features={},
                              state_dir=root.parent / "work" / "state", provider=None, ready=True,
                              activation="test", valid=root.is_dir)
    return VaultView(runtime, "owner", {})


@pytest.mark.parametrize("single_vault", [False, True])
@pytest.mark.parametrize("rewrite_source", [False, True])
async def test_move_refuses_rewrite_that_exposes_a_protected_tag(tmp_path, single_vault, rewrite_source):
    view = _view(tmp_path, single_vault=single_vault)
    original = b'[details]([[Old]] "#private")'
    (tmp_path / "Old.md").write_bytes(original if rewrite_source else b"source")
    if not rewrite_source:
        (tmp_path / "Ref.md").write_bytes(original)
    with pytest.raises(EditError, match="protected classifications") as error:
        await _move(view, "Old", "New)")
    assert error.value.code == "PRIVACY_REFUSED"
    path = "Old.md" if rewrite_source else "Ref.md"
    assert (tmp_path / path).read_bytes() == original
    assert (tmp_path / "Old.md").exists()
    assert not (tmp_path / "New).md").exists()
    assert not (tmp_path / ROOT).exists()
    assert (await _move(view, "Old", "New)", update_links=False))["moved"]


async def test_single_vault_move_filters_all_report_lists_and_warns_for_planning_failure(tmp_path):
    view = _view(tmp_path, single_vault=True)
    notes = {
        "Old.md": b"---\naliases: [Alias]\n---\nsource",
        "Viewer.md": b"[[Old]]",
        "Alias-Viewer.md": b"[[Alias]]",
        "Private-Viewer.md": b"#private\n[[Old#anchor]]",
        "Private-Alias.md": b"#private\n[[Alias]]",
        "Unclear.md": b"\xff [[Old]]",
        "Private-YAML.md": b"---\nlinks: [[Old]]\n---\n#private\n",
    }
    for path, raw in notes.items():
        (tmp_path / path).write_bytes(raw)
    report = await _move(view, "Old", "New")
    assert report == {
        "moved": True,
        "maintenance_incomplete": True,
        "warning": "Link maintenance is incomplete.",
        "updated_referrers": ["Viewer.md"],
        "skipped_alias_referrers": ["Alias-Viewer.md"],
        "failed_referrers": [],
    }
    assert (tmp_path / "New.md").exists()
    assert not (tmp_path / "Old.md").exists()
    assert (tmp_path / "Private-Viewer.md").read_bytes() == b"#private\n[[New#anchor]]"
    for path in ("Private-Alias.md", "Private-YAML.md", "Unclear.md"):
        assert (tmp_path / path).read_bytes() == notes[path]


async def test_single_vault_move_warns_for_failed_rewrite_hidden_after_rename(tmp_path, monkeypatch):
    view = _view(tmp_path, single_vault=True)
    (tmp_path / "Old.md").write_text("source")
    referrer = tmp_path / "Referrer.md"
    referrer.write_text("[[Old]]")

    async def interrupt(path, raw, verify):
        assert Path(path) == referrer
        assert (tmp_path / "New.md").exists()
        referrer.write_text("#private\n[[Old]]")
        raise OSError(f"Could not update {path}")

    monkeypatch.setattr(write, "atomic_replace_bytes", interrupt)
    report = await _move(view, "Old", "New")
    assert report["moved"] and report["maintenance_incomplete"]
    assert report["warning"] == "Link maintenance is incomplete."
    assert report["failed_referrers"] == []
    assert (tmp_path / "New.md").read_text() == "source"


async def test_single_vault_move_bounded_receipt_keeps_status_after_commit(tmp_path):
    view = _view(tmp_path, single_vault=True)
    view.budget = 200
    (tmp_path / "Old.md").write_text("source")
    referrer = tmp_path / ("visible-" + "a" * 180 + ".md")
    referrer.write_text("[[Old]]")
    (tmp_path / "Unclear.md").write_bytes(b"\xff [[Old]]")

    assert await _move(view, "Old", "New") == {
        "moved": True,
        "maintenance_incomplete": True,
        "warning": "Link maintenance is incomplete.",
    }
    assert referrer.read_text() == "[[New]]"


class _Interrupted(BaseException):
    pass


@pytest.mark.parametrize("outcome", ["repair", "diverged", "indeterminate", "changed-classification"])
async def test_shared_recovery_checks_pending_repairs_under_incoming_policy(tmp_path, monkeypatch, outcome):
    view = _view(tmp_path, protected=frozenset())
    target = "New)" if outcome == "changed-classification" else "New"
    original = {
        "indeterminate": "---\ntags: #private\n---\n[[Old!#private]]",
        "changed-classification": '[details]([[Old!]] "#private")',
    }.get(outcome, "#private\n[[Old!#private]]")
    (tmp_path / "Old!.md").write_text("source")
    referrer = tmp_path / "Referrer.md"
    referrer.write_text(original)
    move = Storage.move

    def interrupt(store, source, destination, **kw):
        move(store, source, destination, **kw)
        if source == "Old!.md" and destination == target + ".md":
            raise _Interrupted

    with monkeypatch.context() as patch, pytest.raises(_Interrupted):
        patch.setattr(Storage, "move", interrupt)
        await _move(view, "Old!", target)

    view.config.protected_tags = TAGS
    assert (tmp_path / (target + ".md")).exists()
    assert not (tmp_path / "Old!.md").exists()
    assert needs_recovery(view.config, view.state_dir)
    if outcome == "diverged":
        original = "#private\nExternally modified"
        referrer.write_text(original)
    if outcome != "repair":
        with pytest.raises(EditError):
            recover_shared(view.config, view.state_dir)
        assert referrer.read_text() == original
        assert needs_recovery(view.config, view.state_dir)
    else:
        recover_shared(view.config, view.state_dir)
        assert referrer.read_text() == "#private\n[[New#private]]"
        assert not needs_recovery(view.config, view.state_dir)
