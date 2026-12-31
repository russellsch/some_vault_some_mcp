"""Atomic file write utilities with per-path locking.

A private same-volume stage keeps incomplete bytes out of the live tree.
Per-path asyncio.Lock serialises concurrent MCP calls to the same file.
"""

import asyncio
import os
import secrets
import stat
import unicodedata
from collections.abc import Callable
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from weakref import WeakValueDictionary

# Shared vaults have separate worker loops and a per-vault mutation gate.
# Never make a task wait on another event loop's asyncio.Lock.
_locks: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, str], asyncio.Lock] = WeakValueDictionary()
_generations: dict[str, int] = {}


# Request-local validation at the last boundary before publication.
write_guard = ContextVar("write_guard", default=None)
write_root = ContextVar("write_root", default=None)
STAGES = ".vault-mcp-stages"


def _key(path: str) -> str:
    return unicodedata.normalize("NFD", path.casefold())


def file_generation(path: str) -> int:
    """Distinguish even same-inode, same-timestamp path reuse by this server."""
    return _generations.get(os.path.normcase(path), 0)


def mark_mutation(path: str) -> None:
    _generations[os.path.normcase(path)] = file_generation(path) + 1


@asynccontextmanager
async def file_locks(*paths: str):
    """Acquire once per key and in global order, including for case-only moves."""
    keys = {_key(path) for path in paths}
    # Path keys survive replacement. Also coordinate existing hard links and
    # alternate spellings that cannot be derived from Unicode normalization.
    for path in paths:
        with suppress(OSError):
            info = os.stat(path)
            if info.st_ino:
                keys.add(f"ino:{info.st_dev}:{info.st_ino}")
    loop = asyncio.get_running_loop()
    async with AsyncExitStack() as stack:
        for key in sorted(keys):
            await stack.enter_async_context(_locks.setdefault((loop, key), asyncio.Lock()))
        yield


def ensure_parents(store, rel):
    for folder in reversed(Path(rel).parents):
        if folder.parts and store.stat(folder.as_posix()) is None:
            try:
                store.mkdir(folder.as_posix())
            except FileExistsError:
                pass  # Another writer may have just created this directory.


@contextmanager
def _stage_directory(store):
    from .note_source import EditError
    from .split_storage import identity

    if store.stat(STAGES) is None:
        try:
            store.mkdir(STAGES)
        except FileExistsError:
            pass
    with store.parent(STAGES) as (parent, leaf):
        expected = None
        try:
            with store.directory(STAGES) as fd:
                expected = store.parent_identity(fd)
                yield fd
        finally:
            # Windows pins the directory against deletion until it closes.
            with suppress(OSError, EditError):
                current = store.stat_at(parent, leaf)
                if current is not None and identity(current) == expected:
                    store.remove_at(parent, leaf, directory=True)
                    store.sync(parent)


def _publish(full_path, raw, *, create=False, verify=None):
    from .note_source import EditError
    from .split_storage import Storage, identity

    target = Path(os.path.abspath(full_path))
    config = write_root.get()
    root, expected = (config.vault_path, config.active.identity) if config else (target.parent, None)
    rel = target.relative_to(root).as_posix()
    if config is None and create and not target.parent.exists():
        # Direct library callers have no vault configuration. Open an existing
        # ancestor so missing directories are still created by the pinned store.
        root = next(parent for parent in target.parents if parent.is_dir())
        rel = target.relative_to(root).as_posix()
    with Storage(root, expected) as store:
        if create:
            ensure_parents(store, rel)
        with store.parent(rel) as (dst, leaf):
            before = store.stat_at(dst, leaf)
            if create and before is not None:
                raise FileExistsError(full_path)
            if before is not None:
                if not stat.S_ISREG(before.st_mode):
                    raise ValueError("Only regular files can be edited.")
                if before.st_nlink != 1 and config is not None:
                    from ..shared_mutations import managed_link
                    if not managed_link(config, rel):
                        raise ValueError("Only verified files can be edited.")
                metadata = store.metadata_at(dst, leaf)
            else:
                if verify is not None:
                    raise FileNotFoundError(full_path)
                metadata = store.metadata_for_create(dst)

            stage = secrets.token_hex(16)
            staged_id = None
            staged_complete = False

            def remember(inode):
                nonlocal staged_id
                staged_id = inode

            def matches_prepared(parent, name):
                info, actual = store.read_at(parent, name, len(raw), allow_resize=True)
                return (identity(info) == staged_id and info.st_nlink == 1 and actual == raw
                        and store.metadata_at(parent, name) == metadata)

            with _stage_directory(store) as src:
                try:
                    store.create(f"{STAGES}/{stage}", raw, opened=remember, metadata=metadata)
                    staged_complete = True
                    if verify is not None:
                        verify()
                    if guard := write_guard.get():
                        guard(full_path, raw)

                    # Compare the name again while retaining the approved parent
                    # for the filesystem call, including when the name goes away.
                    with store.parent(rel) as (current, _):
                        if store.parent_identity(current) != store.parent_identity(dst):
                            raise EditError("STALE_REVISION", "The destination directory changed.")
                    if before is not None:
                        live = store.stat_at(dst, leaf)
                        if (live is None or not os.path.samestat(live, before)
                                or (live.st_ctime_ns, live.st_mtime_ns, live.st_size) !=
                                (before.st_ctime_ns, before.st_mtime_ns, before.st_size)
                                or store.metadata_at(dst, leaf) != metadata):
                            raise EditError("STALE_REVISION", "The destination changed.")
                    store.check_root()

                    try:
                        stage_info = store.stat_at(src, stage)
                        unchanged = matches_prepared(src, stage)
                    except (OSError, EditError):
                        unchanged = False
                    if not unchanged:
                        raise EditError("WRITE_STAGE_CHANGED", "Preserve the staged file and inspect the vault.")

                    def recheck():
                        try:
                            store.check_entry(src, stage, stage_info)
                        except (OSError, EditError):
                            raise EditError("WRITE_STAGE_CHANGED", "Preserve the staged file and inspect the vault.") from None
                        if before is not None:
                            store.check_entry(dst, leaf, before)

                    try:
                        store.move_at(src, stage, dst, leaf, replace=before is not None, verify=recheck)
                    except OSError:
                        remaining = store.stat_at(src, stage)
                        if remaining is not None and identity(remaining) == staged_id:
                            after_error = store.stat_at(dst, leaf)
                            if before is None or after_error is not None and os.path.samestat(after_error, before):
                                raise
                        raise EditError("WRITE_OUTCOME_UNCERTAIN", "Check the live file before retrying.") from None
                    mark_mutation(full_path)
                    try:
                        if not matches_prepared(dst, leaf):
                            raise EditError("WRITE_OUTCOME_UNCERTAIN", "Check the live file before retrying.")
                        store.sync(dst)
                        store.sync(src)
                        store.check_root()
                        with store.parent(rel) as (current, _):
                            if store.parent_identity(current) != store.parent_identity(dst):
                                raise EditError("WRITE_OUTCOME_UNCERTAIN", "Check the live file before retrying.")
                    except (OSError, EditError):
                        raise EditError("WRITE_OUTCOME_UNCERTAIN", "Check the live file before retrying.") from None
                finally:
                    # Keep complete but divergent stages for inspection.
                    with suppress(OSError, EditError):
                        remaining = store.stat_at(src, stage)
                        if (remaining is not None and remaining.st_nlink == 1 and identity(remaining) == staged_id
                                and (not staged_complete or matches_prepared(src, stage))):
                            if os.name == "nt" and remaining.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY:
                                os.chmod(os.path.join(src, stage), stat.S_IWRITE)
                            store.remove_at(src, stage, source_stat=remaining)
                            store.sync(src)


async def atomic_replace_bytes(full_path: str, content: bytes, verify: Callable[[], None]) -> None:
    """Publish a guarded edit under the caller's lock."""
    _publish(full_path, content, verify=verify)


async def atomic_write(full_path: str, content: str) -> None:
    """Atomically write a file under the caller's lock."""
    _publish(full_path, content.encode("utf-8"))


async def atomic_create(full_path: str, content: str) -> None:
    """Publish a new file exclusively under the caller's lock."""
    await atomic_create_bytes(full_path, content.encode("utf-8"))


async def atomic_create_bytes(full_path: str, content: bytes) -> None:
    """Publish a new binary file exclusively under the caller's lock."""
    _publish(full_path, content, create=True)


async def with_file_lock(full_path: str, fn) -> None:
    """Acquire the per-path lock and call fn() inside it."""
    async with file_locks(full_path):
        await fn()
