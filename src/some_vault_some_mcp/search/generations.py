"""Crash-safe LanceDB indexing with generation-based publication.

Full rebuilds are constructed in a uniquely named table and become visible only
after validation and an atomic manifest update. The legacy ``vault_chunks``
table remains readable for installations that do not yet have a manifest.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import re
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TABLE_NAME = "vault_chunks"
GENERATION_PREFIX = "vault_chunks__gen_"
MANIFEST_NAME = "_index_manifest.json"
MANIFEST_FORMAT_VERSION = 1
SCHEMA_VERSION = 4  # v4 adds raw chunk anchors

_GENERATION_RE = re.compile(r"^vault_chunks__gen_[0-9a-f]{32}$")
_reindex_locks: dict[str, threading.RLock] = {}
_database_lock_state = threading.local()
_state_lock = threading.Lock()
_cutover_locks_guard = threading.Lock()
_cutover_locks: dict[str, "_ThreadReadWriteLock"] = {}


class _ThreadReadWriteLock:
    """Process-local half of the generation cutover lock."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    def acquire(self, *, exclusive: bool) -> None:
        with self._condition:
            if exclusive:
                self._waiting_writers += 1
                try:
                    while self._writer or self._readers:
                        self._condition.wait()
                    self._writer = True
                finally:
                    self._waiting_writers -= 1
            else:
                while self._writer or self._waiting_writers:
                    self._condition.wait()
                self._readers += 1

    def release(self, *, exclusive: bool) -> None:
        with self._condition:
            if exclusive:
                self._writer = False
            else:
                self._readers -= 1
            self._condition.notify_all()


def _thread_cutover_lock(key: str) -> _ThreadReadWriteLock:
    with _cutover_locks_guard:
        return _cutover_locks.setdefault(key, _ThreadReadWriteLock())


@contextmanager
def _generation_cutover_lock(db_path: str, *, exclusive: bool):
    """Protect table readers from publication-time generation reclamation."""
    key = str(Path(db_path).expanduser().resolve())
    local_lock = _thread_cutover_lock(key)
    local_lock.acquire(exclusive=exclusive)
    try:
        lock_path = Path(key) / ".index-cutover.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "a+b")
        try:
            if sys.platform == "win32":
                import msvcrt

                if lock_path.stat().st_size == 0:
                    handle.write(b"\0")
                    handle.flush()
                mode = msvcrt.LK_NBLCK if exclusive else msvcrt.LK_NBRLCK
                while True:
                    try:
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), mode, 1)
                        break
                    except OSError as exc:
                        if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                            raise
                        time.sleep(0.05)
            else:
                import fcntl

                mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
                fcntl.flock(handle.fileno(), mode)
            try:
                yield
            finally:
                if sys.platform == "win32":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()
    finally:
        local_lock.release(exclusive=exclusive)


@contextmanager
def _database_lock(db_path: str):
    """Hold a reentrant, database-scoped inter-process publication lock."""
    key = str(Path(db_path).expanduser().resolve())
    held = getattr(_database_lock_state, "held", None)
    if held is None:
        held = _database_lock_state.held = set()
    if key in held:
        yield
        return

    lock_path = Path(key) / ".index-publication.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+b")
    try:
        if sys.platform == "win32":
            import msvcrt

            if lock_path.stat().st_size == 0:
                handle.write(b"\0")
                handle.flush()
            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                        raise
                    time.sleep(0.05)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        held.add(key)
        try:
            yield
        finally:
            held.remove(key)
            if sys.platform == "win32":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


@dataclass
class _IndexRuntimeState:
    rebuild_in_progress: bool = False
    last_rebuild_error: str | None = None
    serving_degraded: bool = False


_runtime_states: dict[str, _IndexRuntimeState] = {}


def _state_key(db_path: str) -> str:
    return str(Path(db_path).expanduser().resolve())


def _reindex_lock(db_path: str):
    with _state_lock:
        return _reindex_locks.setdefault(_state_key(db_path), threading.RLock())


def _get_runtime_state(db_path: str) -> _IndexRuntimeState:
    key = _state_key(db_path)
    with _state_lock:
        state = _runtime_states.setdefault(key, _IndexRuntimeState())
        return _IndexRuntimeState(**state.__dict__)


def _update_runtime_state(db_path: str, **updates: Any) -> None:
    key = _state_key(db_path)
    with _state_lock:
        state = _runtime_states.setdefault(key, _IndexRuntimeState())
        for name, value in updates.items():
            setattr(state, name, value)


def _schema_version_file(db_path: str) -> str:
    return os.path.join(db_path, "_schema_version.json")


def _write_schema_version(db_path: str) -> None:
    try:
        path = Path(_schema_version_file(db_path))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"version": SCHEMA_VERSION}), encoding="utf-8")
    except OSError as exc:
        logger.warning("Could not write schema version marker: %s", exc)


def _read_schema_version(db_path: str) -> int | None:
    try:
        with open(_schema_version_file(db_path), encoding="utf-8") as handle:
            return int(json.load(handle).get("version"))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


def _manifest_path(db_path: str) -> Path:
    return Path(db_path) / MANIFEST_NAME


def _valid_owned_table_name(name: object, *, allow_legacy: bool = True) -> bool:
    if not isinstance(name, str):
        return False
    return (allow_legacy and name == TABLE_NAME) or bool(_GENERATION_RE.fullmatch(name))


def _read_manifest(db_path: str) -> dict[str, Any] | None:
    try:
        raw = json.loads(_manifest_path(db_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return None
    if not isinstance(raw, dict):
        return None
    if raw.get("format_version") != MANIFEST_FORMAT_VERSION or raw.get("completion") != "complete":
        return None
    if not _valid_owned_table_name(raw.get("active")):
        return None
    previous = raw.get("previous")
    if previous is not None and not _valid_owned_table_name(previous):
        return None
    try:
        int(raw["schema_version"])
        int(raw["vector_dimensions"])
    except (KeyError, TypeError, ValueError):
        return None
    return raw


def _durable_replace(temp_path: Path, target_path: Path) -> None:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
        move.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
        move.restype = wintypes.BOOL
        if not move(str(temp_path), str(target_path), 0x1 | 0x8):
            raise OSError(ctypes.get_last_error(), "durable manifest replacement failed")
        return
    os.replace(temp_path, target_path)
    directory_fd = os.open(str(target_path.parent), os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _publish_manifest(db_path: str, manifest: dict[str, Any]) -> None:
    target = _manifest_path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, sort_keys=True, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        _durable_replace(temp, target)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def _get_db(db_path: str):
    import lancedb

    os.makedirs(os.path.dirname(db_path) if os.path.dirname(db_path) else ".", exist_ok=True)
    return lancedb.connect(db_path)


def _db_path_from_connection(db) -> str:
    return str(getattr(db, "uri", getattr(db, "_uri", "")))


def _schema_dimensions(table) -> int | None:
    try:
        vector_field = next(field for field in table.schema if field.name == "vector")
    except (StopIteration, AttributeError):
        return None
    return getattr(vector_field.type, "list_size", None)


def _table_is_readable(table, provider_dims: int | None = None) -> bool:
    try:
        fields = {field.name for field in table.schema}
    except Exception:
        return False
    required = {
        "file_path", "chunk_index", "heading", "content", "title", "tags", "projects",
        "area", "status", "source", "file_mtime", "content_hash", "vector",
    }
    if not required.issubset(fields):
        return False
    dims = _schema_dimensions(table)
    return provider_dims is None or dims == provider_dims


def _table_has_current_schema(table, provider_dims: int | None = None) -> bool:
    return _table_is_readable(table, provider_dims) and {
        "source_start_byte", "source_end_byte", "section_id",
    }.issubset(table.schema.names)


def _generation_identity(db_path, name):
    identities = (_read_manifest(db_path) or {}).get("embeddings")
    return identities.get(name) if isinstance(identities, dict) else None


def _generation_coverage(db_path, name):
    coverage = (_read_manifest(db_path) or {}).get("coverage", {})
    return coverage.get(name) if isinstance(coverage, dict) else None


def _compatible(db_path, name, table, provider) -> bool:
    from ..core.embeddings import embedding_identity

    return (table is not None and _table_is_readable(table, provider.dimensions)
            and _generation_identity(db_path, name) == embedding_identity(provider))


@contextmanager
def ranked_table_reader(db_path, provider):
    with active_table_reader(db_path, provider.dimensions) as (_, table, name, _):
        yield table if _compatible(db_path, name, table, provider) else None


@contextmanager
def shared_generation_reader(db_path, provider):
    with active_table_reader(db_path, provider.dimensions) as (_, table, name, _):
        coverage = _generation_coverage(db_path, name)
        if coverage is None or not _compatible(db_path, name, table, provider):
            yield None, None, None
        else:
            yield table, name, coverage


def has_compatible_index(db_path, provider, *, shared=False) -> bool:
    if shared:
        with shared_generation_reader(db_path, provider) as (table, _, _):
            return table is not None
    with ranked_table_reader(db_path, provider) as table:
        return table is not None


def _resolve_table_name(db, db_path: str, provider_dims: int | None = None) -> tuple[str | None, bool]:
    names = set(db.list_tables().tables)
    manifest = _read_manifest(db_path)
    if manifest is not None:
        active = manifest["active"]
        if active in names:
            try:
                if _table_is_readable(db.open_table(active), provider_dims):
                    return active, False
            except Exception:
                pass
        previous = manifest.get("previous")
        if previous in names:
            try:
                table = db.open_table(previous)
                if _table_is_readable(table, provider_dims):
                    _update_runtime_state(db_path, serving_degraded=True)
                    return previous, True
            except Exception:
                pass
    if TABLE_NAME in names:
        try:
            table = db.open_table(TABLE_NAME)
            if provider_dims is None or _schema_dimensions(table) in (None, provider_dims):
                return TABLE_NAME, False
        except Exception:
            return None, False
    return None, False


def _get_table(db, table_name: str = TABLE_NAME, provider_dims: int | None = None):
    if table_name != TABLE_NAME:
        return db.open_table(table_name) if table_name in db.list_tables().tables else None
    name, _ = _resolve_table_name(db, _db_path_from_connection(db), provider_dims)
    return db.open_table(name) if name is not None else None


def resolve_active_table(db_path: str, provider_dims: int | None = None):
    db = _get_db(db_path)
    name, degraded = _resolve_table_name(db, db_path, provider_dims)
    return db, (db.open_table(name) if name else None), name, degraded


@contextmanager
def active_table_reader(db_path: str, provider_dims: int | None = None):
    """Yield the published table while preventing live generation cleanup."""
    with _generation_cutover_lock(db_path, exclusive=False):
        yield resolve_active_table(db_path, provider_dims)


def _data_matches_current_format(table) -> bool:
    if not _table_has_current_schema(table):
        return False
    try:
        frame = table.search().select(["tags", "projects"]).to_pandas()
    except Exception:
        return False
    return all(
        not (isinstance(value, str) and value and not value.startswith(","))
        for column in ("tags", "projects") for value in frame[column]
    )


def check_and_maybe_migrate(db, db_path: str) -> bool:
    table = _get_table(db)
    if table is None:
        return False
    if _read_schema_version(db_path) == SCHEMA_VERSION and _data_matches_current_format(table):
        return False
    if _data_matches_current_format(table):
        _write_schema_version(db_path)
        return False
    return True


def _check_dimension_mismatch(db, provider_dims: int) -> None:
    table = _get_table(db)
    if table is None:
        return
    existing_dims = _schema_dimensions(table)
    if existing_dims is not None and existing_dims != provider_dims:
        raise RuntimeError(
            f"Dimension mismatch: provider produces {provider_dims}-dim vectors "
            f"but existing index has {existing_dims}-dim vectors. "
            "Full reindex required — run with --reindex-force."
        )


def _arrow_schema(dimensions: int):
    import pyarrow as pa

    return pa.schema([
        pa.field("file_path", pa.string()), pa.field("chunk_index", pa.int64()),
        pa.field("heading", pa.string()), pa.field("content", pa.string()),
        pa.field("title", pa.string()), pa.field("tags", pa.string()),
        pa.field("projects", pa.string()), pa.field("area", pa.string()),
        pa.field("status", pa.string()), pa.field("source", pa.string()),
        pa.field("file_mtime", pa.float64()), pa.field("content_hash", pa.string()),
        pa.field("vector", pa.list_(pa.float32(), dimensions)),
        pa.field("source_start_byte", pa.int64()), pa.field("source_end_byte", pa.int64()),
        pa.field("section_id", pa.string()),
    ])


def _drop_unpublished(db, table_name: str) -> None:
    try:
        if _GENERATION_RE.fullmatch(table_name) and table_name in db.list_tables().tables:
            db.drop_table(table_name)
    except Exception as exc:
        logger.warning("Could not remove unpublished generation %s: %s", table_name, exc)


def _manifest_for(db_path, active, previous, provider, coverage=None) -> dict[str, Any]:
    from ..core.embeddings import embedding_identity

    identities = {active: embedding_identity(provider)}
    if previous and (identity := _generation_identity(db_path, previous)):
        identities[previous] = identity
    manifest = {"format_version": MANIFEST_FORMAT_VERSION, "active": active, "previous": previous,
                "schema_version": SCHEMA_VERSION, "vector_dimensions": int(provider.dimensions),
                "embeddings": identities, "completion": "complete"}
    if coverage is not None:
        manifest["coverage"] = {active: coverage}
        if previous and (old_coverage := _generation_coverage(db_path, previous)) is not None:
            manifest["coverage"][previous] = old_coverage
    return manifest


def _verify_index_root(verify_root):
    if verify_root is not None and not verify_root():
        raise RuntimeError("Vault storage could not be verified")


def _cleanup_inactive_generations_unlocked(db_path: str, db) -> None:
    """Drop old owned generations while the exclusive cutover lock is held."""
    manifest = _read_manifest(db_path)
    if manifest is None:
        return
    keep = {manifest["active"], manifest.get("previous")}
    names = set(db.list_tables().tables)
    if manifest["active"] not in names:
        return
    if not _table_has_current_schema(
        db.open_table(manifest["active"]), int(manifest["vector_dimensions"])
    ):
        return
    for name in names:
        if _GENERATION_RE.fullmatch(name) and name not in keep:
            try:
                db.drop_table(name)
            except Exception as exc:
                # Publication is already durable. Reclamation is best effort
                # and will be retried after the next publication or startup.
                logger.warning("Could not remove inactive index generation %s: %s", name, exc)


def _cleanup_inactive_generations_best_effort(db_path: str, db) -> None:
    try:
        _cleanup_inactive_generations_unlocked(db_path, db)
    except Exception as exc:
        # The new manifest may already be visible. Cleanup must never turn a
        # successful publication into an ambiguous failure response.
        logger.warning("Could not inspect inactive index generations: %s", exc)


def cleanup_inactive_generations(db_path: str) -> None:
    with _reindex_lock(db_path), _database_lock(db_path):
        db = _get_db(db_path)
        with _generation_cutover_lock(db_path, exclusive=True):
            _cleanup_inactive_generations_unlocked(db_path, db)


class CandidateGeneration:
    """Track whether a failed build can still be discarded safely."""

    def __init__(self):
        self.name = f"{GENERATION_PREFIX}{uuid.uuid4().hex}"
        self.publication_attempted = False

    def publish(self, db_path, db, previous, provider, coverage, verify_root):
        with _generation_cutover_lock(db_path, exclusive=True):
            _verify_index_root(verify_root)
            # Replacement can succeed even when the subsequent directory sync fails.
            self.publication_attempted = True
            _publish_manifest(db_path, _manifest_for(db_path, self.name, previous, provider, coverage))
            _cleanup_inactive_generations_best_effort(db_path, db)
        _write_schema_version(db_path)

    def discard_if_unpublished(self, db):
        if not self.publication_attempted:
            _drop_unpublished(db, self.name)
