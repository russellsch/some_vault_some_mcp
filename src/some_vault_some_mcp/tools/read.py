"""Read tools: get_note and list_notes."""

import logging
from pathlib import Path

from some_vault_some_mcp.core.filters import escape_string, like_token
from some_vault_some_mcp.core.frontmatter import parse_frontmatter, extract_all_tags
from some_vault_some_mcp.core.paths import (
    VaultPathError,
    ensure_md_extension,
    resolve_note_path,
    resolve_vault_path,
    walk_vault,
)
from some_vault_some_mcp.models import NoteContent, NoteMetadata

logger = logging.getLogger(__name__)


def _resolve_note_relpath(vault_path: str, path: str) -> str | None:
    """Map a user-supplied note reference to a vault-relative .md path.

    Fast path: the literal path (with .md ensured) when it exists on disk.
    Fallback: Obsidian-style resolution (exact relative path or basename)
    against every note in the vault.
    """
    candidate = ensure_md_extension(path)
    try:
        full_path = resolve_vault_path(vault_path, candidate)
    except VaultPathError:
        return None
    if Path(full_path).exists():
        return candidate
    return resolve_note_path(candidate, walk_vault(vault_path))


def get_note(vault_path: str, path: str) -> NoteContent | None:
    """Read a single note. Path is extension-agnostic and resolves
    Obsidian-style ("todo", "todo.md", and a bare basename all work)."""
    rel_path = _resolve_note_relpath(vault_path, path)
    if rel_path is None:
        return None

    try:
        full_path = resolve_vault_path(vault_path, rel_path)
    except VaultPathError:
        return None

    p = Path(full_path)
    if not p.exists():
        return None

    content = p.read_text(encoding="utf-8", errors="replace")
    fm, body = parse_frontmatter(content)
    tags = extract_all_tags(content)
    title = fm.get("title") or p.stem

    return NoteContent(
        file_path=rel_path,
        title=str(title),
        content=body,
        frontmatter=fm,
        tags=tags,
    )


def list_notes(
    vault_path: str,
    db_path: str | None = None,
    folder: str | None = None,
    tags: list[str] | None = None,
    projects: list[str] | None = None,
    status: str | None = None,
    area: str | None = None,
    frontmatter_property: str | None = None,
    frontmatter_value: str | None = None,
    include_content: bool = False,
    limit: int = 50,
) -> tuple[list[NoteMetadata], int]:
    """Enumerate vault notes with optional filtering.

    Returns (results, total_count).

    Filtering strategy:
    - index-backed fields (tags/projects/status/area): require a configured LanceDB path
    - frontmatter_property: scan files (or filtered candidate set from index)
    - no filters: filesystem walk
    """
    if type(limit) is not int or limit < 1:
        raise ValueError("limit must be a positive integer.")
    if (frontmatter_property is None) != (frontmatter_value is None):
        raise ValueError("Supply frontmatter_property and frontmatter_value together.")
    if frontmatter_property is not None and not frontmatter_property.strip():
        raise ValueError("frontmatter_property must be a non-empty key.")

    use_index = tags or projects or status or area

    candidate_paths: list[str] | None = None

    if use_index:
        if not db_path:
            raise RuntimeError("Filtering by tags, projects, status or area requires a configured index path.")
        candidate_paths = _list_from_index(db_path, tags, projects, status, area)
        # Database values are untrusted.  Require an exact match in a fresh
        # vault walk before any caller-supplied filter, count, or limit.
        candidate_paths = _safe_index_candidates(vault_path, candidate_paths)

    if frontmatter_property is not None and frontmatter_value is not None:
        candidate_paths = _filter_by_frontmatter(
            vault_path, candidate_paths, frontmatter_property, frontmatter_value
        )

    if candidate_paths is None:
        # Filesystem walk
        candidate_paths = walk_vault(vault_path)

    # Apply folder filter
    if folder and candidate_paths is not None:
        candidate_paths = [
            p for p in candidate_paths
            if p.startswith(folder.rstrip("/") + "/") or p == folder
        ]

    candidate_paths = sorted(set(candidate_paths))
    total = len(candidate_paths)
    limited = candidate_paths[:limit]

    results = []
    for rel_path in limited:
        meta = _build_metadata(vault_path, rel_path, include_content)
        if meta:
            results.append(meta)

    return results, total


def _safe_index_candidates(vault_path: str, candidate_paths: list[object]) -> list[str]:
    """Keep only readable, current vault notes represented by index values."""
    current_paths = set(walk_vault(vault_path))
    safe: list[str] = []
    for rel_path in candidate_paths:
        if not isinstance(rel_path, str) or rel_path not in current_paths:
            continue
        try:
            # Resolve immediately before the probe read.  The probe ensures an
            # unreadable DB candidate cannot inflate total_count.
            full_path = Path(resolve_vault_path(vault_path, rel_path))
            full_path.read_text(encoding="utf-8", errors="replace")
        except (VaultPathError, OSError, UnicodeError):
            continue
        safe.append(rel_path)
    return safe


def _list_from_index(
    db_path: str,
    tags: list[str] | None,
    projects: list[str] | None,
    status: str | None,
    area: str | None,
) -> list[str]:
    """Query LanceDB for file paths matching metadata filters (pre-filter)."""
    try:
        from some_vault_some_mcp.core.indexer import active_table_reader

        with active_table_reader(db_path) as (_, table, _, _):
            if table is None:
                raise RuntimeError("No active index.")
            if table.count_rows() == 0:
                return []

            conditions = []
            if tags:
                conditions.append(f"({' OR '.join(like_token('tags', t) for t in tags)})")
            if projects:
                conditions.append(f"({' OR '.join(like_token('projects', p) for p in projects)})")
            if status:
                conditions.append(f"status = '{escape_string(status)}'")
            if area:
                conditions.append(f"area = '{escape_string(area)}'")

            where = " AND ".join(conditions)
            df = table.search().where(where).select(["file_path"]).to_pandas()
            return list(df["file_path"].unique())
    except Exception as e:
        logger.warning(f"Index filter failed: {e}")
        raise RuntimeError("Index filter failed. Check vault_index_status or reindex.") from e


def _filter_by_frontmatter(
    vault_path: str,
    candidate_paths: list[str] | None,
    prop: str,
    value: str,
) -> list[str]:
    """Scan files for frontmatter property=value match (case-insensitive)."""
    if candidate_paths is None:
        candidate_paths = walk_vault(vault_path)

    value_lower = value.lower()
    matching = []
    for rel_path in candidate_paths:
        try:
            full_path = Path(resolve_vault_path(vault_path, rel_path))
            content = full_path.read_text(encoding="utf-8", errors="replace")
        except (VaultPathError, OSError, UnicodeError):
            continue
        fm, _ = parse_frontmatter(content)
        prop_val = fm.get(prop)
        if prop_val is None:
            continue
        if isinstance(prop_val, list):
            if any(str(v).lower() == value_lower for v in prop_val):
                matching.append(rel_path)
        else:
            if str(prop_val).lower() == value_lower:
                matching.append(rel_path)

    return matching


def _build_metadata(vault_path: str, rel_path: str, include_content: bool) -> NoteMetadata | None:
    try:
        full_path = Path(resolve_vault_path(vault_path, rel_path))
        content = full_path.read_text(encoding="utf-8", errors="replace")
    except (VaultPathError, OSError, UnicodeError):
        return None

    fm, _ = parse_frontmatter(content)
    tags_raw = fm.get("tags", [])
    if isinstance(tags_raw, str):
        tags_raw = [t.strip() for t in tags_raw.split(",") if t.strip()]
    elif not isinstance(tags_raw, list):
        tags_raw = []

    projects_raw = fm.get("projects", [])
    if isinstance(projects_raw, str):
        projects_raw = [p.strip() for p in projects_raw.split(",") if p.strip()]
    elif not isinstance(projects_raw, list):
        projects_raw = []

    title = fm.get("title") or full_path.stem
    status = fm.get("status")
    area = fm.get("area")
    created = (
        str(fm.get("date created") or fm.get("dateCreated") or fm.get("date") or fm.get("created") or "")
        or None
    )

    return NoteMetadata(
        file_path=rel_path,
        title=str(title),
        tags=[str(t).lower() for t in tags_raw],
        projects=[str(p) for p in projects_raw],
        status=str(status) if status else None,
        area=str(area) if area else None,
        created=created,
    )


def _legacy_text(snapshot, daily_date, resource):
    """Render the original four display formats from the same live snapshot."""
    import json

    text = snapshot.raw.decode().replace("\r\n", "\n").replace("\r", "\n")
    fm, body = parse_frontmatter(text)
    if resource:
        return body
    lines = []
    if daily_date is not None:
        lines.extend((f"Daily Note: {daily_date}", f"Path: {snapshot.path}", ""))
    if fm:
        lines.append("--- Frontmatter ---")
        for key, value in fm.items():
            lines.append(f"{key}: {json.dumps(value, default=lambda d: d.isoformat())}")
        lines.extend(("--- End Frontmatter ---", ""))
    if daily_date is not None:
        lines.append(body)
        return "\n".join(lines)
    if tags := extract_all_tags(text):
        lines.extend((f"Tags: {', '.join(tags)}", ""))
    return "\n".join(lines) + body


def read_page(vault_path, limits, names, *, mode="note", path=None, date=None, cursor=None,
              max_bytes=None, start_byte=None, expected_revision=None, section_id=None,
              include_descendants=False, uri=None):
    """Resolve a caller's first read once. Never retarget a bound request by basename."""
    from ..core.note_pages import invalid_cursor, page, parse_cursor
    from ..core.note_source import EditError, read_snapshot, wire_size
    from . import daily

    parsed = parse_cursor(cursor)
    bound = parsed is not None or expected_revision is not None or start_byte is not None or mode == "section"
    clock = formatted = None
    if mode == "daily":
        try:
            if parsed:
                if not parsed[4]:
                    raise invalid_cursor()
                captured = daily.datetime.strptime(parsed[4], "%Y%m%d%H%M%S")
                if date is not None and daily.parse_date_str(date).date() != captured.date():
                    raise invalid_cursor()
            else:
                captured = daily.parse_date_str(date) if date else daily.datetime.now()
            path, formatted = daily._resolve_daily_note_path(vault_path, captured=captured)
            clock = f"{captured.year:04d}" + captured.strftime("%m%d%H%M%S")
        except ValueError:
            raise EditError("INVALID_ARGUMENT", "Invalid daily note settings or date. Use YYYY-MM-DD.") from None
    elif not bound:
        if (not path or len(path) > 4096 or path.startswith(("/", "\\"))
                or ".." in path.replace("\\", "/").split("/") or path[1:2] == ":"):
            raise EditError("INVALID_PATH", "Use a vault-relative note path.")
        try:
            resolved = _resolve_note_relpath(vault_path, path)
        except (OSError, ValueError):
            raise EditError("INVALID_PATH", "Cannot resolve the note path.") from None
        if resolved is None:
            raise EditError("NOT_FOUND", "Note not found.")
        path = Path(resolved).as_posix()

    note = read_snapshot(vault_path, path, limits=limits)
    if bound and note.path != path:
        raise invalid_cursor() if parsed else EditError("INVALID_PATH", "Use the exact resolved_path.")
    if mode in ("daily", "note") and not bound and max_bytes is None:
        try:
            text = _legacy_text(note, formatted, uri is not None)
        except (AttributeError, TypeError, ValueError, RecursionError):
            pass  # A value without a display representation can still be read raw.
        else:
            if wire_size(text, uri=uri) <= limits.response:
                return text
    if uri and mode == "daily" and "get_daily_note" not in names:
        mode, formatted, clock = "note", None, None
    reader = "get_daily_note" if mode == "daily" else "get_note"
    tools = [names[key] for key in (reader, "find_in_note") if key in names]
    if uri and reader not in names:
        raise EditError("NAVIGATION_DISABLED", "No enabled tool can continue this resource.")
    return page(note, mode=mode, parsed=parsed, start_byte=start_byte, expected_revision=expected_revision,
                max_bytes=max_bytes, section_id=section_id, descendants=include_descendants,
                clock=clock, date=formatted, read_tools=tools, uri=uri)
