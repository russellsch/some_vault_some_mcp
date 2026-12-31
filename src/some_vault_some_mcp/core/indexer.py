"""Scan vaults and build validated LanceDB index candidates."""

from __future__ import annotations

import hashlib
import logging
import math
import os
import stat
import time
from array import array
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

from ..search import generations

logger = logging.getLogger(__name__)

BATCH_SIZE = 50


@dataclass(frozen=True)
class ScannedFile:
    relative_path: str
    mtime: float


@dataclass
class VaultScan:
    files: dict[str, ScannedFile] = field(default_factory=dict)
    skipped: set[str] = field(default_factory=set)
    errors: list[str] = field(default_factory=list)
    complete: bool = True
    uncertain_prefixes: set[str] = field(default_factory=set)


def _scan_vault_complete(vault_path: str, *, discoverable_only: bool = False,
                         excluded_dirs=None, may_visit=None, may_read=None,
                         check_cancelled=None) -> VaultScan:
    from some_vault_some_mcp.vault.paths import discoverable_note_path, is_index_excluded, _single_vault_link, redirected
    from ..vault.storage import canonical_relative

    vault = Path(vault_path)
    vault_root = vault.resolve()
    result = VaultScan()
    shared = excluded_dirs is not None

    def excluded(rel):
        return is_index_excluded(rel, excluded_dirs)

    def visit(directory: Path, rel_dir: str = "") -> None:
        if check_cancelled:
            check_cancelled()
        try:
            with os.scandir(directory) as iterator:
                entries = list(iterator)
        except OSError as exc:
            result.complete = False
            result.errors.append(f"{rel_dir or '.'}: {exc}")
            result.uncertain_prefixes.add(rel_dir)
            return
        for entry in entries:
            if check_cancelled:
                check_cancelled()
            if shared and "\\" in entry.name:
                continue
            rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
            rel = rel if shared else rel.replace("\\", "/")
            path = Path(entry.path)
            directory_probe = True
            try:
                if shared and (entry.is_symlink() or os.name == "nt" and redirected(
                        entry.stat(follow_symlinks=False))):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if (not excluded(f"{rel}/_") and (may_visit is None or may_visit(rel))
                            and (not shared or not os.path.ismount(path))):
                        visit(path, rel)
                    continue
                directory_probe = False
                if not entry.name.lower().endswith(".md"):
                    continue
                if discoverable_only and not discoverable_note_path(rel):
                    continue
                if excluded(rel) or (may_read is not None and not may_read(rel)):
                    continue
                if not path.resolve().is_relative_to(vault_root):
                    continue
                info = entry.stat(follow_symlinks=True)
                # Windows DirEntry caches a zero link count. Check the file
                # itself before deciding whether a single-vault link is managed.
                if not shared and not info.st_nlink:
                    info = path.stat()
                if not shared and (info.st_nlink != 1 or entry.is_symlink()):
                    try:
                        actual = canonical_relative(vault_root, rel, allow_hardlinks=True, allow_file_symlink=True,
                                                    literal_backslash=True)
                    except ValueError:
                        continue
                    if not _single_vault_link(vault_root, actual, info):
                        continue
                if stat.S_ISREG(info.st_mode):
                    result.files[rel] = ScannedFile(rel, info.st_mtime)
            except (OSError, RuntimeError) as exc:
                result.skipped.add(rel)
                result.errors.append(f"{rel}: {exc}")
                if shared and directory_probe and not excluded(f"{rel}/_"):
                    result.complete = False
                    result.uncertain_prefixes.add(rel)

    visit(vault)
    return result


def scan_vault(vault_path: str) -> list[tuple[str, float]]:
    result = _scan_vault_complete(vault_path)
    if not result.complete:
        raise RuntimeError("Vault scan incomplete: " + "; ".join(result.errors))
    return [(rel, item.mtime) for rel, item in sorted(result.files.items())]


def _read_note_bytes(vault_path: str, rel_path: str) -> tuple[bytes, float]:
    from some_vault_some_mcp.vault.paths import resolve_vault_path

    full_path = Path(resolve_vault_path(vault_path, rel_path))
    raw = full_path.read_bytes()
    return raw, full_path.stat().st_mtime


def _make_record(chunk: dict, vector: list[float]) -> dict:
    from some_vault_some_mcp.core.filters import store_tokens

    return {
        "file_path": chunk["file_path"], "chunk_index": chunk["chunk_index"],
        "heading": chunk["heading"], "content": chunk["content"],
        "title": chunk.get("title", ""), "tags": store_tokens(chunk.get("tags", [])),
        "projects": store_tokens(chunk.get("projects", [])),
        "area": str(chunk.get("area") or ""), "status": str(chunk.get("status") or ""),
        "source": str(chunk.get("source") or ""), "file_mtime": float(chunk["file_mtime"]),
        "content_hash": str(chunk.get("content_hash", "")), "vector": vector,
        "source_start_byte": chunk["source_start_byte"], "source_end_byte": chunk["source_end_byte"],
        "section_id": chunk.get("section_id"),
    }


def scoring_vector(vector, dimensions: int) -> array:
    """Check the values actually representable by the stored float32 vectors."""
    try:
        values = array("f", vector)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Invalid embedding vector") from exc
    if len(values) != dimensions or not any(values) or not all(map(math.isfinite, values)):
        raise ValueError("Invalid embedding vector")
    return values


def _embed_chunks(chunks: list[dict], provider, batch_size: int, *, invalid_files=None) -> list[dict]:
    if not chunks:
        return []
    vectors: list[list[float] | None] = []
    texts = [chunk["text_to_embed"] for chunk in chunks]
    for start in range(0, len(texts), batch_size):
        batch = texts[start:start + batch_size]
        returned = provider.embed_texts(batch)
        if len(returned) != len(batch):
            raise RuntimeError("vector/chunk count mismatch — embedding misalignment")
        vectors.extend(returned)
    if len(vectors) != len(chunks):
        raise RuntimeError("vector/chunk count mismatch — embedding misalignment")
    records: list[dict] = []
    expected = int(provider.dimensions)
    for chunk, vector in zip(chunks, vectors):
        if invalid_files is not None:
            try:
                records.append(_make_record(chunk, list(scoring_vector(vector, expected))))
            except ValueError:
                invalid_files.add(chunk["file_path"])
            continue
        if vector is None or len(vector) != expected:
            raise RuntimeError("embedding provider returned a missing or wrong-dimension vector")
        if any(not math.isfinite(float(value)) for value in vector):
            raise RuntimeError("embedding provider returned a non-finite vector")
        records.append(_make_record(chunk, [float(value) for value in vector]))
    return (records if invalid_files is None else
            [record for record in records if record["file_path"] not in invalid_files])


def _records_from_table(table, paths: set[str] | None = None) -> list[dict]:
    if table is None or table.count_rows() == 0:
        return []
    # Arrow preserves nullable section IDs across generation copies.
    rows = table.to_arrow().to_pylist()
    return rows if paths is None else [row for row in rows if row["file_path"] in paths]


def _indexed_hashes(table) -> dict[str, str]:
    if table is None or table.count_rows() == 0 or not generations._table_is_readable(table):
        return {}
    frame = table.search().select(["file_path", "content_hash"]).to_pandas()
    return {str(row["file_path"]): str(row["content_hash"])
            for _, row in frame.drop_duplicates("file_path").iterrows()}


def _validate_candidate(table, provider_dims: int, *, shared=False) -> None:
    if not generations._table_has_current_schema(table, provider_dims):
        raise RuntimeError("candidate index schema or vector dimensions are invalid")
    if table.count_rows() > 0:
        frame = table.search().select(["file_path", "content_hash", "vector"]).to_pandas()
        for _, row in frame.iterrows():
            vector = row["vector"]
            if not isinstance(row["file_path"], str) or not isinstance(row["content_hash"], str):
                raise RuntimeError("candidate contains an invalid path or content hash")
            if len(vector) != provider_dims or any(not math.isfinite(float(v)) for v in vector):
                raise RuntimeError("candidate contains an invalid vector")
            if shared and not any(vector):
                raise RuntimeError("candidate contains a zero vector")
        if shared:
            return
        try:
            table.create_fts_index("content", replace=True)
            table.search("index-validation", query_type="fts").limit(1).to_pandas()
        except Exception as exc:
            raise RuntimeError(f"FTS index validation failed: {exc}") from exc


def _process_files(vault_path: str, scan: VaultScan, provider, batch_size: int, *,
                   old_table=None, allow_carry_forward: bool = False):
    from some_vault_some_mcp.core.chunker import chunk_markdown

    chunks: list[dict] = []
    processed: set[str] = set()
    skipped: set[str] = set(scan.skipped)
    for rel_path in sorted(scan.files):
        try:
            raw, mtime = _read_note_bytes(vault_path, rel_path)
            content_hash = hashlib.sha256(raw).hexdigest()
            file_chunks = chunk_markdown(rel_path, raw.decode("utf-8", errors="replace"), file_mtime=mtime)
            for chunk in file_chunks:
                chunk["file_mtime"] = mtime
                chunk["content_hash"] = content_hash
            chunks.extend(file_chunks)
            processed.add(rel_path)
        except Exception as exc:
            logger.warning("Skipping %s during rebuild: %s", rel_path, exc)
            skipped.add(rel_path)
    records = _embed_chunks(chunks, provider, batch_size)
    if allow_carry_forward and old_table is not None and skipped:
        # A yielded entry whose stat/read failed is uncertain, not deleted.
        # It already passed the traversal's boundary/exclusion checks; retain
        # its last-known-good rows until a complete later scan can decide.
        records.extend(_records_from_table(old_table, skipped))
    return records, processed, skipped


def _scan_for_index(vault_path, shared_config, verify_root):
    generations._verify_index_root(verify_root)
    scan = (_scan_vault_complete(vault_path, excluded_dirs=shared_config.excluded_dirs)
            if shared_config is not None else _scan_vault_complete(vault_path))
    # Filtered single-vault indexes track coverage but still require complete enumeration.
    if not scan.complete and (shared_config is None or shared_config.excluded_tags or "" in scan.uncertain_prefixes):
        raise RuntimeError("Vault scan incomplete: " + "; ".join(scan.errors))
    return scan


def under_uncertain(path: str, prefixes: set[str]) -> bool:
    return any(not prefix or path == prefix or path.startswith(prefix + "/") for prefix in prefixes)


def full_index(vault_path: str, db_path: str, provider=None, batch_size: int = BATCH_SIZE, *,
               watcher=None, shared_config=None, verify_root=None) -> dict:
    if provider is None:
        from some_vault_some_mcp.core.embeddings import get_provider
        provider = get_provider()
    if watcher is None:
        try:
            from some_vault_some_mcp.core.watcher import get_watcher
            watcher = get_watcher(db_path)
        except Exception:
            watcher = None
    start = time.time()
    generations._update_runtime_state(db_path, rebuild_in_progress=True, last_rebuild_error=None)
    if watcher is not None:
        watcher.begin_buffering()
    with generations._reindex_lock(db_path), generations._database_lock(db_path):
        db = generations._get_db(db_path)
        old_name, _ = generations._resolve_table_name(db, db_path, provider.dimensions)
        old_table = db.open_table(old_name) if old_name is not None else None
        compatible_old = generations._compatible(db_path, old_name, old_table, provider)
        candidate = generations.CandidateGeneration()
        try:
            scan = _scan_for_index(vault_path, shared_config, verify_root)
            coverage = None
            if shared_config is None:
                records, processed, skipped = _process_files(
                    vault_path, scan, provider, batch_size, old_table=old_table,
                    allow_carry_forward=compatible_old and generations._table_has_current_schema(old_table),
                )
                if scan.files and not processed:
                    raise RuntimeError("Every scanned note failed during full indexing")
            else:
                coverage = (generations._generation_coverage(db_path, old_name) if compatible_old else None)
                records = _records_from_table(old_table) if coverage else []
            table = db.create_table(candidate.name, data=records if records else None,
                                    schema=generations._arrow_schema(provider.dimensions))
            if shared_config is not None:
                coverage, _ = _sync_shared_table_to_scan(
                    table, shared_config, scan, provider, batch_size, coverage or {}, force=True,
                )
            if watcher is not None:
                watcher.acquire_cutover()
            try:
                final_scan = _scan_for_index(vault_path, shared_config, verify_root)
                if shared_config is None:
                    _sync_table_to_scan(table, vault_path, final_scan, provider, batch_size)
                    _validate_candidate(table, provider.dimensions)
                    indexed_count, skipped_count = len(processed), len(skipped | final_scan.skipped)
                else:
                    coverage, _ = _sync_shared_table_to_scan(
                        table, shared_config, final_scan, provider, batch_size, coverage,
                    )
                    _validate_candidate(table, provider.dimensions, shared=True)
                    indexed_count, skipped_count = len(coverage["files"]), len(coverage["pending"])
                old_paths = set(_indexed_hashes(old_table)) if old_table is not None else set()
                chunk_count = table.count_rows()
                candidate.publish(db_path, db, old_name, provider, coverage, verify_root)
                if watcher is not None:
                    watcher.commit_cutover()
            finally:
                if watcher is not None:
                    watcher.release_cutover()
            generations._update_runtime_state(
                db_path, rebuild_in_progress=False, last_rebuild_error=None, serving_degraded=False,
            )
            removed = old_paths - set(final_scan.files)
            if coverage is not None:
                removed = {path for path in removed - set(coverage["pending"])
                           if not under_uncertain(path, final_scan.uncertain_prefixes)}
            return {"files_indexed": indexed_count, "chunks_created": chunk_count,
                    "files_removed": len(removed), "files_skipped": skipped_count,
                    "duration_seconds": round(time.time() - start, 2)}
        except Exception as exc:
            candidate.discard_if_unpublished(db)
            generations._update_runtime_state(
                db_path, rebuild_in_progress=False, last_rebuild_error=str(exc),
                serving_degraded=compatible_old or candidate.publication_attempted,
            )
            if watcher is not None:
                watcher.abort_cutover()
            raise


def _delete_paths(table, paths: set[str]) -> set[str]:
    from some_vault_some_mcp.core.filters import escape_string

    if not paths:
        return set()
    expression = " OR ".join(f"file_path = '{escape_string(path)}'" for path in paths)
    try:
        table.delete(expression)
        return set()
    except Exception as exc:
        logger.warning("Batched delete of %d paths failed (%s); retrying per path", len(paths), exc)
    failed: set[str] = set()
    for path in paths:
        try:
            table.delete(f"file_path = '{escape_string(path)}'")
        except Exception as exc:
            logger.warning("Delete failed for %s: %s", path, exc)
            failed.add(path)
    return failed


def _sync_table_to_scan(table, vault_path: str, scan: VaultScan, provider, batch_size: int,
                        *, only_files: set[str] | None = None) -> dict:
    from some_vault_some_mcp.core.chunker import chunk_markdown

    if not scan.complete:
        raise RuntimeError("Cannot infer deletions from an incomplete vault scan")
    indexed = _indexed_hashes(table)
    current_paths = set(scan.files)
    if only_files is not None:
        current_paths &= only_files
        indexed = {path: value for path, value in indexed.items() if path in only_files}
    chunks: list[dict] = []
    processed: set[str] = set()
    skipped: set[str] = set()
    for rel_path in sorted(current_paths):
        try:
            raw, mtime = _read_note_bytes(vault_path, rel_path)
            content_hash = hashlib.sha256(raw).hexdigest()
            if indexed.get(rel_path) == content_hash:
                continue
            file_chunks = chunk_markdown(rel_path, raw.decode("utf-8", errors="replace"), file_mtime=mtime)
            for chunk in file_chunks:
                chunk["file_mtime"] = mtime
                chunk["content_hash"] = content_hash
            chunks.extend(file_chunks)
            processed.add(rel_path)
        except Exception as exc:
            logger.warning("Skipping %s during incremental indexing: %s", rel_path, exc)
            skipped.add(rel_path)
    records = _embed_chunks(chunks, provider, batch_size)
    # Paths whose individual metadata probe failed are uncertain. They must
    # not be inferred deleted from an otherwise complete directory traversal.
    deleted = set(indexed) - current_paths - scan.skipped
    failed_delete = _delete_paths(table, processed | deleted)
    if failed_delete:
        records = [record for record in records if record["file_path"] not in failed_delete]
    if records:
        table.add(records)
    return {"files_indexed": len(processed - failed_delete), "chunks_created": len(records),
            "files_removed": len(deleted - failed_delete),
            "files_skipped": len(skipped) + len(failed_delete)}


def _sync_shared_table_to_scan(table, config, scan, provider, batch_size, previous, *,
                               only_files=None, force=False):
    from ..vault.storage import read_bytes
    from .chunker import chunk_markdown

    files = dict(previous.get("files", {}))
    pending = set(previous.get("pending", ()))
    current = set(scan.files)
    known = set(files) | pending
    if only_files is not None:
        current &= only_files
        known &= only_files
    deleted = {path for path in known - current - scan.skipped
               if not under_uncertain(path, scan.uncertain_prefixes)}
    failed = {path for path in scan.skipped if path.lower().endswith(".md")}
    updated = {}
    chunks = []
    for path in sorted(current):
        try:
            raw = read_bytes(config, path)
            digest = hashlib.sha256(raw).hexdigest()
            if not force and path in files and files[path][0] == digest:
                continue
            file_chunks = chunk_markdown(path, raw.decode(), file_mtime=scan.files[path].mtime)
        except (OSError, ValueError):
            failed.add(path)
            continue
        for chunk in file_chunks:
            chunk["content_hash"] = digest
            chunk["file_mtime"] = scan.files[path].mtime
        chunks.extend(file_chunks)
        updated[path] = (digest, len(file_chunks))
    invalid = set()
    records = _embed_chunks(chunks, provider, batch_size, invalid_files=invalid)
    if _delete_paths(table, set(updated) | deleted):
        raise RuntimeError("Could not remove superseded shared index rows")
    if records:
        table.add(records)
    failed |= invalid
    for path in deleted | failed:
        files.pop(path, None)
    verified = {path: entry for path, entry in updated.items() if path not in failed}
    files.update(verified)
    pending = (pending - deleted - set(verified)) | failed
    coverage = {"files": files, "pending": sorted(pending),
                "uncertain_prefixes": sorted(scan.uncertain_prefixes)}
    return coverage, {"files_indexed": len(verified), "chunks_created": len(records),
                      "files_removed": len(deleted), "files_skipped": len(failed)}


def incremental_index(vault_path: str, db_path: str, provider=None, batch_size: int = BATCH_SIZE,
                      single_file: str | None = None, only_files: set[str] | None = None, *,
                      startup: bool = False, shared_config=None, verify_root=None) -> dict:
    if provider is None:
        from some_vault_some_mcp.core.embeddings import get_provider
        provider = get_provider()
    if single_file is not None and only_files is None:
        only_files = {single_file}
    elif only_files is not None:
        only_files = set(only_files)
    watcher = None
    if startup or only_files is not None:
        try:
            from some_vault_some_mcp.core.watcher import get_watcher

            watcher = get_watcher(db_path)
        except Exception:
            watcher = None
        if not startup and watcher is not None and watcher.is_buffering:
            options = {} if shared_config is None and verify_root is None else dict(shared_config=shared_config, verify_root=verify_root)
            return full_index(vault_path, db_path, provider, batch_size, watcher=watcher, **options)
    start = time.time()
    with generations._reindex_lock(db_path), generations._database_lock(db_path), ExitStack() as cutover:
        db, old_table, old_name, _ = generations.resolve_active_table(db_path, provider.dimensions)
        coverage = None if shared_config is None else generations._generation_coverage(db_path, old_name)
        if (not generations._compatible(db_path, old_name, old_table, provider)
                or not generations._table_has_current_schema(old_table)
                or (shared_config is not None and coverage is None)):
            generations._check_dimension_mismatch(db, provider.dimensions)
            if startup and watcher is None:
                raise RuntimeError("filesystem watcher capture is unavailable; refusing full index publication")
            return full_index(vault_path, db_path, provider, batch_size, watcher=watcher,
                              shared_config=shared_config, verify_root=verify_root)
        # A generation may have changed since startup. Full rebuilds take their own watcher lock.
        if startup and watcher is not None:
            watcher.acquire_cutover()
            cutover.callback(watcher.release_cutover)
        scan = _scan_for_index(vault_path, shared_config, verify_root)
        candidate = generations.CandidateGeneration()
        try:
            old_records = _records_from_table(old_table)
            table = db.create_table(
                candidate.name,
                data=old_records if old_records else None,
                schema=generations._arrow_schema(provider.dimensions),
            )
            if shared_config is None:
                result = _sync_table_to_scan(table, vault_path, scan, provider, batch_size, only_files=only_files)
                _validate_candidate(table, provider.dimensions)
            else:
                coverage, result = _sync_shared_table_to_scan(
                    table, shared_config, scan, provider, batch_size, coverage, only_files=only_files,
                )
                _validate_candidate(table, provider.dimensions, shared=True)
            candidate.publish(db_path, db, old_name, provider, coverage, verify_root)
            # A watcher failure can race this targeted candidate after the
            # initial mode check. Never report healthy while its journal is
            # still buffering; the next targeted request will promote to a
            # full reconciliation.
            if startup and watcher is not None:
                watcher.commit_cutover()
            if startup or watcher is None or not watcher.is_buffering:
                generations._update_runtime_state(
                    db_path,
                    last_rebuild_error=None,
                    serving_degraded=False,
                )
            result["duration_seconds"] = round(time.time() - start, 2)
            return result
        except Exception as exc:
            candidate.discard_if_unpublished(db)
            generations._update_runtime_state(
                db_path,
                last_rebuild_error=str(exc),
                serving_degraded=True,
            )
            raise


def get_shared_index_status(config, provider) -> dict:
    from ..vault.storage import read_bytes

    with generations.shared_generation_reader(config.db_path, provider) as (table, _, coverage):
        if table is None:
            return {"search": "unavailable"}
        chunks = table.count_rows()

    files = coverage["files"]
    scan = _scan_vault_complete(config.vault_path, excluded_dirs=config.excluded_dirs)
    uncertain = set(coverage["uncertain_prefixes"]) | scan.uncertain_prefixes
    missing = (set(files) | set(coverage["pending"])) - scan.files.keys()
    pending = missing | {path for path in scan.skipped if path.lower().endswith(".md")}
    for path in scan.files:
        if under_uncertain(path, uncertain):
            continue
        previous = files.get(path)
        if previous is not None:
            try:
                if hashlib.sha256(read_bytes(config, path)).hexdigest() == previous[0]:
                    continue
            except (OSError, ValueError):
                pass
        pending.add(path)

    # A failed enumeration represents an unknown number of files in that region.
    uncertain_roots = {prefix for prefix in uncertain if not under_uncertain(prefix, uncertain - {prefix})}
    pending_count = len(uncertain_roots) + sum(not under_uncertain(path, uncertain_roots) for path in pending)
    return {"search": "ready", "files": len(files), "chunks": chunks, "pending": pending_count,
            "degraded": generations._get_runtime_state(config.db_path).serving_degraded}


def get_index_status(vault_path: str, db_path: str, provider_dims: int | None = None) -> dict:
    with generations.active_table_reader(db_path, provider_dims) as (_, table, _, degraded):
        indexed = _indexed_hashes(table) if table is not None else {}
        total_chunks = table.count_rows() if table is not None else 0
    state = generations._get_runtime_state(db_path)
    base = {"rebuild_in_progress": state.rebuild_in_progress,
            "last_rebuild_error": state.last_rebuild_error,
            "serving_degraded": state.serving_degraded or degraded}
    if table is None:
        return {"total_chunks": 0, "total_files": 0, "pending_reindex": 0,
                "db_size_mb": 0.0, **base}
    pending = 0
    if vault_path:
        scan = _scan_vault_complete(vault_path)
        if not scan.complete:
            pending = len(scan.errors)
        else:
            current_hashes: dict[str, str] = {}
            for rel_path in scan.files:
                try:
                    raw, _ = _read_note_bytes(vault_path, rel_path)
                    current_hashes[rel_path] = hashlib.sha256(raw).hexdigest()
                except Exception:
                    pending += 1
            pending += sum(indexed.get(path) != digest for path, digest in current_hashes.items())
            pending += len(set(indexed) - set(scan.files))
    size = 0
    if os.path.exists(db_path):
        for dirpath, _, filenames in os.walk(db_path):
            for filename in filenames:
                try:
                    size += os.path.getsize(os.path.join(dirpath, filename))
                except OSError:
                    pass
    return {"total_chunks": total_chunks, "total_files": len(indexed),
            "pending_reindex": pending, "db_size_mb": round(size / (1024 * 1024), 2), **base}
