"""Atomic file write utilities with per-path locking.

Uses temp-file + rename (POSIX rename(2) is atomic on same filesystem) to
ensure readers see either old content or new content, never partial writes.
Per-path asyncio.Lock serialises concurrent MCP calls to the same file.
"""

import asyncio
import os
import secrets
import stat
import tempfile
import unicodedata
from collections.abc import Callable
from contextvars import ContextVar
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path
from weakref import WeakValueDictionary

# Shared vaults have separate worker loops and a per-vault mutation gate.
# Never make a task wait on another event loop's asyncio.Lock.
_locks: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, str], asyncio.Lock] = WeakValueDictionary()
_generations: dict[str, int] = {}


# Request-local validation at the last boundary before publication.
write_guard = ContextVar("write_guard", default=None)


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


def _target(full_path):
    guard = write_guard.get()
    return guard[1](full_path) if guard else Path(full_path)


async def atomic_replace_bytes(full_path: str, content: bytes, verify: Callable[[], None]) -> None:
    """Publish a guarded edit under the caller's lock. Replacement commits it."""
    target = _target(full_path)
    mode = stat.S_IMODE(os.stat(target).st_mode)
    fd, staged = tempfile.mkstemp(dir=target.parent, prefix=".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
        os.chmod(staged, mode)
        verify()
        if guard := write_guard.get():
            guard[0](full_path, content)
        os.replace(staged, str(target))
        mark_mutation(full_path)
    except BaseException:
        if os.name == "nt":
            with suppress(OSError):
                os.chmod(staged, stat.S_IWRITE)
        with suppress(OSError):
            os.unlink(staged)
        raise


async def atomic_write(full_path: str, content: str) -> None:
    """Write content to full_path atomically via a sibling temp file + rename.

    Caller must hold the per-path lock (use with_file_lock).
    """
    p = _target(full_path)
    tmp = p.parent / f".{p.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    try:
        tmp.write_text(content, encoding="utf-8")
        # Preserve the destination's permission bits (the temp file is created
        # with default umask, which would otherwise reset mode on every write).
        try:
            os.chmod(str(tmp), os.stat(p).st_mode)
        except FileNotFoundError:
            pass  # new file — keep default mode
        if guard := write_guard.get():
            guard[0](full_path, tmp.read_bytes())
        os.replace(str(tmp), str(p))
        mark_mutation(full_path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


async def atomic_create(full_path: str, content: str) -> None:
    """Create a NEW file atomically; raise FileExistsError if it already exists.

    Writes a sibling temp file then hard-links it into place. ``os.link`` fails
    with FileExistsError if the target exists, so the create is exclusive without
    a separate check-then-write window (closes the TOCTOU in create_note/create_canvas).
    Caller must hold the per-path lock (use with_file_lock).
    """
    p = _target(full_path)
    if guard := write_guard.get():
        from .exclusive_move import exclusive_move
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".create-")
        try:
            raw = content.encode()
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            guard[0](full_path, raw)
            exclusive_move(tmp, p, p.parent)
            mark_mutation(full_path)
        finally:
            Path(tmp).unlink(missing_ok=True)
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.parent / f".{p.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    try:
        tmp.write_text(content, encoding="utf-8")
        os.link(str(tmp), full_path)  # atomic; raises FileExistsError if target exists
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


async def with_file_lock(full_path: str, fn) -> None:
    """Acquire the per-path lock and call fn() inside it."""
    async with file_locks(full_path):
        await fn()
