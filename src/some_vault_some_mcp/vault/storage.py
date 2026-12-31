"""Live storage checks and native interpretation of vault-relative paths."""

import ctypes
import os
import re
import stat
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from .paths import EXCLUDED_DIRS, local_entry, path_parts, valid_component

if TYPE_CHECKING:
    from ..permissions.policy import Policy

_MOUNT_ESCAPE = re.compile(r"\\([0-7]{3})")
_LOCAL_LINUX = {"ext4", "overlay", "btrfs", "xfs", "tmpfs"}


def _unescape(value: str) -> str:
    return _MOUNT_ESCAPE.sub(lambda match: chr(int(match[1], 8)), value)


def _linux_mounts() -> dict[int, tuple[str, Path, Path, str]]:
    result = {}
    for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="surrogateescape").splitlines():
        before, after = line.split(" - ", 1)
        mount_id, _, device, root, target, *_ = before.split()
        filesystem, *_ = after.split()
        result[int(mount_id)] = device, Path(_unescape(root)), Path(_unescape(target)), filesystem
    return result


def _mac_mounts() -> dict[tuple, tuple[str, Path, Path, str]]:
    # Darwin's 64-bit statfs layout, used by both supported macOS architectures.
    import platform

    class Mount(ctypes.Structure):
        _fields_ = [
            ("size", ctypes.c_uint32), ("iosize", ctypes.c_int32),
            ("counts", ctypes.c_uint64 * 5), ("fsid", ctypes.c_int32 * 2),
            ("owner", ctypes.c_uint32), ("type", ctypes.c_uint32), ("flags", ctypes.c_uint32),
            ("subtype", ctypes.c_uint32), ("filesystem", ctypes.c_char * 16),
            ("target", ctypes.c_char * 1024), ("source", ctypes.c_char * 1024),
            ("reserved", ctypes.c_uint32 * 8),
        ]

    libc = ctypes.CDLL(None, use_errno=True)
    getfsstat = libc.getfsstat if platform.machine() == "arm64" else getattr(libc, "getfsstat$INODE64")
    count = getfsstat(None, 0, 2)  # MNT_NOWAIT
    if count < 0:
        raise OSError(ctypes.get_errno(), "Cannot inspect mounts")
    mounts = (Mount * (count + 8))()
    length = getfsstat(ctypes.byref(mounts), ctypes.sizeof(mounts), 2)
    if not 0 <= length < len(mounts):
        raise OSError("Cannot inspect complete mount table")
    result = {}
    for mount in mounts[:length]:
        target = Path(os.fsdecode(mount.target))
        filesystem = os.fsdecode(mount.filesystem) if mount.flags & 0x1000 else ""  # MNT_LOCAL
        device = os.fsdecode(mount.source)
        result[(tuple(mount.fsid), target)] = device, Path("/"), target, filesystem
    return result


def _mounts() -> dict:
    if sys.platform.startswith("linux"):
        return _linux_mounts()
    if sys.platform == "darwin":
        return _mac_mounts()
    return {}


def _mount(path: Path, mounts: dict):
    # Reuse the same ancestors across the whole mount table.
    ancestors = {path, *path.parents}
    candidates = [(key, mount) for key, mount in mounts.items() if mount[2] in ancestors]
    return max(candidates, key=lambda candidate: len(candidate[1][2].parts), default=None)


def _mount_location(path: Path, mounts: dict) -> tuple[str, Path] | None:
    entry = _mount(path, mounts)
    if entry is None:
        return None
    _, (device, mount_root, target, _) = entry
    return device, mount_root / path.relative_to(target)


def _windows_api(name, result, *arguments):
    function = getattr(ctypes.WinDLL("kernel32", use_last_error=True), name)
    function.restype = result
    function.argtypes = arguments
    return function


def _windows_entry(path: Path, *, allow_symlink: bool) -> str:
    from ctypes import wintypes as w

    class FindData(ctypes.Structure):
        _fields_ = [
            ("attributes", w.DWORD), ("times", w.FILETIME * 3), ("size", w.DWORD * 2),
            ("tag", w.DWORD), ("reserved", w.DWORD), ("name", w.WCHAR * 260),
            ("alternate", w.WCHAR * 14),
        ]

    data = FindData()
    find = _windows_api("FindFirstFileW", w.HANDLE, w.LPCWSTR, ctypes.POINTER(FindData))
    handle = find(str(path), ctypes.byref(data))
    if handle == ctypes.c_void_p(-1).value:
        error = ctypes.get_last_error()
        if error in (2, 3):
            raise FileNotFoundError(str(path))
        raise ctypes.WinError(error)
    _windows_api("FindClose", w.BOOL, w.HANDLE)(handle)
    if path.name != data.name and data.alternate:
        compare = _windows_api("CompareStringOrdinal", ctypes.c_int, w.LPCWSTR, ctypes.c_int,
                              w.LPCWSTR, ctypes.c_int, w.BOOL)
        if compare(path.name, -1, data.alternate, -1, True) not in (1, 3):
            raise ValueError("Short filename aliases are unavailable")
    if not local_entry(data.attributes, data.tag) and not (
            allow_symlink and data.tag == stat.IO_REPARSE_TAG_SYMLINK):
        raise ValueError("File is offline or redirected")
    return data.name


def _linux_entry(path: Path, *, mount: bool = False):
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        actual = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if not os.path.samestat(info, os.lstat(actual)):
            raise ValueError("Directory entry changed during path resolution")
        mount_id = None
        if mount:
            with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as stream:
                mount_id = next((line.partition(":")[2].strip() for line in stream if line.startswith("mnt_id:")), None)
            if mount_id is None:
                raise ValueError("Vault mount identity is unavailable")
        return actual, info, mount_id
    finally:
        os.close(fd)


def _entry(parent: Path, name: str, *, allow_symlink: bool = False) -> tuple[str, os.stat_result]:
    path = parent / name
    if os.name == "nt":
        actual = _windows_entry(path, allow_symlink=allow_symlink)
        info = (parent / actual).lstat()
        if actual != name and not os.path.samestat(info, path.lstat()):
            raise ValueError("Ambiguous directory entry")
        return actual, info
    if sys.platform.startswith("linux"):
        actual, info, _ = _linux_entry(path)
        return actual.name, info
    info = path.lstat()
    if not info.st_ino:
        raise ValueError("Directory entry identity is unavailable")
    equivalents = []
    with os.scandir(parent) as entries:
        for entry in entries:
            if entry.name == name:
                return name, info
            if entry.inode() == info.st_ino:
                equivalents.append(entry.name)
    if len(equivalents) != 1 or not os.path.samestat(info, path.lstat()):
        raise ValueError("Ambiguous directory entry")
    actual = equivalents[0]
    if not os.path.samestat(info, (parent / actual).lstat()):
        raise ValueError("Ambiguous directory entry")
    return actual, info


def _resolved(path: Path) -> Path:
    """Resolve existing ancestors and keep a missing suffix for layout reservations."""
    try:
        resolved = path.resolve(strict=True)
    except FileNotFoundError:
        # A dangling configured link also reserves the spelling of its target.
        if path.is_symlink():
            target = Path(os.readlink(path))
            return _resolved(path.parent / target)
        if path == path.parent:
            return path
        return _resolved(path.parent) / path.name
    # Python's POSIX realpath does not necessarily return on-disk spellings.
    if sys.platform != "darwin":
        return resolved
    current = Path(resolved.anchor)
    for name in resolved.parts[1:]:
        actual, _ = _entry(current, name)
        current /= actual
    return current


def physical_root(path: str | Path) -> Path:
    root = _resolved(Path(path).absolute())
    if not stat.S_ISDIR(root.lstat().st_mode) or root.is_symlink():
        raise ValueError("Vault must be a physical directory")
    if sys.platform.startswith("linux"):
        root, _, _ = _linux_entry(root)
    return root


def resolved_storage_path(path: str | Path) -> Path:
    """Resolve an external service path before any of its directories are created."""
    return _resolved(Path(path).absolute())


def root_topology(root: str | Path, *, mounts: dict | None = None) -> tuple:
    root = Path(root)
    mounts = _mounts() if mounts is None else mounts
    own = _mount(root, mounts)
    if own is not None:
        key, (device, mount_root, target, filesystem) = own
        if filesystem not in _LOCAL_LINUX | {"apfs"}:
            raise ValueError("Vault storage is not a supported local filesystem")
        if any(other != key and mount[2].is_relative_to(root) for other, mount in mounts.items()):
            raise ValueError("Vault contains a nested mount")
        return key, device, mount_root, target, filesystem
    if os.name == "nt":
        from ctypes import wintypes as w

        drive_type = _windows_api("GetDriveTypeW", w.UINT, w.LPCWSTR)
        # Removable and fixed local drives. UNC and mapped network paths cannot qualify.
        if root.drive.startswith("\\") or drive_type(root.anchor) not in (2, 3):
            raise ValueError("Vault storage is not a supported local volume")
        volume = ctypes.create_unicode_buffer(32)
        volume_info = _windows_api("GetVolumeInformationW", w.BOOL, w.LPCWSTR, w.LPWSTR, w.DWORD,
                                  w.LPDWORD, w.LPDWORD, w.LPDWORD, w.LPWSTR, w.DWORD)
        if not volume_info(root.anchor, None, 0, None, None, None, volume, len(volume)) or volume.value != "NTFS":
            raise ValueError("Vault storage is not an NTFS volume")
        return root.lstat().st_dev, volume.value
    raise ValueError("Vault mount identity is unavailable")


def canonical_relative(root: str | Path, relative: str, *, prospective: bool = False,
                       allow_hardlinks: bool = False, allow_file_symlink: bool = False,
                       allow_reserved: bool = False, literal_backslash: bool = False) -> str:
    """Return the actual directory entries, with any missing suffix left literal."""
    parts = relative.split("/") if relative else []
    def valid(part):
        return (valid_component(part, literal_backslash=literal_backslash)
                and (allow_reserved or part.lower() not in EXCLUDED_DIRS))

    if not all(map(valid, parts)):
        raise ValueError("Invalid vault-relative path")
    root = Path(root)
    if os.name == "nt" and root.name:
        _windows_entry(root, allow_symlink=False)
    linux = sys.platform.startswith("linux")
    if linux:
        root, root_info, root_mount = _linux_entry(root, mount=True)
    else:
        root_info = root.lstat()
        mounts = _mounts()
        nested = {mount[2] for mount in mounts.values() if mount[2] != root and mount[2].is_relative_to(root)}
    if not stat.S_ISDIR(root_info.st_mode):
        raise ValueError("Vault must be a physical directory")
    resolved = []
    parent = root
    for i, part in enumerate(parts):
        final = i == len(parts) - 1
        try:
            if linux:
                node, info, mount_id = _linux_entry(parent / part, mount=True)
                if mount_id != root_mount or node.parent != parent:
                    raise ValueError("Vault path crosses a mount or alias")
                actual = node.name
            else:
                actual, info = _entry(parent, part, allow_symlink=allow_file_symlink and final)
        except FileNotFoundError:
            if prospective:
                return "/".join(resolved + parts[i:])
            raise
        resolved.append(actual)
        parent /= actual
        if not valid(actual):
            raise ValueError("Invalid vault-relative path")
        if info.st_dev != root_info.st_dev or not linux and parent in nested:
            raise ValueError("Vault path crosses a mount")
        if stat.S_ISDIR(info.st_mode):
            continue
        if final and allow_file_symlink and stat.S_ISLNK(info.st_mode):
            link = os.readlink(parent)
            if os.name == "nt" and link.startswith("\\\\?\\") and link[5:7] == ":\\":
                link = link[4:]
            target = Path(os.path.abspath(parent.parent / link))
            if not target.is_relative_to(root):
                raise ValueError("Path traversal detected")
            resolved = canonical_relative(root, target.relative_to(root).as_posix(),
                                          allow_hardlinks=allow_hardlinks, allow_reserved=allow_reserved,
                                          literal_backslash=literal_backslash)
            if not stat.S_ISREG((root / resolved).lstat().st_mode):
                raise ValueError("The target is not a regular file")
            return resolved
        if not final or not stat.S_ISREG(info.st_mode) or not (allow_hardlinks or info.st_nlink == 1):
            raise ValueError("Unsafe vault entry")
    return "/".join(resolved)


def path_is_safe(root: str | Path, relative: str, *, prospective: bool = False, allow_hardlinks: bool = False,
                 raise_io: bool = False) -> bool:
    """Check physical safety, including for server-internal relative paths."""
    try:
        canonical_relative(root, relative, prospective=prospective, allow_hardlinks=allow_hardlinks,
                           allow_reserved=True)
        return True
    except OSError:
        if raise_io:
            raise
    except (ValueError, RuntimeError):
        pass
    return False


def _case_rules(parent: Path) -> tuple[bool | None, bool | None]:
    """Return proven case sensitivity and whether normalization can alias names."""
    if sys.platform.startswith("linux"):
        import array
        import fcntl

        fs = (ctypes.c_long * 32)()
        if ctypes.CDLL(None).statfs(os.fsencode(parent), ctypes.byref(fs)):
            return None, None
        if fs[0] in {0xEF53, 0x794C7630, 0x01021994}:  # ext4, overlay, tmpfs
            flags = array.array("L", [0])
            fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                get_flags = 0x80006601 | (flags.itemsize << 16)  # FS_IOC_GETFLAGS
                fcntl.ioctl(fd, get_flags, flags, True)
                folded = bool(flags[0] & 0x40000000)  # FS_CASEFOLD_FL
                return not folded, folded
            finally:
                os.close(fd)
    elif sys.platform == "darwin":
        class AttrList(ctypes.Structure):
            _fields_ = [("count", ctypes.c_uint16), ("reserved", ctypes.c_uint16),
                        ("common", ctypes.c_uint32), ("volume", ctypes.c_uint32),
                        ("directory", ctypes.c_uint32), ("file", ctypes.c_uint32),
                        ("fork", ctypes.c_uint32)]

        fields = AttrList(count=5, volume=0x80020000)  # ATTR_VOL_INFO | ATTR_VOL_CAPABILITIES
        buffer = (ctypes.c_uint32 * 9)()
        if ctypes.CDLL(None).getattrlist(os.fsencode(parent), ctypes.byref(fields),
                                        ctypes.byref(buffer), ctypes.sizeof(buffer), 0) == 0 and buffer[5] & 0x100:
            return bool(buffer[1] & 0x100), True  # VOL_CAP_FMT_CASE_SENSITIVE
    elif os.name == "nt":
        from ctypes import wintypes as w

        create = _windows_api("CreateFileW", w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID,
                              w.DWORD, w.DWORD, w.HANDLE)
        handle = create(str(parent), 0x80, 7, None, 3, 0x02200000, None)
        if handle != ctypes.c_void_p(-1).value:
            try:
                flags = w.DWORD()
                get_info = _windows_api("GetFileInformationByHandleEx", w.BOOL, w.HANDLE,
                                        ctypes.c_int, w.LPVOID, w.DWORD)
                if get_info(handle, 23, ctypes.byref(flags), ctypes.sizeof(flags)):  # FileCaseSensitiveInfo
                    return bool(flags.value & 1), False
            finally:
                _windows_api("CloseHandle", w.BOOL, w.HANDLE)(handle)
    return None, None


def _missing_names(parent: Path | None, left: str, right: str) -> bool | None:
    try:
        sensitive, normalized = _case_rules(parent) if parent is not None else (None, None)
    except OSError:
        sensitive, normalized = None, None
    if sensitive is True and normalized is False:
        return False
    if left.isascii() and right.isascii():
        if left.lower() != right.lower() or sensitive is True:
            return False
        if sensitive is False:
            return True
    # Unicode equivalence on absent names cannot be inferred from Python's tables.
    return None


def compare_prefix(root: Path | None, left: tuple[str, ...], right: tuple[str, ...]) -> bool | None:
    """Compare equal-length relative prefixes with uncertainty for absent names."""
    if left == right:
        return True
    parent = root
    uncertain = False
    for a, b in zip(left, right, strict=True):
        entries = []
        if parent is not None:
            for name in (a, b) if a != b else (a,):
                try:
                    entries.append(_entry(parent, name))
                except FileNotFoundError:
                    entries.append(None)
                except (OSError, ValueError):
                    return None
        existing = [entry for entry in entries if entry is not None]
        if a != b:
            if len(existing) == 2:
                if existing[0][0] != existing[1][0]:
                    return False
            elif existing:
                return False
            else:
                same = _missing_names(parent, a, b)
                if same is False:
                    return False
                uncertain |= same is None
        if existing and stat.S_ISDIR(existing[0][1].st_mode) and not stat.S_ISLNK(existing[0][1].st_mode):
            parent = parent / existing[0][0]
        else:
            parent = None
    return None if uncertain else True


def _ancestors(path: Path) -> dict[tuple[int, int], tuple[Path, tuple[str, ...]]]:
    result = {}
    tail = ()
    while True:
        try:
            info = path.stat()
        except FileNotFoundError:
            pass
        else:
            if info.st_ino:
                result[info.st_dev, info.st_ino] = path, tail
        if path == path.parent:
            return result
        tail = (path.name, *tail)
        path = path.parent


def _overlap(left: Path, right: Path, mounts: dict) -> bool:
    a, b = _resolved(left), _resolved(right)
    for x, y in ((left, right), (a, b)):
        # pathlib folds all Windows paths, even below a case-sensitive directory.
        common = min(len(x.parts), len(y.parts))
        if x.parts[:common] == y.parts[:common]:
            return True
    loc_a, loc_b = _mount_location(a, mounts), _mount_location(b, mounts)
    if loc_a and loc_b and loc_a[0] == loc_b[0]:
        if loc_a[1].is_relative_to(loc_b[1]) or loc_b[1].is_relative_to(loc_a[1]):
            return True
    # Compare from the deepest common physical ancestor, including alternate mounts.
    ancestors_a, ancestors_b = _ancestors(a), _ancestors(b)
    for identity, (parent, tail_a) in ancestors_a.items():
        if identity not in ancestors_b:
            continue
        _, tail_b = ancestors_b[identity]
        common = min(len(tail_a), len(tail_b))
        return compare_prefix(parent, tail_a[:common], tail_b[:common]) is not False
    return False


def validate_layout(index_root: str, vault_paths: Sequence[str], private_files: Sequence[str] = ()) -> None:
    mounts = _mounts()
    roots = [Path(path) for path in vault_paths]
    for i, root in enumerate(roots):
        if any(_overlap(root, other, mounts) for other in roots[i + 1:]):
            raise ValueError("Vault storage roots overlap")
        if _overlap(root, Path(index_root), mounts):
            raise ValueError("Vault and service storage overlap")
        if any(_overlap(root, Path(private), mounts) for private in private_files):
            raise ValueError("Configuration and overrides must stay outside vaults")


def _validate_service_paths(policy: "Policy", vault_id: str) -> None:
    index_root = Path(policy.index_root)
    index = index_root / vault_id
    for path in (index_root, index, index / "index.lance", index / "state"):
        if _resolved(path) != path or path.is_symlink():
            raise ValueError("Shared service storage cannot use links")
        if path.exists() and not path.is_dir():
            raise ValueError("Shared service storage must use directories")
    if os.name == "posix" and index_root.exists():
        info = index_root.lstat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("Shared service storage must be private and operator-owned")


def verify_root(policy: "Policy", vault_id: str, *, reservations: Sequence[Path] = (),
                expected: os.stat_result | None = None) -> bool:
    """Check the directory currently configured, without creating any storage."""
    try:
        root = physical_root(policy.vaults[vault_id].path)
        if expected is not None and not os.path.samestat(expected, root.lstat()):
            return False
        mounts = _mounts()
        root_topology(root, mounts=mounts)
        others = [Path(spec.path) for other, spec in policy.vaults.items() if other != vault_id]
        if any(_overlap(root, peer, mounts) for peer in (*others, *reservations)):
            return False
        lock_path = Path(policy.lock_path)
        index = Path(policy.index_root)
        controls = (index, lock_path, *(Path(path) for path in policy.private_files))
        if (_overlap(lock_path, index, mounts) or any(_overlap(vault, control, mounts)
                for vault in (root, *others, *reservations) for control in controls)):
            return False
        _validate_service_paths(policy, vault_id)
        return True
    except (OSError, ValueError, KeyError, AttributeError, RuntimeError):
        return False


def logical_path(rel, *, local=False):
    try:
        if local:
            if not all(valid_component(part, literal_backslash=True) for part in rel.split("/")):
                raise ValueError
        else:
            path_parts(rel)
        if len(rel) > 4096:
            raise ValueError
    except ValueError:
        raise ValueError("NOT_FOUND") from None
    return rel


def checked_path(config, rel, *, prospective=False, managed=False, read_alias=False):
    local = config.shared_vault is None and not config.excluded_tags
    logical_path(rel, local=local)
    root = Path(config.vault_path)
    if config.active.identity is not None and not os.path.samestat(root.stat(), config.active.identity):
        raise ValueError("VAULT_NOT_AVAILABLE")
    rel = canonical_relative(root, rel, prospective=prospective, allow_hardlinks=managed,
                             allow_file_symlink=local and read_alias, literal_backslash=local)
    path = root / rel
    try:
        info = path.lstat()
    except FileNotFoundError:
        if prospective:
            return path
        raise
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("NOT_FOUND")
    if info.st_nlink != 1:
        from ..core.split_transaction import managed_link
        if not managed or not managed_link(config, rel):
            raise ValueError("NOT_FOUND")
    return path


def read_bytes(config, rel):
    path = checked_path(config, rel, managed=True)
    before = path.lstat()
    if before.st_size > config.max_source_bytes:
        raise OSError("Source limit exceeded")
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (not os.path.samestat(before, opened)
                or (before.st_size, before.st_mtime_ns) != (opened.st_size, opened.st_mtime_ns)):
            raise OSError("File replaced during read")
        raw = stream.read(opened.st_size + 1)
        # Windows path and handle ctime can mean creation and change time
        # respectively. Compare each with its own earlier sample.
        def stamp(info):
            return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

        if (len(raw) != opened.st_size or stamp(os.fstat(stream.fileno())) != stamp(opened)
                or stamp(path.lstat()) != stamp(before)):
            raise OSError("File changed during read")
    return raw
