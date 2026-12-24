"""Linux-only durable split writes. Never restrict a reusable worker thread."""

import ctypes
import os
import platform
import stat
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context

from .atomic_write import mark_mutation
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
        unsupported()
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.syscall(444, 0, 0, 1) < 3 or not hasattr(libc, "renameat2"):
        unsupported()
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
    return libc


def confined(config, action, *args):
    def run():
        with Storage(config.vault_path, config.root_identity) as store:
            try:
                store.libc = _confine(store.fd)
                os.fsync(store.fd)
            except OSError:
                unsupported()
            return action(store, config, *args)

    with ThreadPoolExecutor(max_workers=1) as worker:
        try:
            return worker.submit(copy_context().run, run).result()
        except OSError:
            unsupported()


def _mount(fd):
    with open(f"/proc/self/fdinfo/{fd}") as info:
        for line in info:
            if line.startswith("mnt_id:"):
                return line
    unsupported()


def _private(info):
    require(info.st_uid == os.geteuid() and not info.st_mode & 0o077)


class Storage:
    def __init__(self, path, expected=None):
        self.path = os.path.abspath(path)
        self.expected = expected
        self.directories = {}

    def __enter__(self):
        if platform.system() != "Linux" or not hasattr(os, "O_NOFOLLOW"):
            unsupported()
        self.flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        self.fd = os.open("/", self.flags)
        try:
            for name in self.path.split("/"):
                if name:
                    new = os.open(name, self.flags, dir_fd=self.fd)
                    os.close(self.fd)
                    self.fd = new
            self.mount = _mount(self.fd)
            self.directories[""] = identity(os.fstat(self.fd))
            if self.expected is not None:
                require(os.path.samestat(os.fstat(self.fd), self.expected))
                self.check_root()
            return self
        except BaseException:
            os.close(self.fd)
            raise

    def __exit__(self, *exc):
        os.close(self.fd)

    def check_root(self):
        require(os.path.samestat(os.stat(self.path, follow_symlinks=False), os.fstat(self.fd)))

    @contextmanager
    def directory(self, path):
        fd = os.dup(self.fd)
        try:
            prefix = ""
            for name in path.split("/") if path else ():
                require(name not in ("", ".", ".."))
                new = os.open(name, self.flags, dir_fd=fd)
                os.close(fd)
                fd = new
                prefix = os.path.join(prefix, name)
                info = os.fstat(fd)
                if _mount(fd) != self.mount:
                    unsupported()
                if prefix.split("/")[0] == ROOT:
                    _private(info)
                require(self.directories.setdefault(prefix, identity(info)) == identity(info))
            yield fd
        finally:
            os.close(fd)

    @contextmanager
    def parent(self, path):
        folder, name = os.path.split(path)
        require(name not in ("", ".", "..") and not os.path.isabs(path))
        with self.directory(folder) as fd:
            yield fd, name

    def entries(self, path):
        with self.directory(path) as fd:
            return sorted(os.listdir(fd))

    def mkdir(self, path):
        with self.parent(path) as (fd, name):
            os.mkdir(name, 0o700, dir_fd=fd)
            os.fsync(fd)
        with self.directory(path) as fd:
            if os.listxattr(fd):
                unsupported()

    def stat(self, path):
        with self.parent(path) as (fd, name):
            try:
                return os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return None

    def read(self, path, limit, *, private=False, sync=False, allow_resize=False):
        with self.parent(path) as (fd, name):
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as stream:
                info = os.fstat(stream.fileno())
                require(stat.S_ISREG(info.st_mode))
                if _mount(stream.fileno()) != self.mount or os.listxattr(stream.fileno()):
                    unsupported()
                if private:
                    _private(info)
                if allow_resize and info.st_size != limit:
                    return info, None  # Already divergent. The caller must verify a live hard link.
                require(info.st_size <= limit)
                raw = stream.read(limit + 1)
                require(len(raw) == info.st_size)
                if sync:
                    os.fsync(stream.fileno())
                return info, raw

    def create(self, path, raw, before_link=None, *, metadata=None):
        # A partial write never gets a name. Persist its identity before linking.
        with self.parent(path) as (fd, name):
            with os.fdopen(os.open(".", os.O_TMPFILE | os.O_WRONLY, 0o600, dir_fd=fd), "wb") as stream:
                file = stream.fileno()
                info = os.fstat(file)
                _private(info)
                if os.listxattr(file) or info.st_mode & 0o600 != 0o600:
                    unsupported()
                stream.write(raw)
                stream.flush()
                if metadata is not None:
                    uid, gid, mode = metadata
                    if (uid, gid) != (info.st_uid, info.st_gid):
                        os.fchown(file, uid, gid)
                    os.fchmod(file, stat.S_IMODE(mode))
                    current = os.fstat(file)
                    require([current.st_uid, current.st_gid, current.st_mode] == metadata)
                os.fsync(file)
                if before_link:
                    before_link(identity(info))
                _syscall(self.libc.linkat(file, b"", fd, os.fsencode(name), 0x1000))  # AT_EMPTY_PATH
                os.fsync(fd)

    def publish(self, stage, path):
        with self.parent(stage) as (src, name), self.parent(path) as (dst, leaf):
            self.check_root()
            os.link(name, leaf, src_dir_fd=src, dst_dir_fd=dst, follow_symlinks=False)
            mark_mutation(os.path.join(self.path, path))
            os.fsync(dst)

    def move(self, source, target, *, replace_journal=False, verify_source=None):
        with self.parent(source) as (src, name), self.parent(target) as (dst, leaf):
            self.check_root()
            if verify_source:
                verify_source(src, name)
            flags = 0 if replace_journal else 1  # RENAME_NOREPLACE
            _syscall(self.libc.renameat2(src, os.fsencode(name), dst, os.fsencode(leaf), flags))
            for path in (source, target):
                if not path.startswith(ROOT + "/"):
                    mark_mutation(os.path.join(self.path, path))
            os.fsync(dst)
            os.fsync(src)

    def remove(self, path, *, directory=False, verify_source=None):
        with self.parent(path) as (fd, name):
            self.check_root()
            if verify_source:
                verify_source(fd, name)
            (os.rmdir if directory else os.unlink)(name, dir_fd=fd)
            if verify_source:
                mark_mutation(os.path.join(self.path, path))
            os.fsync(fd)
