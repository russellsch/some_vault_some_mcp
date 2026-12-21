"""Search tool — hybrid, semantic, and exact text search."""

import logging
import re
from collections import defaultdict

from some_vault_some_mcp.core.note_source import EditError, NoteLimits, json_text, read_snapshot
from some_vault_some_mcp.core.paths import walk_vault
from some_vault_some_mcp.core.filters import escape_like, like_token, split_tokens
from some_vault_some_mcp.models import SearchResult, TextSearchMatch, TextSearchResult

logger = logging.getLogger(__name__)


class EmbeddingError(Exception):
    """Raised when the embedding provider call fails — lets the server attribute
    the error to embeddings specifically, instead of blaming Ollama for any
    exception raised anywhere in search."""

# Hybrid scoring weights and boost factor — exposed for unit testing
_SEMANTIC_WEIGHT = 0.7
_KW_WEIGHT = 0.3
_BOOST_FACTOR = 1.2


def semantic_search(query, db_path, provider, top_k=10, tags=None, folder=None, *,
                    vault_path, limits=NoteLimits(), locators=True):
    return _ranked(query, db_path, provider, top_k, tags, folder, vault_path, limits, locators, False)[0] or []


def hybrid_search(query, db_path, provider, top_k=10, tags=None, folder=None, *,
                  vault_path, limits=NoteLimits(), locators=True):
    return _ranked(query, db_path, provider, top_k, tags, folder, vault_path, limits, locators, True)[0] or []


def _locator(snapshot, path, start, end, kind):
    from some_vault_some_mcp.core.note_pages import can_open_page

    raw = snapshot.raw
    if (snapshot.path != path or not 0 <= start < end <= len(raw)
            or (end < len(raw) and raw[end] & 0xc0 == 0x80)
            or raw[start] & 0xc0 == 0x80 or not can_open_page(snapshot, start)):
        return {}
    line = max(raw.rfind(b"\r", 0, start), raw.rfind(b"\n", 0, start)) + 1
    return {"source_revision": snapshot.revision,
            "page_start_byte": line if line == start or can_open_page(snapshot, line) else None,
            f"{kind}_start_byte": start, f"{kind}_end_byte": end}


def _ranked(query, db_path, provider, top_k, tags, folder, vault_path, limits, locators, hybrid):
    from some_vault_some_mcp.core.indexer import ranked_table_reader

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
        for rank, score, row in rows:
            if snapshot.revision != "sha256:" + str(row.get("content_hash")):
                continue
            locator = {}
            if locators and "source_start_byte" in row and "source_end_byte" in row:
                try:
                    locator = _locator(snapshot, path, int(row["source_start_byte"]),
                                       int(row["source_end_byte"]), "source")
                except (TypeError, ValueError, OverflowError):
                    pass
                if locator and isinstance(row.get("section_id"), str):
                    locator["section_id"] = row["section_id"]
            verified[rank] = SearchResult(
                title=row.get("title", ""), file_path=path, heading=row.get("heading") or None,
                snippet=row["content"][:300], clipped=len(row["content"]) > 300,
                score=round(score, 4), tags=split_tokens(row.get("tags", "")),
                projects=split_tokens(row.get("projects", "")), area=row.get("area") or None,
                **locator,
            )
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
        return [(max(0.0, 1 - float(row["_distance"])), row) for _, row in sem_results.iterrows()]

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
        combined = min(combined, 1.0)
        ranked.append((combined, data["row"]))

    ranked.sort(key=lambda x: x[0], reverse=True)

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


def exact_search(query: str, vault_path: str, top_k: int = 10, folder: str | None = None,
                 case_sensitive: bool = False, tags: list[str] | None = None, *,
                 limits=NoteLimits(), locators=True) -> list[TextSearchResult]:
    """Literal substring search with one hit per matching line."""
    return _exact_search(query, vault_path, top_k, folder, case_sensitive, tags, limits, locators)[0]


def _exact_search(query, vault_path, top_k, folder, case_sensitive, tags, limits, locators):
    from some_vault_some_mcp.core.frontmatter import extract_all_tags

    needle = query if case_sensitive else query.lower()
    if not needle:
        return [], False
    results = []
    skipped = False
    for path in walk_vault(vault_path):
        if folder and not path.startswith(folder.rstrip("/") + "/"):
            continue
        try:
            snapshot = read_snapshot(vault_path, path, limits=limits)
        except (EditError, OSError, UnicodeError):
            skipped = True
            continue
        text = snapshot.raw.decode()
        if tags:
            note_tags = set(extract_all_tags(text.replace("\r\n", "\n").replace("\r", "\n")))
            if not any(t.lower() in note_tags for t in tags):
                continue
        matches = []
        offset = 0
        for number, match in enumerate(re.finditer(r"[^\r\n]*(?:\r\n?|\n|\Z)", text), 1):
            raw_line = match[0]
            line = raw_line.rstrip("\r\n")
            pos = (line if case_sensitive else line.lower()).find(needle)
            if pos >= 0:
                if len(matches) == 20:
                    matches.append(TextSearchMatch(line=0, content="[more matches truncated]"))
                    break
                first, last = _original_span(line, pos, pos + len(needle), case_sensitive)
                start = offset + len(line[:first].encode())
                end = start + len(line[first:last].encode())
                width = min(300, limits.response // 4)
                left = min(max(0, len(line) - width), max(0, first - width // 3))
                right = min(len(line), left + width)
                snippet = line[left:right]
                leading = min(first - left, len(snippet) - len(snippet.lstrip()))
                snippet = snippet[leading:].rstrip()
                locator = _locator(snapshot, path, start, end, "match") if locators else {}
                matches.append(TextSearchMatch(line=number, content=snippet, hit_offset=first-left-leading,
                                               clipped=bool(left or right < len(line)), **locator))
            offset += len(raw_line.encode())
        if matches:
            results.append(TextSearchResult(relative_path=path, matches=matches))
            if len(results) >= top_k:
                break
    return results, skipped


def _locator_line(path, hit):
    if hit.source_revision is None:
        return ""
    fields = hit.model_dump(exclude_none=True, include={
        "source_revision", "page_start_byte", "source_start_byte", "source_end_byte",
        "match_start_byte", "match_end_byte", "section_id",
    })
    return "\n   Locator: " + json_text({"path": path, **fields})


def _format_results(results, mode, top_k, limits, lookup_name, skipped):
    from some_vault_some_mcp.core.note_source import wire_size

    exact = mode == "exact"
    truncated = len(results) > top_k
    advice = "\nTruncated: true\nNarrow the query or folder."
    if exact and lookup_name:
        advice += f" Use {lookup_name} within a note for more hits."
    if wire_size(advice) > limits.response // 2:
        advice = "\nTruncated: true\nNarrow the query or folder."

    def display(value, cap=160):
        nonlocal truncated
        if len(value) > cap:
            value = value[:cap] + "…"
            truncated = True
        return json_text(value)[1:-1]

    warning = ""
    if skipped:
        warning = ("Partial search. Some notes were unreadable or exceeded the source limit.\n" if exact
                   else "Partial search. Some indexed matches could not be verified.\n")
    if not results:
        return warning + "No results verified." if skipped else "No results found."
    count = min(len(results), top_k)
    text = warning + f"Found {count} results ({mode}):\n"
    for index, result in enumerate(results[:top_k], 1):
        if exact:
            path = result.relative_path
            heading = f"\n## {display(path)}"
            hits = result.matches
        else:
            path = result.file_path
            section = f" > {display(result.heading)}" if result.heading else ""
            heading = (f"\n**{index}. {display(result.title or path)}**{section}"
                       f"\n   Path: {display(path)}\n   Score: {result.score:.3f}")
            hits = [result]
        for hit in hits:
            if exact and not hit.line:
                truncated = True
                break
            truncated |= hit.clipped
            prefix = f"\n  Line {hit.line}: " if exact else "\n   "
            snippet = hit.content if exact else hit.snippet
            item = heading + prefix + display(snippet, 300) + ("…" if hit.clipped else "")
            locator = _locator_line(path, hit)
            if wire_size(text + item + locator + advice) > limits.response:
                truncated = True
                # Preserve the actual hit when a long escaped line cannot fit.
                start = hit.hit_offset if exact else 0
                compact = (f"\n## {display(path, 32)}" if heading else "") + prefix
                compact += display(snippet[start:start + 16]) + "…"
                if wire_size(text + compact + locator + advice) <= limits.response:
                    item = compact
                else:
                    locator = ""
                    if wire_size(text + item + advice) > limits.response:
                        item = compact
            if wire_size(text + item + locator + advice) > limits.response:
                return text.rstrip() + advice
            text += item + locator
            heading = ""
        text += "\n"
    return text.rstrip() + (advice if truncated else "")


def search_text(query, mode, top_k, tags, folder, case_sensitive, *, vault_path, db_path,
                provider, limits, reader_name, lookup_name, indexing=False):
    """Return bounded search text or raise a coded error for the MCP handler."""
    if mode not in ("hybrid", "semantic", "exact"):
        raise EditError("INVALID_ARGUMENT", "Unknown mode. Use 'hybrid', 'semantic', or 'exact'.")
    if type(top_k) is not int or not 1 <= top_k <= 100:
        raise EditError("INVALID_ARGUMENT", "top_k must be an integer from 1 to 100.")
    if not query:
        raise EditError("INVALID_ARGUMENT", "Supply a nonempty search query.")
    try:
        if mode == "exact":
            results, skipped = _exact_search(query, vault_path, top_k + 1, folder, case_sensitive,
                                             tags, limits, bool(reader_name))
        else:
            results = None
            if provider is not None and db_path:
                results, skipped = _ranked(query, db_path, provider, top_k + 1, tags, folder, vault_path,
                                           limits, bool(reader_name), mode == "hybrid")
            if results is None:
                if indexing:
                    raise EditError("INDEX_UNAVAILABLE", "The search index is being built. Use mode='exact' while waiting.")
                raise EditError("INDEX_UNAVAILABLE", "No compatible search index is available. Use mode='exact' or rebuild the index.")
        return _format_results(results, mode, top_k, limits, lookup_name, skipped)
    except EditError:
        raise
    except EmbeddingError:
        raise EditError("EMBEDDING_FAILED", "Embedding provider error. Use mode='exact' or retry later.")
    except Exception:
        logger.exception("Search failed")
        raise EditError("SEARCH_FAILED", "Search failed. Check the vault and index configuration.")
