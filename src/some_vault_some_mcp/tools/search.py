"""Search tool — hybrid, semantic, and exact text search."""

import logging
from collections import defaultdict
from pathlib import Path

from some_vault_some_mcp.core.note_source import EditError, read_snapshot
from some_vault_some_mcp.core.paths import walk_vault
from some_vault_some_mcp.core.filters import escape_like, like_token

logger = logging.getLogger(__name__)


class EmbeddingError(Exception):
    """Raised when the embedding provider call fails — lets the server attribute
    the error to embeddings specifically, instead of blaming Ollama for any
    exception raised anywhere in search."""

# Hybrid scoring weights shared by local and multi-vault ranking.
_SEMANTIC_WEIGHT = 0.7
_KW_WEIGHT = 0.3
_BOOST_FACTOR = 1.2


def _distinct_title(path: str, title) -> str | None:
    if not isinstance(title, str):
        return None
    clean = title.strip()
    if not clean or clean.casefold() == Path(path).stem.strip().casefold():
        return None
    return title


def _score_int(score: float) -> int:
    return int(round(min(1.0, max(0.0, float(score))) * 100))


def _sort_int(row, key: str) -> int:
    value = row.get(key) if hasattr(row, "get") else None
    if value is None or isinstance(value, bool):
        return -1
    try:
        if value != value:  # NaN
            return -1
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return -1


def _ranked_compact(query, db_path, provider, top_k, tags, folder, vault_path, limits, locators,
                    hybrid, *, can_edit: bool):
    from some_vault_some_mcp.core.indexer import ranked_table_reader
    from some_vault_some_mcp.core.note_pages import first_page_end, jump_for

    with ranked_table_reader(db_path, provider) as table:
        if table is None:
            return None, False
        if not table.count_rows():
            return [], False
    try:
        query_vector = provider.embed_query(query)
    except Exception as exc:
        raise EmbeddingError from exc

    # Publication may have happened while the provider ran outside the lease.
    with ranked_table_reader(db_path, provider) as table:
        if table is None:
            return None, False
        ranked = _rank_table(table, query, query_vector, top_k, tags, folder, hybrid)

    current = set(walk_vault(vault_path))
    candidates = defaultdict(list)
    for rank, (score, row) in enumerate(ranked):
        path = row["file_path"]
        if isinstance(path, str) and path in current:
            candidates[path].append((rank, score, row))
    verified = {}
    for path, rows in candidates.items():
        try:
            snapshot = read_snapshot(vault_path, path, limits=limits)
        except (EditError, OSError, UnicodeError):
            continue
        first_end = None
        first_checked = False
        for rank, score, row in rows:
            if snapshot.revision != "sha256:" + str(row.get("content_hash")):
                continue
            hit = {"path": path}
            if title := _distinct_title(path, row.get("title")):
                hit["title"] = title
            if heading := row.get("heading"):
                hit["heading"] = heading
            hit["score"] = _score_int(score)
            content = row["content"]
            hit["snippet"] = content[:300]
            if len(content) > 300:
                hit["clipped"] = True
            if locators and "source_start_byte" in row and "source_end_byte" in row:
                start_val, end_val = row["source_start_byte"], row["source_end_byte"]
                if not isinstance(start_val, bool) and not isinstance(end_val, bool):
                    try:
                        start_i, end_i = int(start_val), int(end_val)
                    except (TypeError, ValueError, OverflowError):
                        start_i = end_i = None
                    if start_i is not None and end_i is not None:
                        if not first_checked:
                            first_end = first_page_end(snapshot, can_edit=can_edit)
                            first_checked = True
                        jump = jump_for(snapshot, path, start_i, end_i, first_end)
                        if jump is not None:
                            hit["start_byte"], hit["revision"] = jump
            verified[rank] = hit
    return [verified[i] for i in sorted(verified)][:top_k], len(verified) < len(ranked)


def _rank_table(table, query, query_vector, top_k, tags, folder, hybrid):
    if table is None or table.count_rows() == 0:
        return []

    # Build where clause for pre-filter
    conditions = []
    if tags:
        tag_conditions = [like_token("tags", t) for t in tags]
        conditions.append(f"({' OR '.join(tag_conditions)})")
    if folder:
        prefix = escape_like(folder.rstrip("/") + "/")
        conditions.append(f"file_path LIKE '{prefix}%'")
    where_clause = " AND ".join(conditions) if conditions else None

    # Semantic pass
    sem_q = table.search(query_vector).metric("cosine").limit(top_k * 2)
    if where_clause:
        sem_q = sem_q.where(where_clause)
    sem_results = sem_q.to_pandas()

    if not hybrid:
        ranked = [(max(0.0, 1 - float(row["_distance"])), row) for _, row in sem_results.iterrows()]
        ranked.sort(key=lambda item: (-item[0], str(item[1]["file_path"]),
                                      _sort_int(item[1], "source_start_byte"),
                                      _sort_int(item[1], "chunk_index")))
        return ranked

    # FTS pass
    try:
        fts_q = table.search(query, query_type="fts").limit(top_k * 2)
        if where_clause:
            fts_q = fts_q.where(where_clause)
        kw_results = fts_q.to_pandas()
    except Exception as e:
        logger.warning(f"FTS search failed (index may not exist): {e}")
        kw_results = sem_results.iloc[0:0]

    # Normalize FTS scores
    max_fts = 0.0
    if not kw_results.empty and "_score" in kw_results.columns:
        max_fts = float(kw_results["_score"].max())

    seen: dict[str, dict] = {}
    for _, row in sem_results.iterrows():
        key = f"{row['file_path']}:{row['chunk_index']}"
        seen[key] = {
            "row": row,
            "sem_score": max(0.0, 1 - float(row.get("_distance", 1))),
            "kw_score": 0.0,
        }
    for _, row in kw_results.iterrows():
        key = f"{row['file_path']}:{row['chunk_index']}"
        raw = float(row.get("_score", 0))
        norm = raw / max_fts if max_fts > 0 else 0.0
        if key in seen:
            seen[key]["kw_score"] = norm
        else:
            seen[key] = {"row": row, "sem_score": 0.0, "kw_score": norm}

    ranked = []
    for key, data in seen.items():
        combined = data["sem_score"] * _SEMANTIC_WEIGHT + data["kw_score"] * _KW_WEIGHT
        if data["sem_score"] > 0 and data["kw_score"] > 0:
            combined *= _BOOST_FACTOR
        ranked.append((combined, data["row"]))

    ranked.sort(key=lambda item: (-item[0], str(item[1]["file_path"]),
                                  _sort_int(item[1], "source_start_byte"),
                                  _sort_int(item[1], "chunk_index")))

    return ranked


def _original_span(line, start, end, sensitive):
    # lower() can expand a code point (İ). Keep complete original characters.
    if sensitive or line.isascii():
        return start, end
    pos = 0
    first = None
    for i, char in enumerate(line):
        pos += len(char.lower())
        if first is None and pos > start:
            first = i
        if pos >= end:
            return first, i + 1
    raise ValueError("Invalid lower-case span")
