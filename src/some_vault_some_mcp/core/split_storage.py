"""Pinned vault storage for mutation and transaction recovery."""

import ctypes
import errno
import os
import platform
import stat
import struct
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from contextvars import copy_context
from pathlib import Path

from .atomic_write import mark_mutation
from .exclusive_move import exclusive_move_at
from .note_source import EditError

ROOT = ".vault-mcp-transactions"


def unsupported():
    raise EditError("UNSUPPORTED_FILESYSTEM", "Safe split storage is unavailable.")


def require(condition):
    if not condition:
        raise EditError("NEEDS_ATTENTION", "Preserve the journal and inspect the vault.")


def identity(info):
    return [info.st_dev, info.st_ino]


def _syscall(result):
    if result < 0:
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number))
    return result


def _confine(fd):
    # Landlock ABI 3 includes REFER (cross-directory links/moves) and TRUNCATE.
    if platform.system() != "Linux" or platform.machine() not in ("x86_64", "aarch64"):
        return False
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.syscall(444, 0, 0, 1) < 3:
        return False
    mask = ctypes.c_uint64((1 << 1) | (1 << 4) | (1 << 5) | (1 << 7) |
                           (1 << 8) | (1 << 13) | (1 << 14))
    rules = _syscall(libc.syscall(444, ctypes.byref(mask), 8, 0))
    try:
        rule = (ctypes.c_uint64 * 2)(mask.value, fd)
        _syscall(libc.syscall(445, rules, 1, ctypes.byref(rule), 0))
        _syscall(libc.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
        _syscall(libc.syscall(446, rules, 0))
    finally:
        os.close(rules)
    return True


def confined(config, action, *args):
    def run():
        with Storage(config.vault_path, config.root_identity) as store:
            try:
                store.anonymous = _confine(store.fd)
                store.sync(store.fd)
            except OSError:
                unsupported()
            return action(store, config, *args)

    with ThreadPoolExecutor(max_workers=1) as worker:
        try:
            return worker.submit(copy_context().run, run).result()
        except OSError:
            unsupported()


def _mount(fd):
    statx = getattr(ctypes.CDLL(None, use_errno=True), "statx", None)
    if statx is not None:
        # The Linux UAPI places the mount ID at byte 144 in the fixed 256-byte result.
        data = ctypes.create_string_buffer(256)
        if statx(fd, b"", 0x1000, 0x1000, data) == 0 and struct.unpack_from("=I", data)[0] & 0x1000:
            return struct.unpack_from("=Q", data, 144)[0]
    with open(f"/proc/self/fdinfo/{fd}") as info:
        for line in info:
            if line.startswith("mnt_id:"):
                return int(line.partition(":")[2])
    unsupported()


def _parts(path):
    # Internal callers also use os.path.join on Windows.
    if os.sep != "/":
        path = path.replace(os.sep, "/")
    names = path.split("/") if path else []
    for name in names:
        require(name not in ("", ".", "..") and "\0" not in name)
        if os.name == "nt":
            require(not name.endswith((".", " ")) and not Path(name).is_reserved()
                    and not any(character in ':*?"<>|' or ord(character) < 32 for character in name))
    return names


def _plain(info):
    return not (stat.S_ISLNK(info.st_mode) or
                getattr(info, "st_file_attributes", 0) & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT


def _winapi(library, name, restype, *argtypes):
    api = getattr(ctypes.WinDLL(library, use_last_error=True), name)
    api.restype = restype
    api.argtypes = argtypes
    return api


def _wincheck(result):
    if not result:
        raise ctypes.WinError()
    return result


_PTR = ctypes.c_void_p
_UINT = ctypes.c_uint32
_STR = ctypes.c_wchar_p
_PRIVATE_DACL = "D:P(A;OICI;FA;;;OW)"  # Protected ACL granting access to the owner.


@contextmanager
def _win_descriptor(sddl):
    descriptor = _PTR()
    convert = _winapi("advapi32", "ConvertStringSecurityDescriptorToSecurityDescriptorW",
                      ctypes.c_int, _STR, _UINT, ctypes.POINTER(_PTR), _PTR)
    _wincheck(convert(sddl, 1, ctypes.byref(descriptor), None))
    try:
        yield descriptor
    finally:
        _winapi("kernel32", "LocalFree", _PTR, _PTR)(descriptor)


def _win_security(path, flags):
    # Win32 reports the required size before returning the security descriptor.
    size = _UINT()
    get = _winapi("advapi32", "GetFileSecurityW", ctypes.c_int, _STR, _UINT,
                  _PTR, _UINT, ctypes.POINTER(_UINT))
    get(path, flags, None, 0, ctypes.byref(size))
    if not size.value:
        raise ctypes.WinError()
    descriptor = ctypes.create_string_buffer(size.value)
    _wincheck(get(path, flags, descriptor, size.value, ctypes.byref(size)))
    return _win_security_text(descriptor, flags)


def _win_security_text(descriptor, flags):
    string = _STR()
    convert = _winapi("advapi32", "ConvertSecurityDescriptorToStringSecurityDescriptorW",
                      ctypes.c_int, _PTR, _UINT, _UINT, ctypes.POINTER(_STR), _PTR)
    _wincheck(convert(descriptor, 1, flags, ctypes.byref(string), None))
    try:
        return string.value
    finally:
        _winapi("kernel32", "LocalFree", _PTR, _PTR)(string)


def _win_inherited_security(parent):
    current = _winapi("kernel32", "GetCurrentProcess", _PTR)()
    token = _PTR()
    open_token = _winapi("advapi32", "OpenProcessToken", ctypes.c_int, _PTR, _UINT, ctypes.POINTER(_PTR))
    _wincheck(open_token(current, 8, ctypes.byref(token)))  # TOKEN_QUERY
    try:
        # Generic file read, write, execute and all-access rights.
        mapping = (_UINT * 4)(0x120089, 0x120116, 0x1200A0, 0x1F01FF)
        create = _winapi("advapi32", "CreatePrivateObjectSecurityEx", ctypes.c_int, _PTR, _PTR,
                         ctypes.POINTER(_PTR), _PTR, ctypes.c_int, _UINT, _PTR, _PTR)
        result = _PTR()
        with _win_descriptor(_win_security(parent, 7)) as descriptor:
            _wincheck(create(descriptor, None, ctypes.byref(result), None, False, 1, token, mapping))
        try:
            return _win_security_text(result, 7)
        finally:
            _winapi("advapi32", "DestroyPrivateObjectSecurity", ctypes.c_int, ctypes.POINTER(_PTR))(
                ctypes.byref(result))
    finally:
        _winapi("kernel32", "CloseHandle", ctypes.c_int, _PTR)(token)


def _win_check_streams(path):
    class Stream(ctypes.Structure):
        _fields_ = [("size", ctypes.c_int64), ("name", ctypes.c_wchar * 296)]

    stream = Stream()
    first = _winapi("kernel32", "FindFirstStreamW", _PTR, _STR, ctypes.c_int, _PTR, _UINT)
    handle = first(path, 0, ctypes.byref(stream), 0)
    if handle == _PTR(-1).value:
        if ctypes.get_last_error() != 38:  # ERROR_HANDLE_EOF
            raise ctypes.WinError()
        return
    try:
        if stream.name != "::$DATA":
            unsupported()
        next_stream = _winapi("kernel32", "FindNextStreamW", ctypes.c_int, _PTR, _PTR)
        if next_stream(handle, ctypes.byref(stream)):
            unsupported()
        if ctypes.get_last_error() != 38:
            raise ctypes.WinError()
    finally:
        _winapi("kernel32", "FindClose", ctypes.c_int, _PTR)(handle)


def _private(info, path=None, *, directory=False):
    if os.name == "nt":
        flags, _, ace = _win_security(path, 4).removeprefix("D:").partition("(")
        if directory:
            require("P" in flags and ace == "A;OICI;FA;;;OW)")
        else:
            require(ace == "A;ID;FA;;;OW)")
    else:
        require(info.st_uid == os.geteuid() and not info.st_mode & 0o077)


@contextmanager
def _pin_windows(path, access=0xA1):
    create = _winapi("kernel32", "CreateFileW", _PTR, _STR, _UINT, _UINT, _PTR, _UINT, _UINT, _PTR)
    # Read/write sharing permits normal vault activity. Omitting delete sharing pins the name.
    handle = create(path, access, 3, None, 3, 0x02200000, None)
    if handle == _PTR(-1).value:
        raise ctypes.WinError()
    try:
        yield handle
    finally:
        _winapi("kernel32", "CloseHandle", ctypes.c_int, _PTR)(handle)


def _fd_xattrs(fd):
    if hasattr(os, "listxattr"):
        return {name: os.getxattr(fd, name).hex() for name in os.listxattr(fd)}
    if sys.platform != "darwin":
        unsupported()
    libc = ctypes.CDLL(None, use_errno=True)
    libc.flistxattr.argtypes = [ctypes.c_int, _PTR, ctypes.c_size_t, ctypes.c_int]
    libc.flistxattr.restype = ctypes.c_ssize_t
    libc.fgetxattr.argtypes = [ctypes.c_int, ctypes.c_char_p, _PTR, ctypes.c_size_t, _UINT, ctypes.c_int]
    libc.fgetxattr.restype = ctypes.c_ssize_t
    length = _syscall(libc.flistxattr(fd, None, 0, 0))
    if not length:
        return {}
    names = ctypes.create_string_buffer(length)
    count = _syscall(libc.flistxattr(fd, names, length, 0))
    values = {}
    for name in names.raw[:count].rstrip(b"\0").split(b"\0"):
        length = _syscall(libc.fgetxattr(fd, name, None, 0, 0, 0))
        value = ctypes.create_string_buffer(length)
        count = _syscall(libc.fgetxattr(fd, name, value, length, 0, 0))
        values[os.fsdecode(name)] = value.raw[:count].hex()
    return values


def _set_xattr(fd, name, value):
    raw = bytes.fromhex(value)
    if hasattr(os, "setxattr"):
        os.setxattr(fd, name, raw)
    else:
        call = ctypes.CDLL(None, use_errno=True).fsetxattr
        call.argtypes = [ctypes.c_int, ctypes.c_char_p, _PTR, ctypes.c_size_t, _UINT, ctypes.c_int]
        _syscall(call(fd, os.fsencode(name), raw, len(raw), 0, 0))


def _mac_acl(fd, value=None):
    libc = ctypes.CDLL(None, use_errno=True)
    libc.acl_get_fd_np.argtypes = [ctypes.c_int, ctypes.c_int]
    libc.acl_get_fd_np.restype = _PTR
    libc.acl_from_text.argtypes = [ctypes.c_char_p]
    libc.acl_from_text.restype = _PTR
    libc.acl_free.argtypes = [_PTR]
    acl = libc.acl_get_fd_np(fd, 0x100) if value is None else libc.acl_from_text(value.encode())
    if not acl:
        if value is None and ctypes.get_errno() == errno.ENOENT:
            return ""
        _syscall(-1)
    try:
        if value is not None:
            libc.acl_set_fd_np.argtypes = [ctypes.c_int, _PTR, ctypes.c_int]
            _syscall(libc.acl_set_fd_np(fd, acl, 0x100))
            return
        libc.acl_to_text.argtypes = [_PTR, _PTR]
        libc.acl_to_text.restype = _PTR
        address = libc.acl_to_text(acl, None)
        if not address:
            _syscall(-1)
        try:
            text = ctypes.string_at(address).decode()
            return text if any(line and not line.startswith("!") for line in text.splitlines()) else ""
        finally:
            libc.acl_free(address)
    finally:
        libc.acl_free(acl)


class Storage:
    def __init__(self, path, expected=None):
        self.path = os.path.abspath(path)
        self.expected = expected
        self.directories = {}
        self.stack = ExitStack()
        self.anonymous = False

    def __enter__(self):
        try:
            if os.name == "nt":
                # Pin all ancestors so a path-based Win32 call cannot cross a renamed parent.
                root = Path(self.path)
                for ancestor in (*reversed(root.parents), root):
                    name = str(ancestor)
                    self.stack.enter_context(_pin_windows(name))
                    info = os.lstat(name)
                    require(_plain(info) and stat.S_ISDIR(info.st_mode))
                self.fd = self.path
            else:
                self.flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                fd = os.open("/", self.flags)
                try:
                    for name in Path(self.path).parts[1:]:
                        new = os.open(name, self.flags, dir_fd=fd)
                        os.close(fd)
                        fd = new
                except BaseException:
                    os.close(fd)
                    raise
                self.fd = fd
                self.stack.callback(os.close, fd)
            info = self.parent_stat(self.fd)
            self.device = info.st_dev
            self.mount = _mount(self.fd) if sys.platform == "linux" else None
            self.directories[""] = identity(info)
            if self.expected is not None:
                require(os.path.samestat(info, self.expected))
            self.check_root()
            return self
        except BaseException:
            self.stack.close()
            raise

    def __exit__(self, *exc):
        self.stack.close()

    @staticmethod
    def parent_stat(parent):
        return os.lstat(parent) if os.name == "nt" else os.fstat(parent)

    def parent_identity(self, parent):
        return identity(self.parent_stat(parent))

    def check_root(self):
        require(self.parent_identity(self.fd) == identity(os.lstat(self.path)) == self.directories[""])
        if self.mount is not None:
            fd = os.open(self.path, self.flags)
            try:
                require(self.parent_identity(fd) == self.directories[""])
                self._same_volume(os.fstat(fd), fd)
            finally:
                os.close(fd)

    def _same_volume(self, info, fd=None):
        if info.st_dev != self.device or (self.mount is not None and fd is not None and _mount(fd) != self.mount):
            unsupported()

    @contextmanager
    def directory(self, path):
        names = _parts(path)
        with ExitStack() as windows:
            fd = self.fd if os.name == "nt" else os.dup(self.fd)
            try:
                self.check_root()
                for index, name in enumerate(names, 1):
                    require(name in os.listdir(fd))
                    prefix = "/".join(names[:index])
                    if os.name == "nt":
                        fd = os.path.join(fd, name)
                        windows.enter_context(_pin_windows(fd))
                    else:
                        new = os.open(name, self.flags, dir_fd=fd)
                        os.close(fd)
                        fd = new
                    info = self.parent_stat(fd)
                    require(_plain(info) and stat.S_ISDIR(info.st_mode))
                    self._same_volume(info, fd)
                    if names[0] in (ROOT, ".vault-mcp-stages"):
                        _private(info, fd, directory=True)
                    require(self.directories.setdefault(prefix, identity(info)) == identity(info))
                yield fd
            finally:
                if os.name != "nt":
                    os.close(fd)

    @contextmanager
    def parent(self, path):
        names = _parts(path)
        require(names)
        with self.directory("/".join(names[:-1])) as fd:
            yield fd, names[-1]

    @staticmethod
    def sync(parent):
        if os.name != "nt":
            os.fsync(parent)
            return
        # NTFS may reject directory flushes. File writes and renames have their own flush.
        with _pin_windows(parent, access=0x40000000) as handle:
            flush = _winapi("kernel32", "FlushFileBuffers", ctypes.c_int, _PTR)
            if not flush(handle) and ctypes.get_last_error() not in (1, 6):
                raise ctypes.WinError()

    def entries(self, path):
        with self.directory(path) as fd:
            return sorted(os.listdir(fd))

    def mkdir(self, path):
        with self.parent(path) as (fd, name):
            if os.name == "nt":
                dest = os.path.join(fd, name)
                if _parts(path)[0] in (ROOT, ".vault-mcp-stages"):
                    class SecurityAttributes(ctypes.Structure):
                        _fields_ = [("length", _UINT), ("descriptor", _PTR), ("inherit", ctypes.c_int)]

                    with _win_descriptor(_PRIVATE_DACL) as descriptor:
                        attrs = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
                        create = _winapi("kernel32", "CreateDirectoryW", ctypes.c_int, _STR, _PTR)
                        _wincheck(create(dest, ctypes.byref(attrs)))
                else:
                    os.mkdir(dest)
            else:
                os.mkdir(name, 0o700, dir_fd=fd)
            self.sync(fd)
        with self.directory(path) as fd:
            if (os.name != "nt" and _parts(path)[0] in (ROOT, ".vault-mcp-stages") and
                    (_fd_xattrs(fd) or sys.platform == "darwin" and _mac_acl(fd))):
                unsupported()

    def stat_at(self, parent, leaf):
        require(_parts(leaf) == [leaf])
        try:
            if os.name == "nt":
                info = os.lstat(os.path.join(parent, leaf))
            else:
                info = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
            require(_plain(info))
            self._same_volume(info)
            return info
        except FileNotFoundError:
            return None

    def stat(self, path):
        with self.parent(path) as (fd, name):
            return self.stat_at(fd, name)

    @contextmanager
    def _open_at(self, parent, leaf):
        before = self.stat_at(parent, leaf)
        if before is None or leaf not in os.listdir(parent):
            raise FileNotFoundError(errno.ENOENT, "Expected an exact existing entry")
        require(stat.S_ISREG(before.st_mode))
        if os.name == "nt":
            fd = os.open(os.path.join(parent, leaf), os.O_RDONLY | os.O_BINARY)
        else:
            fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            require(_plain(info) and stat.S_ISREG(info.st_mode) and os.path.samestat(info, before))
            self._same_volume(info, fd)
            yield info, stream

    def read_at(self, parent, leaf, limit, *, private=False, sync=False, allow_resize=False):
        with self._open_at(parent, leaf) as (info, stream):
            if private:
                path = os.path.join(parent, leaf) if os.name == "nt" else None
                _private(info, path)
            if allow_resize and info.st_size != limit:
                return info, None  # Already divergent. The caller must verify a live hard link.
            require(info.st_size <= limit)
            raw = stream.read(limit + 1)
            require(len(raw) == info.st_size)
            if sync:
                if os.name == "nt":
                    with _pin_windows(os.path.join(parent, leaf), access=0x40000000) as handle:
                        flush = _winapi("kernel32", "FlushFileBuffers", ctypes.c_int, _PTR)
                        _wincheck(flush(handle))
                else:
                    os.fsync(stream.fileno())
            return info, raw

    def read(self, path, limit, **options):
        with self.parent(path) as (fd, name):
            return self.read_at(fd, name, limit, **options)

    def private_file(self, path, info):
        _private(info, os.path.join(self.path, path) if os.name == "nt" else None)

    def metadata_at(self, parent, leaf):
        with self._open_at(parent, leaf) as (info, stream):
            if os.name == "nt":
                attrs = info.st_file_attributes
                if attrs & ~0xA7:  # Normal, archive, system, hidden and read-only.
                    unsupported()
                path = os.path.join(parent, leaf)
                _win_check_streams(path)
                return {"attrs": attrs, "security": _win_security(path, 7)}
            fd = stream.fileno()
            result = {"posix": [info.st_uid, info.st_gid, info.st_mode], "xattrs": _fd_xattrs(fd)}
            if sys.platform == "darwin":
                result["acl"] = _mac_acl(fd)
                result["flags"] = info.st_flags
                if info.st_flags:
                    unsupported()
            return result

    def metadata(self, path):
        with self.parent(path) as (parent, leaf):
            return self.metadata_at(parent, leaf)

    def metadata_for_create(self, parent):
        if os.name == "nt":
            return {"attrs": 0x20, "security": _win_inherited_security(parent)}  # Archive
        info = os.fstat(parent)
        gid = info.st_gid if info.st_mode & stat.S_ISGID else os.getegid()
        result = {"posix": [os.geteuid(), gid, stat.S_IFREG | 0o600], "xattrs": {}}
        if sys.platform == "darwin":
            if _mac_acl(parent).strip():
                unsupported()
            result.update(acl="", flags=0)
        else:
            default_acl = _fd_xattrs(parent).get("system.posix_acl_default")
            if default_acl:
                raw = bytes.fromhex(default_acl)
                entries = list(struct.iter_unpack("<HHI", raw[4:]))
                masks = {0x01: 6, 0x10: 0, 0x20: 0}
                if not any(tag == 0x10 for tag, *_ in entries):
                    masks[0x04] = 0
                acl = raw[:4] + b"".join(struct.pack("<HHI", tag, access & masks.get(tag, 7), entry)
                                         for tag, access, entry in entries)
                result["posix"][2] = stat.S_IFREG | (entries[0][1] & 6) << 6
                if any(tag == 0x10 for tag, *_ in entries):
                    result["xattrs"]["system.posix_acl_access"] = acl.hex()
        return result

    def _set_metadata(self, fd, parent, leaf, metadata):
        if os.name == "nt":
            path = os.path.join(parent, leaf)
            with _win_descriptor(metadata["security"]) as descriptor:
                call = _winapi("advapi32", "SetFileSecurityW", ctypes.c_int, _STR, _UINT, _PTR)
                _wincheck(call(path, 7, descriptor))
            call = _winapi("kernel32", "SetFileAttributesW", ctypes.c_int, _STR, _UINT)
            _wincheck(call(path, metadata["attrs"]))
            return
        uid, gid, mode = metadata["posix"] if isinstance(metadata, dict) else metadata
        info = os.fstat(fd)
        if (uid, gid) != (info.st_uid, info.st_gid):
            os.fchown(fd, uid, gid)
        os.fchmod(fd, stat.S_IMODE(mode))
        if isinstance(metadata, dict):
            for name, value in metadata["xattrs"].items():
                _set_xattr(fd, name, value)
            if metadata.get("acl"):
                _mac_acl(fd, metadata["acl"])

    def create(self, path, raw, before_link=None, *, metadata=None, opened=None):
        with self.parent(path) as (fd, name):
            flags = os.O_WRONLY
            if self.anonymous:
                file = os.open(".", flags | os.O_TMPFILE, 0o600, dir_fd=fd)
            elif os.name == "nt":
                file = os.open(os.path.join(fd, name), flags | os.O_EXCL | os.O_CREAT | os.O_BINARY, 0o600)
            else:
                file = os.open(name, flags | os.O_EXCL | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            with os.fdopen(file, "wb") as stream:
                info = os.fstat(file)
                if opened is not None:
                    opened(identity(info))
                if os.name != "nt":
                    _private(info)
                elif _parts(path)[0] in (ROOT, ".vault-mcp-stages"):
                    _private(info, os.path.join(fd, name))
                stream.write(raw)
                stream.flush()
                if metadata is not None:
                    self._set_metadata(file, fd, name, metadata)
                os.fsync(file)
                if before_link:
                    before_link(identity(info))
                if self.anonymous:
                    libc = ctypes.CDLL(None, use_errno=True)
                    _syscall(libc.linkat(file, b"", fd, os.fsencode(name), 0x1000))  # AT_EMPTY_PATH
            if isinstance(metadata, dict):
                require(self.metadata_at(fd, name) == metadata)
            self.sync(fd)

    def publish(self, stage, path):
        # Each output and its recovery witness share the staged file's owner-only permissions.
        with self.parent(stage) as (src, name), self.parent(path) as (dst, leaf):
            self.check_root()
            if os.name == "nt":
                os.link(os.path.join(src, name), os.path.join(dst, leaf))
            else:
                os.link(name, leaf, src_dir_fd=src, dst_dir_fd=dst, follow_symlinks=False)
            mark_mutation(os.path.join(self.path, path))
            self.sync(dst)

    def move_at(self, src, name, dst, leaf, *, replace=False):
        require(_parts(name) == [name] and _parts(leaf) == [leaf])
        self.check_root()
        require(name in os.listdir(src))
        exclusive_move_at(src, name, dst, leaf, replace=replace)

    def move(self, source, target, *, replace_journal=False, verify_source=None):
        with self.parent(source) as (src, name), self.parent(target) as (dst, leaf):
            self.check_root()
            if verify_source:
                verify_source(src, name)
            self.move_at(src, name, dst, leaf, replace=replace_journal)
            for path in (source, target):
                if _parts(path)[0] != ROOT:
                    mark_mutation(os.path.join(self.path, path))
            self.sync(dst)
            self.sync(src)

    def remove_at(self, fd, name, *, directory=False):
        require(_parts(name) == [name] and name in os.listdir(fd))
        self.check_root()
        remove = os.rmdir if directory else os.unlink
        if os.name == "nt":
            remove(os.path.join(fd, name))
        else:
            remove(name, dir_fd=fd)

    def remove(self, path, *, directory=False, verify_source=None):
        with self.parent(path) as (fd, name):
            self.check_root()
            if verify_source:
                verify_source(fd, name)
            self.remove_at(fd, name, directory=directory)
            if verify_source and _parts(path)[0] != ROOT:
                mark_mutation(os.path.join(self.path, path))
            self.sync(fd)
