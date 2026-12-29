import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from some_vault_some_mcp import shared_storage as storage


def test_mount_chooses_deepest_ancestor_and_preserves_tie_order(tmp_path):
    nested = tmp_path / "vault"
    mounts = {i: ("1:1", Path("/"), p, "ext4") for i, p in enumerate((tmp_path, nested, nested))}
    for path in (nested, nested / "notes", tmp_path / "vault-copy", tmp_path.parent):
        matches = [item for item in mounts.items() if path.is_relative_to(item[1][2])]
        assert storage._mount(path, mounts) == max(matches, key=lambda item: len(item[1][2].parts), default=None)


def test_live_verification_follows_clean_replacement_and_reserves_peers(tmp_path):
    work, peer = tmp_path / "work", tmp_path / "peer"
    work.mkdir()
    peer.mkdir()
    policy = SimpleNamespace(vaults={"work": SimpleNamespace(path=str(work)), "peer": SimpleNamespace(path=str(peer))},
                             index_root=str(tmp_path / "service"), private_files=(), lock_path=str(tmp_path / "locks"))
    assert storage.verify_root(policy, "work")
    assert storage.verify_root(policy, "peer")
    work.rmdir()
    assert not storage.verify_root(policy, "work")
    assert not work.exists()
    assert storage.verify_root(policy, "peer")
    work.mkdir()
    assert storage.verify_root(policy, "work")
    assert not storage.verify_root(policy, "work", reservations=(work / "reserved",))
    assert not Path(policy.index_root).exists()
    Path(policy.lock_path).symlink_to(peer, target_is_directory=True)
    assert not storage.verify_root(policy, "peer")
    assert not storage.verify_root(policy, "work")


def test_canonical_storage_rejects_links_and_accepts_prospective_paths(tmp_path):
    root = storage.physical_root(tmp_path)
    leaf = root / "Source.md"
    leaf.write_text("source")
    (root / "symlink.md").symlink_to(leaf)
    assert storage.canonical_relative(root, "Source.md") == "Source.md"
    if (root / "source.md").exists():
        assert storage.canonical_relative(root, "source.md") == "Source.md"
    else:
        assert not storage.path_is_safe(root, "source.md")
    assert not storage.path_is_safe(root, "symlink.md")
    (root / "hardlink.md").hardlink_to(leaf)
    assert not storage.path_is_safe(root, "Source.md")
    assert storage.path_is_safe(root, "Source.md", allow_hardlinks=True)
    assert storage.canonical_relative(root, "Folder/Prospective.md", prospective=True) == "Folder/Prospective.md"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux mount identity")
def test_same_device_nested_mount_is_refused(tmp_path, monkeypatch):
    root = storage.physical_root(tmp_path)
    nested = root / "mounted"
    nested.mkdir()
    (nested / "Note.md").write_text("under a mount")
    mounts = {1: ("1:1", Path("/"), root, "ext4")}
    monkeypatch.setattr(storage, "_mounts", lambda: mounts.copy())
    entry = storage._linux_entry

    def mounted(path, *, mount=False):
        actual, info, mount_id = entry(path, mount=mount)
        if mount and actual.is_relative_to(nested) and 2 in mounts:
            mount_id = "inserted"
        return actual, info, mount_id

    monkeypatch.setattr(storage, "_linux_entry", mounted)
    assert storage.path_is_safe(root, "mounted/Note.md")
    assert storage.root_topology(root)[0] == 1
    mounts[2] = ("1:1", Path("/other/subdir"), nested, "ext4")
    assert not storage.path_is_safe(root, "mounted/Note.md")
    with pytest.raises(ValueError, match="nested mount"):
        storage.root_topology(root)


def test_layout_resolves_existing_ancestors_before_creation(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(vault, target_is_directory=True)
    with pytest.raises(ValueError, match="storage overlap"):
        storage.validate_layout(str(alias / "future"), [str(vault)])
    with pytest.raises(ValueError, match="roots overlap"):
        storage.validate_layout(str(tmp_path / "service"), [str(alias), str(vault / "missing")])
    assert not (vault / "future").exists()
