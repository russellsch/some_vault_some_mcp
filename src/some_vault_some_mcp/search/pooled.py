"""Validate visible indexed rows before each pooled ranking pass."""

import hashlib
from collections import Counter
from dataclasses import dataclass
from itertools import islice

from ..core.filters import escape_string
from ..core.indexer import scoring_vector, under_uncertain
from ..mcp.responses import json_text
from .generations import shared_generation_reader
from .live import _Changed, _Unavailable, _check_cancelled, _status

_BATCH_SIZE = 256
_COLUMN_NAMES = (
    "file_path", "chunk_index", "content_hash", "vector", "content", "title", "heading",
    "tags", "projects", "area", "source_start_byte", "source_end_byte", "section_id",
)


def _rows(table, paths, cancelled):
    paths = iter(paths)
    while batch_paths := list(islice(paths, _BATCH_SIZE)):
        _check_cancelled(cancelled)
        strings = ",".join(f"'{escape_string(path)}'" for path in batch_paths)
        batches = table.search().where(f"file_path IN ({strings})").select(list(_COLUMN_NAMES))
        with batches.to_batches(batch_size=_BATCH_SIZE) as reader:
            for batch in reader:
                _check_cancelled(cancelled)
                yield from batch.to_pylist()


def _file_rows(table, eligible, dimensions, cancelled):
    """Verify complete chunks before permitting any row from a file to score."""
    seen = Counter()
    row_hashes = Counter()
    invalid = set()
    for row in _rows(table, eligible, cancelled):
        path = row["file_path"]
        digest, count = eligible[path]
        index = row["chunk_index"]
        if (row["content_hash"] != digest or not isinstance(index, int) or not 0 <= index < count
                or seen[path] & (1 << index) or not isinstance(row["content"], str)):
            invalid.add(path)
            continue
        try:
            scoring_vector(row["vector"], dimensions)
        except ValueError:
            invalid.add(path)
            continue
        seen[path] |= 1 << index
        # Row order may change when a generation is copied. Chunk indices are unique.
        row_hashes[path] ^= int.from_bytes(hashlib.sha256(json_text(row).encode()).digest(), "big")
    valid = {path: row_hashes[path] for path, (_, count) in eligible.items()
             if path not in invalid and seen[path].bit_count() == count}
    return valid


@dataclass(frozen=True)
class _RankPass:
    generation: str
    signature: bytes
    partial: bool


def _rank_vault(ctx, cancelled, filters, consume, expected=None):
    if reason := _status(ctx, cancelled, ranked=True):
        raise _Unavailable(reason)
    paths, uncertain, skipped = filters.inventory(ctx, cancelled)
    current = {}
    for path in paths:
        _check_cancelled(cancelled)
        try:
            note = filters.live(ctx, path)
        except (OSError, UnicodeError):
            skipped.add(path)
            continue
        if note is not None:
            current[path] = hashlib.sha256(note[0]).hexdigest()
    # Live reads occur outside the lease. The lease and all blocking work in
    # this pass belong to one vault.
    _check_cancelled(cancelled)
    if not ctx.runtime.ready:
        raise _Unavailable("offline")
    try:
        with shared_generation_reader(ctx.config.db_path, ctx.provider) as (table, generation, coverage):
            if table is None:
                raise _Unavailable("index_unavailable")
            _check_cancelled(cancelled)
            uncertain |= {prefix for prefix in coverage["uncertain_prefixes"] if filters.prefix(ctx, prefix)}
            files = coverage["files"]
            eligible = {path: (digest, files[path][1]) for path, digest in current.items()
                        if path in files and files[path][0] == digest and not under_uncertain(path, uncertain)}
            valid = _file_rows(table, eligible, ctx.provider.dimensions, cancelled)
            missing = current.keys() - valid.keys()
            # Include the eligible live revisions even when their chunks are pending.
            signature = hashlib.sha256(json_text([current, valid, sorted(skipped), sorted(uncertain)]).encode()).digest()
            if expected is not None and signature != expected.signature:
                raise _Changed
            for row in _rows(table, (path for path in valid if eligible[path][1]), cancelled):
                consume(ctx.vault, row)
    except (OSError, ValueError, RuntimeError) as exc:
        raise _Unavailable("index_unavailable") from exc
    if not ctx.available:
        raise _Unavailable("offline")
    return _RankPass(generation, signature, bool(missing or skipped or uncertain))
