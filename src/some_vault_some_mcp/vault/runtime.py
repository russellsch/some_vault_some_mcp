"""Vault ownership and lifecycle. All identities share a runtime, never a client view."""
from __future__ import annotations

import asyncio
import logging
import os
import stat
import threading
from itertools import chain
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from contextvars import copy_context
from dataclasses import replace
from pathlib import Path

from ..config import ActiveVault
from .ownership import RootLock
from ..server import IndexGate

log = logging.getLogger(__name__)


def logical_path(rel, *, local=False):
    from ..permissions.policy import path_parts
    try:
        if local:
            from ..core.paths import valid_component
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
    from ..shared_storage import canonical_relative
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
        from ..shared_mutations import managed_link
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


class Runtime:
    def __init__(self, policy, vault, base, provider, navigation_only):
        self.policy, self.vault = policy, vault
        self.reservations = {}
        if policy is None:
            from ..permissions.policy import FEATURES
            self.features = dict.fromkeys(FEATURES, True) | {"images": base.enable_images}
            import secrets
            self.config = replace(base)
            self.config.active = ActiveVault(
                lock=base.active.lock,
                identity=base.active.identity or os.stat(base.vault_path),
                token=base.active.lock.activation if base.active.lock else secrets.token_hex(16),
            )
            self.state_dir = None
        else:
            spec = policy.vaults[vault]
            self.features = spec.features
            self.configured = spec.path
            folder = Path(policy.index_root) / vault
            self.state_dir = folder / "state"
            self.config = replace(base, vault_path=str(spec.path), db_path=str(folder / "index.lance"),
                                  shared_vault=vault, protected_tags=policy.protected(vault),
                                  git_auto_commit_enabled=spec.git_auto_commit_enabled,
                                  git_auto_commit_interval_seconds=spec.git_auto_commit_interval_seconds,
                                  enable_note_editing=self.features["editing"],
                                  enable_note_split_apply=self.features["splitting"], note_split_grammar="basic-v1")
        self.provider = provider
        self.navigation_only = navigation_only
        self.lock = None
        self.gate = IndexGate()
        # A cancelled request cannot release the mutation gate while its write is running.
        self.operations = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vault-io")
        self.closed = False
        self.index_lock = threading.Lock()
        self.discovery_lock = threading.Lock()
        self.watcher = self.worker = None
        self.autosave = None
        self.ready = False
        self.offline = False

    @property
    def activation(self):
        return self.config.active.token or None

    def _verified(self):
        from ..shared_storage import verify_root
        peers = [item for (other, _), item in self.reservations.copy().items() if other != self.vault]
        if not verify_root(self.policy, self.vault, reservations=[p for p, _ in peers]):
            return False
        # A detached peer can be renamed under this root without changing its inode.
        # Only walk directory identities when a previously verified peer disappears.
        try:
            root = Path(self.configured).resolve(strict=True)
            missing = set()
            for path, previous in peers:
                try:
                    if os.path.samestat(path.stat(), previous):
                        continue
                except FileNotFoundError:
                    pass
                if previous.st_dev == root.stat().st_dev:
                    missing.add((previous.st_dev, previous.st_ino))
            if missing:
                def fail(error):
                    raise error

                for folder in chain(root.parents, (Path(f) for f, _, _ in os.walk(root, onerror=fail))):
                    info = folder.stat()
                    if (info.st_dev, info.st_ino) in missing:
                        return False
            return True
        except (OSError, ValueError):
            return False

    def _check(self):
        from ..shared_storage import physical_root
        if self.policy is None:
            if (not os.path.samestat(self.config.active.identity, os.stat(self.config.vault_path))
                    or self.config.active.lock and not self.config.active.lock.verify()):
                raise ValueError("VAULT_NOT_AVAILABLE")
            return
        if not self._verified() or physical_root(self.configured) != self.lock.root or not self.lock.verify():
            raise ValueError("VAULT_NOT_AVAILABLE")

    def valid(self):
        if not self.ready or self.offline:
            return False
        try:
            self._check()
        except (OSError, ValueError):
            self.ready = False
            self.gate.set_failed("Storage disconnected")
            if not self.closed:
                self.operations.submit(self._stop_disconnected)
            return False
        return self.ready

    def _stop_disconnected(self):
        if not self.ready:
            self._release()
            self.gate = IndexGate()

    async def io(self, function, *args):
        if self.closed:
            raise ValueError("VAULT_NOT_AVAILABLE")
        return await asyncio.get_running_loop().run_in_executor(self.operations, copy_context().run, function, *args)

    def activate(self, *, force=False):
        from ..shared_storage import physical_root
        from ..shared_mutations import needs_recovery, recover_shared, outstanding
        if not self._verified():
            return
        root = physical_root(self.configured)
        self.lock = RootLock(root, shared=True, state_dir=self.state_dir, configured=self.configured)
        self._check()
        namespace = self.lock.witness or self.lock.activation
        self.reservations[self.vault, namespace] = (root, self.lock.claim)
        database = self.state_dir.parent / ("index-" + namespace + ".lance")
        if database.is_symlink() or database.resolve() != database:
            raise ValueError("Invalid index location")
        config = replace(self.config, vault_path=str(root), db_path=str(database))
        config.active = ActiveVault(lock=self.lock, identity=self.lock.claim, token=self.lock.activation)
        self.config = config
        self.lock.reconcile()
        if self.navigation_only:
            if needs_recovery(self.config, self.state_dir, self.vault):
                raise ValueError("Recovery requires writable startup")
        else:
            Path(self.policy.index_root).mkdir(parents=True, exist_ok=True, mode=0o700)
            self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            recover_shared(self.config, self.state_dir, self.vault)
            self._check()
            self.lock.reconcile()
            self.lock.mark(outstanding(self.config, self.state_dir))
        self.ready = True
        self.start_autosave()
        if self.features["semantic_search"] and not self.navigation_only:
            self.worker = threading.Thread(target=self.start_index, args=(force,), daemon=True)
            self.worker.start()

    def start_autosave(self):
        if self.navigation_only or not self.config.git_auto_commit_enabled:
            log.info("Git autosave vault=%s state=disabled reason=%s", self.vault,
                     "navigation-only" if self.navigation_only else "not-enabled")
            return
        if self.autosave is not None:
            return

        private_paths = [self.config.db_path]
        if self.policy is not None:
            private_paths.extend((self.policy.index_root, *self.policy.private_files))
        else:
            private_paths.extend(value for name in ("VAULT_MCP_OVERRIDES", "some_vault_some_mcp_OVERRIDES")
                                 if (value := os.getenv(name)))
        worker = None
        try:
            from .autosave import AutosaveWorker

            worker = AutosaveWorker(self.config, state_dir=self.state_dir, verify_root=self._check,
                                    private_paths=private_paths)
            worker.start()
        except Exception:
            log.error("Git autosave vault=%s state=paused/error reason=start-failed", self.vault)
            if worker is not None:
                worker.stop()
            return
        self.autosave = worker

    def start_index(self, force):
        from ..core.watcher import start_watcher
        from ..core.indexer import has_compatible_index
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
        activation = self.activation
        return dict(verify_root=lambda: activation == self.activation and self.valid(), shared_config=self.config)

    def reindex(self, path=None, *, startup=False, rebuild=True):
        from ..core.indexer import full_index, incremental_index
        if self.policy is None:
            from ..core.watcher import get_watcher
            self.watcher = get_watcher(self.config.db_path)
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
            if not self.valid():
                raise ValueError("INDEX_UNAVAILABLE")
            self.gate.reset_to_ready()
        finally:
            self.index_lock.release()

    def stop_index(self):
        if self.lock or self.policy is None:
            from ..shared_search import drain_search
            drain_search(self.config.vault_path)
        if self.worker:
            self.worker.join()
            self.worker = None
        with self.index_lock:
            if self.watcher and self.policy is not None:
                self.watcher.stop()
                self.watcher = None

    def close(self):
        self.closed = True
        self.operations.shutdown(wait=True, cancel_futures=True)
        self._release()

    def check_discovery(self):
        # Cancelling asyncio.to_thread leaves the filesystem check running.
        with self.discovery_lock:
            if self.lock:
                self.lock.check()

    def _release(self):
        self.ready = False
        if self.autosave is not None:
            self.autosave.stop()
            self.autosave = None
        self.stop_index()
        with self.discovery_lock:
            if self.lock:
                self.lock.close()
                self.lock = None

    def connect(self, force=False):
        """Retry a disconnected vault. Failed recovery requires operator attention."""
        if self.ready or self.offline:
            return
        try:
            if self.lock:
                self._release()
                self.gate = IndexGate()
            self.activate(force=force)
        except BlockingIOError:
            self._release()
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
        self._closed = False
        self.navigation_only = navigation_only
        self.runtimes = {v: Runtime(policy, v, base, provider, navigation_only) for v in policy.vaults}
        reservations = {}
        for runtime in self.runtimes.values():
            runtime.reservations = reservations
            runtime.connect(force)

    def close(self):
        if self._closed:
            return
        self._closed = True
        # A failed close must not prevent other vaults from draining.
        with ExitStack() as stack:
            for runtime in reversed(self.runtimes.values()):
                stack.callback(runtime.close)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
