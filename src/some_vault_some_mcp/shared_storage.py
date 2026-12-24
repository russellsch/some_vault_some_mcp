"""Operator enrollment and verification of shared storage identities."""

import ctypes
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path
from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .shared_policy import Policy

# Linux's ext4 links directory names byte-for-byte unless the directory
# explicitly enables casefold. Check the flag along the accessed path.
_FS_CASEFOLD_FL = 0x40000000
_RECORD_KEYS = {"version", "vault", "root", "volume", "directory", "case_sensitive", "unicode_normalized"}
_MOUNT_ESCAPE = re.compile(r"\\([0-7]{3})")


def _unescape(value: str) -> str:
    return _MOUNT_ESCAPE.sub(lambda match: chr(int(match[1], 8)), value)


def _mounts() -> dict[int, tuple[str, Path, Path, str, str]]:
    result = {}
    for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="surrogateescape").splitlines():
        before, after = line.split(" - ", 1)
        mount_id, _, device, root, target, *_ = before.split()
        fs, source, *_ = after.split()
        result[int(mount_id)] = device, Path(_unescape(root)), Path(_unescape(target)), fs, _unescape(source)
    return result


def _file_handle(path: Path) -> tuple[int, str]:
    class FileHandle(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint), ("kind", ctypes.c_int), ("data", ctypes.c_ubyte * 128)]

    name_to_handle_at = ctypes.CDLL(None, use_errno=True).name_to_handle_at
    handle = FileHandle(length=128)
    mount_id = ctypes.c_int()
    if name_to_handle_at(-100, os.fsencode(path), ctypes.byref(handle), ctypes.byref(mount_id), 0):
        raise OSError(ctypes.get_errno(), "Cannot obtain a stable directory identity")
    if not 0 < handle.length <= len(handle.data):
        raise OSError("Cannot obtain a stable directory identity")
    return mount_id.value, f"{handle.kind}:{bytes(handle.data[:handle.length]).hex()}"


def _directory_flags(fd: int) -> int:
    import array
    import fcntl

    data = array.array("L", [0])
    get_flags = 0x80006601 | (data.itemsize << 16)  # FS_IOC_GETFLAGS
    fcntl.ioctl(fd, get_flags, data, True)
    return data[0]


def path_is_safe(root: str, relative: str, *, prospective: bool = False, allow_hardlinks: bool = False,
                 raise_io: bool = False) -> bool:
    """Reject aliases, casefold directories, special files, and mount crossings."""
    if not sys.platform.startswith("linux"):
        return False
    parts = relative.split("/") if relative else []
    if any(part in {"", ".", ".."} or "\\" in part or "\0" in part for part in parts):
        return False
    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(root, directory)
        try:
            root_device = os.fstat(fd).st_dev
            for position, part in enumerate(parts):
                if _directory_flags(fd) & _FS_CASEFOLD_FL:
                    return False
                try:
                    info = os.stat(part, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    return prospective
                if info.st_dev != root_device:
                    return False
                if stat.S_ISDIR(info.st_mode):
                    next_fd = os.open(part, directory, dir_fd=fd)
                    os.close(fd)
                    fd = next_fd
                else:
                    return (position == len(parts) - 1 and stat.S_ISREG(info.st_mode)
                            and (allow_hardlinks or info.st_nlink == 1))
            return not (_directory_flags(fd) & _FS_CASEFOLD_FL)
        finally:
            os.close(fd)
    except OSError:
        if raise_io:
            raise
        return False
    except ValueError:
        return False


def _root_details(root: Path) -> tuple[str, str]:
    if not sys.platform.startswith("linux"):
        raise ValueError("Storage identities are unavailable on this platform")
    if root.resolve(strict=True) != root or not root.is_dir() or not path_is_safe(str(root), ""):
        raise ValueError("Vault must be a real directory with verified path comparison rules")
    mount_id, handle = _file_handle(root)
    mounts = _mounts()
    if mount_id not in mounts:
        raise OSError("Vault mount identity is unavailable")
    _, _, target, filesystem, source = mounts[mount_id]
    if filesystem not in {"ext4", "overlay"} or not root.is_relative_to(target):
        raise ValueError("Vault mount does not support verified path comparison rules")
    if any(other_id != mount_id and other[2].is_relative_to(root) for other_id, other in mounts.items()):
        raise ValueError("Vault contains a nested mount")
    fsid = os.statvfs(root).f_fsid
    if not fsid:
        raise ValueError("Vault volume identity is unavailable")
    return f"{filesystem}:{source}:{fsid}", handle


def _mount_location(path: Path, mounts: dict) -> Path | None:
    candidates = [mount for mount in mounts.values() if path.is_relative_to(mount[2])]
    if candidates:
        device, mount_root, target, _, _ = max(candidates, key=lambda mount: len(mount[2].parts))
        return Path(device) / mount_root.relative_to("/") / path.relative_to(target)
    return None


def _physical_namespace(path: Path, mounts: dict) -> tuple[Path, Path | None, Path | None]:
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return path, None, None
    return path, resolved, _mount_location(resolved, mounts)


def _overlap(left: Path, right: Path, mounts: dict) -> bool:
    return any(a.is_relative_to(b) or b.is_relative_to(a)
               for a, b in zip(_physical_namespace(left, mounts), _physical_namespace(right, mounts))
               if a is not None and b is not None)


def _overlaps_root(root: Path, others: Sequence[Path], mounts: dict) -> bool:
    return any(_overlap(root, other, mounts) for other in others)


def validate_layout(index_root: str, vault_paths: Sequence[str], private_files: Sequence[str] = ()) -> None:
    mounts = _mounts() if sys.platform.startswith("linux") else {}
    roots = [Path(path) for path in vault_paths]
    for i, root in enumerate(roots):
        if _overlaps_root(root, roots[i + 1:], mounts):
            raise ValueError("Vault storage roots overlap")
        if _overlap(root, Path(index_root), mounts):
            raise ValueError("Vault and service storage overlap")
        if _overlaps_root(root, [Path(private) for private in private_files], mounts):
            raise ValueError("Shared configuration and overrides must stay outside vaults")


def _enrollment_dir(policy: "Policy") -> Path:
    root = Path(policy.index_root)
    directory = root / ".enrollment"
    if directory.resolve() != directory:
        raise ValueError("Service enrollment directory cannot use links")
    return directory


def _record_path(policy: "Policy", vault_id: str) -> Path:
    return _enrollment_dir(policy) / f"{vault_id}.json"


def _private(path: Path, *, directory: bool) -> bool:
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    return (expected(info.st_mode) and info.st_uid == os.geteuid() and not (info.st_mode & 0o077)
            and (directory or info.st_nlink == 1))


def read_record(policy: "Policy", vault_id: str) -> dict | None:
    if vault_id not in policy.vaults:
        return None
    try:
        path = _record_path(policy, vault_id)
        if not _private(path.parent, directory=True) or not _private(path, directory=False):
            return None
        record = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(record, dict) or record.keys() != _RECORD_KEYS or type(record["version"]) is not int
                or record["version"] != 1 or record["vault"] != vault_id or record["root"] != policy.vaults[vault_id].path
                or any(type(record[field]) is not bool for field in ("case_sensitive", "unicode_normalized"))
                or any(not isinstance(record[field], str) or not record[field] for field in ("volume", "directory"))):
            return None
        return record
    except (OSError, ValueError, RuntimeError):
        return None


def _validate_service_paths(policy: "Policy", vault_id: str) -> None:
    index_root = Path(policy.index_root)
    index = index_root / vault_id
    paths = [index_root, index, index / "index.lance", index / "state", _enrollment_dir(policy)]
    for path in paths:
        if path.resolve() != path:
            raise ValueError("Shared service storage cannot use links")
        if path.exists() and not path.is_dir():
            raise ValueError("Shared service storage must use directories")
    if index_root.exists() and not _private(index_root, directory=True):
        raise ValueError("Shared service storage must be private and operator-owned")


def verify_root(policy: "Policy", vault_id: str) -> bool:
    record = read_record(policy, vault_id)
    if not record or not record["case_sensitive"] or record["unicode_normalized"]:
        return False
    try:
        root = policy.vaults[vault_id].path
        # Enrolled roots are canonical. Consult the mount table without accessing a stalled peer.
        mounts = _mounts()
        here = _mount_location(Path(root), mounts)
        if here is None:
            return False
        for other, spec in policy.vaults.items():
            if other != vault_id and (peer := _mount_location(Path(spec.path), mounts)) is not None:
                if here.is_relative_to(peer) or peer.is_relative_to(here):
                    return False
        validate_layout(policy.index_root, [root], policy.private_files)
        _validate_service_paths(policy, vault_id)
        volume, handle = _root_details(Path(root))
        return volume == record["volume"] and handle == record["directory"]
    except (OSError, ValueError, AttributeError, RuntimeError):
        return False


def enroll_root(policy: "Policy", vault_id: str) -> None:
    vault = policy.vaults.get(vault_id)
    if vault is None:
        raise ValueError("Unknown vault")
    _validate_service_paths(policy, vault_id)
    try:
        volume, handle = _root_details(Path(vault.path))
    except (OSError, AttributeError, RuntimeError):
        raise ValueError("Vault storage identity is unavailable") from None
    existing = read_record(policy, vault_id)
    if existing and existing["volume"] == volume and existing["directory"] == handle and verify_root(policy, vault_id):
        return
    state_dir = Path(policy.index_root) / vault_id
    # A replacement needs a fresh index and local review of transaction state.
    if state_dir.exists() and any(state_dir.iterdir()):
        raise ValueError("Review pending transactions and retire the old per-vault service state before enrollment")
    transaction_dir = Path(vault.path) / ".vault-mcp-transactions"
    if transaction_dir.is_symlink() or transaction_dir.exists() and any(transaction_dir.iterdir()):
        raise ValueError("Review pending vault transactions before enrollment")
    record = {"version": 1, "vault": vault_id, "root": vault.path,
              "volume": volume, "directory": handle, "case_sensitive": True, "unicode_normalized": False}
    path = _record_path(policy, vault_id)
    path.parent.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if not _private(path.parent, directory=True):
        raise ValueError("Enrollment requires a private operator-owned directory")
    try:
        if not _private(path, directory=False):
            raise ValueError("Enrollment record must be a private operator-owned regular file")
    except FileNotFoundError:
        pass
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        staging = Path(file.name)
        try:
            json.dump(record, file, sort_keys=True)
            file.flush()
            os.fsync(file.fileno())
            os.replace(staging, path)
            # Persist the name and any newly created containing directories.
            for directory in (path.parent, path.parent.parent, path.parent.parent.parent):
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        finally:
            staging.unlink(missing_ok=True)
