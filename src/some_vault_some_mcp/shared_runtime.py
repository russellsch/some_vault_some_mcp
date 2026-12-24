"""Vault ownership and lifecycle. All identities share a runtime, never a client view."""
from __future__ import annotations

import asyncio
import logging
import os
import stat
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import replace
from pathlib import Path

from .core.paths import EXCLUDED_DIRS
from .server import IndexGate

log = logging.getLogger(__name__)


class RootLock:
    """A crash releases the OS lock but leaves the shared journal owner on disk."""

    @staticmethod
    def key(root):
        info = Path(root).stat()
        # Linux device numbers can change across boots. Enrollment also checks f_fsid.
        volume = os.statvfs(root).f_fsid if sys.platform.startswith("linux") else info.st_dev
        if not info.st_ino:
            raise ValueError("No stable vault identity")
        return f"{volume:x}-{info.st_ino:x}.lock"

    def __init__(self, root, *, shared, state_dir=None):
        self.identity = self.key(root)
        folder = Path(os.environ.get("VAULT_LOCK_DIR", Path.home() / ".local/state/some-vault-mcp/locks"))
        if not folder.is_absolute() or folder.resolve().is_relative_to(Path(root).resolve()):
            raise ValueError("Use a private absolute VAULT_LOCK_DIR outside all vaults")
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = folder / self.identity
        self.file = os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), "r+b")
        self.folder = folder
        self.owner = str(state_dir).encode()
        try:
            if os.name == "nt":
                import msvcrt
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK if shared else msvcrt.LK_NBRLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, (fcntl.LOCK_EX if shared else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            self.file.seek(0)
            record = self.file.read()
            if record and (not shared or record != self.owner):
                raise ValueError("Finish shared recovery and finalize outstanding splits first")
            self.pending = bool(record)
            if self.key(root) != self.identity:
                raise ValueError("Vault changed during startup")
        except BaseException:
            self.close()
            raise

    def mark(self, pending):
        if pending == self.pending:
            return
        if pending:
            self.file.seek(0)
            self.file.write(self.owner)
            self.file.flush()
        else:
            self.file.truncate(0)
        os.fsync(self.file.fileno())
        directory = os.open(self.folder, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        self.pending = pending

    def close(self):
        self.file.close()


def logical_path(rel):
    if (not isinstance(rel, str) or not rel or len(rel) > 4096 or "\\" in rel or "\x00" in rel
            or rel[1:2] == ":" or any(p in ("", ".", "..") or p.lower() in EXCLUDED_DIRS
                                        for p in rel.split("/"))):
        raise ValueError("NOT_FOUND")
    return rel


def checked_path(config, rel, *, prospective=False, managed=False):
    from .shared_storage import path_is_safe
    logical_path(rel)
    root = Path(config.vault_path)
    if config.root_identity is not None and not os.path.samestat(root.stat(), config.root_identity):
        raise ValueError("VAULT_NOT_AVAILABLE")
    if not path_is_safe(root, rel, prospective=prospective, allow_hardlinks=managed, raise_io=True):
        raise ValueError("NOT_FOUND")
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
        from .shared_mutations import managed_link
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
        if not os.path.samestat(before, opened):
            raise OSError("File replaced during read")
        raw = stream.read(opened.st_size + 1)
        if len(raw) != opened.st_size or os.fstat(stream.fileno()).st_ctime_ns != before.st_ctime_ns:
            raise OSError("File changed during read")
    return raw


class Runtime:
    def __init__(self, policy, vault, base, provider, navigation_only):
        self.policy, self.vault = policy, vault
        spec = policy.vaults[vault]
        self.features = spec.features
        folder = Path(policy.index_root) / vault
        self.state_dir = folder / "state"
        self.config = replace(base, vault_path=str(spec.path), db_path=str(folder / "index.lance"))
        self.config.enable_note_editing = self.features["editing"]
        self.config.enable_note_split_apply = self.features["splitting"]
        self.config.note_split_grammar = "basic-v1"
        self.provider = provider
        self.navigation_only = navigation_only
        self.lock = None
        self.gate = IndexGate()
        # A cancelled request cannot release the mutation gate while its write is running.
        self.operations = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vault-io")
        self.closed = False
        self.index_lock = threading.Lock()
        self.watcher = self.worker = None
        self.ready = False
        self.offline = False

    def valid(self):
        from .shared_storage import verify_root
        if self.lock is None or self.offline:
            return False
        if not verify_root(self.policy, self.vault) and self.ready:
            self.ready = False
            self.gate.set_failed("Storage disconnected")
            if not self.closed:
                # Never join a watcher or a search executor from its own callback.
                self.operations.submit(self._stop_disconnected)
        return self.ready

    def _stop_disconnected(self):
        if not self.ready:
            self.stop_index()

    async def io(self, function, *args):
        if self.closed:
            raise ValueError("VAULT_NOT_AVAILABLE")
        return await asyncio.get_running_loop().run_in_executor(self.operations, copy_context().run, function, *args)

    def activate(self, *, force=False):
        from .shared_storage import verify_root
        from .shared_mutations import needs_recovery, recover_shared, outstanding
        if not verify_root(self.policy, self.vault):
            return
        if self.lock is None:
            self.lock = RootLock(self.config.vault_path, shared=True, state_dir=self.state_dir)
        elif self.lock.identity != RootLock.key(self.config.vault_path):
            raise ValueError("Vault ownership changed")
        claim = os.stat(self.config.vault_path, follow_symlinks=False)
        if (not verify_root(self.policy, self.vault)
                or not os.path.samestat(claim, os.stat(self.config.vault_path, follow_symlinks=False))
                or self.lock.identity != RootLock.key(self.config.vault_path)):
            raise ValueError("VAULT_NOT_AVAILABLE")
        self.config.root_identity = claim
        if self.navigation_only:
            if needs_recovery(self.config, self.state_dir, self.vault):
                raise ValueError("Recovery requires writable startup")
        else:
            self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            recover_shared(self.config, self.state_dir, self.vault)
            if not verify_root(self.policy, self.vault):
                raise ValueError("VAULT_NOT_AVAILABLE")
            self.lock.mark(outstanding(self.config, self.state_dir))
        self.ready = True
        if self.features["semantic_search"] and not self.navigation_only:
            self.worker = threading.Thread(target=self.start_index, args=(force,), daemon=True)
            self.worker.start()

    def start_index(self, force):
        from .core.watcher import start_watcher
        from .core.indexer import has_compatible_index
        cfg = self.config
        try:
            if self.provider is None:
                raise ValueError("Embedding provider unavailable")
            self.watcher = start_watcher(cfg.vault_path, cfg.db_path, self.provider, buffering=True,
                                         index_options=self.index_options())
            if not self.watcher:
                raise ValueError("Watcher unavailable")
            rebuild = force or not has_compatible_index(cfg.db_path, self.provider, shared=True)
            self.reindex(startup=True, rebuild=rebuild)
        except Exception:
            log.exception("Index startup failed for %s", self.vault)
            self.gate.set_failed("Index unavailable")

    def index_options(self):
        return dict(verify_root=self.valid, shared_config=self.config)

    def reindex(self, path=None, *, startup=False, rebuild=True):
        from .core.indexer import full_index, incremental_index
        if not self.index_lock.acquire(blocking=False):
            raise ValueError("INDEX_BUSY")
        try:
            if not self.valid() or not self.watcher or not self.features["semantic_search"]:
                raise ValueError("INDEX_UNAVAILABLE")
            cfg = self.config
            args = (cfg.vault_path, cfg.db_path, self.provider)
            if rebuild and (not path or self.watcher.is_buffering):
                full_index(*args, watcher=self.watcher, **self.index_options())
            else:
                incremental_index(*args, only_files={path} if path else None,
                                  startup=startup, **self.index_options())
            self.gate.reset_to_ready()
        finally:
            self.index_lock.release()

    def stop_index(self):
        if self.lock:
            from .shared_search import drain_search
            drain_search(self.config.vault_path)
        if self.worker:
            self.worker.join()
            self.worker = None
        with self.index_lock:
            if self.watcher:
                self.watcher.stop()
                self.watcher = None

    def close(self):
        self.closed = True
        self.operations.shutdown(wait=True, cancel_futures=True)
        self._release()

    def _release(self):
        self.ready = False
        self.stop_index()
        if self.lock:
            self.lock.close()
            self.lock = None

    def connect(self, force=False):
        """Retry an absent enrolled mount. Failed recovery requires operator attention."""
        if self.ready or self.offline:
            return
        try:
            if self.lock:
                self.stop_index()
                self.gate = IndexGate()
            self.activate(force=force)
        except Exception:
            log.exception("Vault unavailable: %s", self.vault)
            self.offline = True
            self._release()

    async def reconnect(self):
        if not self.ready and not self.offline:
            await self.io(self.connect)


class Service:
    def __init__(self, policy, base, provider=None, *, navigation_only=False, force=False):
        base = replace(base, excluded_dirs=policy.discovery_exclusions,
                       blocked_path_suffixes=policy.blocked_suffixes)
        self.policy, self.config = policy, base
        self.navigation_only = navigation_only
        self.runtimes = {v: Runtime(policy, v, base, provider, navigation_only) for v in policy.vaults}
        for runtime in self.runtimes.values():
            runtime.connect(force)

    def close(self):
        for runtime in self.runtimes.values():
            runtime.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
