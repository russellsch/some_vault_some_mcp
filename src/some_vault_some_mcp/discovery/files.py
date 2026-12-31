"""Authorized, cursor-bound file listings."""

import hashlib
import re
from pathlib import Path

from ..core.frontmatter import extract_all_tags, parse_frontmatter
from ..core.note_source import EditError
from ..mcp.responses import json_text, wire_size
from ..core.storage_identity import cursor_root
from ..shared_runtime import logical_path


def _folder(rel, folder):
    return not folder or rel.startswith(folder.rstrip("/") + "/")


def _values(value):
    if isinstance(value, str):
        value = value.split(",")
    return {str(item).strip().casefold() for item in value} if isinstance(value, list) else set()


def _entry(ctx, rel, args):
    result = {"path": rel, "type": "markdown"}
    prop, wanted = args.get("frontmatter_property"), args.get("frontmatter_value")
    actions = ctx.actions(rel)
    if "discover" not in actions:
        return None
    if "read" not in actions:
        if prop is not None or any(args.get(k) for k in ("tags", "projects", "status", "area")):
            return None
        return result
    raw = ctx.read_sibling(rel)
    if raw is None:
        return None
    text = raw.decode()
    fm, _ = parse_frontmatter(text)
    tags = sorted(extract_all_tags(text))
    if prop is not None:
        value = fm.get(prop)
        entries = value if isinstance(value, list) else [value]
        if value is None or not any(str(item).casefold() == wanted.casefold() for item in entries):
            return None
    for key in ("tags", "projects", "status", "area"):
        actual = tags if key == "tags" else fm.get(key)
        if args.get(key) and not _values(args[key]).intersection(_values(actual)):
            return None
    result.update(tags=tags, title=str(fm.get("title") or Path(rel).stem),
                  status=str(fm.get("status") or ""), area=str(fm.get("area") or ""))
    return result


def list_files(ctx, args):
    prop, value = args.get("frontmatter_property"), args.get("frontmatter_value")
    if (prop is None) != (value is None) or prop is not None and not prop.strip():
        raise ValueError("INVALID_ARGUMENT")
    index_filters = {key: args.get(key) for key in ("tags", "projects", "status", "area")}
    filtered = prop is not None or any(index_filters.values())
    requested = args.get("kinds")
    if requested == [] or filtered and requested is not None and set(requested) != {"markdown"}:
        raise ValueError("INVALID_ARGUMENT")

    kinds = ctx.discovery_kinds()
    subset = {"markdown"} if filtered else requested
    suffixes = tuple(suffix for kind, exts in kinds.items() if subset is None or kind in subset for suffix in exts)
    folder = (args.get("folder") or "").rstrip("/")
    if folder:
        logical_path(folder, local=ctx.unfiltered_local)
    paths = sorted(path for path in ctx.paths(suffixes, action="discover") if _folder(path, folder)) if suffixes else []

    entry_filters = args
    if "markdown" in kinds and ctx.unfiltered_local and any(index_filters.values()):
        from ..tools.read import _list_from_index

        if not ctx.gate.is_ready:
            raise ValueError("INDEX_UNAVAILABLE" if ctx.gate.error else "INDEX_BUSY")
        if not ctx.config.db_path:
            raise EditError("INDEX_UNAVAILABLE",
                            "Filtering by tags, projects, status or area requires a configured index path.")
        try:
            candidates = {path for path in _list_from_index(ctx.config.db_path, **index_filters)
                          if isinstance(path, str)}
        except RuntimeError as exc:
            raise EditError("INDEX_UNAVAILABLE", str(exc)) from None
        paths = [path for path in paths if path in candidates]
        entry_filters = {key: value for key, value in args.items() if key not in index_filters}

    query = sorted((key, value) for key, value in args.items() if key != "cursor")
    digest = hashlib.sha256(json_text([cursor_root.get(), query, paths]).encode()).hexdigest()[:32]
    start = 0
    cursor = args.get("cursor")
    if cursor is not None:
        match = re.fullmatch(r"([0-9a-f]{32})\.([1-9][0-9]{0,18})", cursor)
        if not match or match[1] != digest or int(match[2]) >= len(paths):
            raise ValueError("INVALID_CURSOR")
        start = int(match[2])

    type_by_suffix = {suffix: kind for kind, exts in kinds.items() for suffix in exts}
    rows = []
    partial = False
    next_cursor = None
    for index in range(start, len(paths)):
        rel = paths[index]
        kind = type_by_suffix["." + rel.lower().rsplit(".", 1)[-1]]
        minimal = {"path": rel, "type": kind}
        row = minimal
        if kind == "markdown":
            try:
                row = _entry(ctx, rel, entry_filters)
            except (OSError, UnicodeError):
                partial = True
                row = None if filtered else minimal
            if row is None:
                continue
        if len(rows) == args.get("limit", 50):
            next_cursor = f"{digest}.{index}"
            break
        # Reserve the continuation and optional partial flag while fitting entries.
        candidate_cursor = f"{digest}.{index + 1}" if index + 1 < len(paths) else None
        candidate = {"files": rows + [row], "next_cursor": candidate_cursor}
        if partial or candidate_cursor is not None:
            candidate["partial"] = True
        if wire_size(json_text(candidate)) > ctx.budget:
            if rows:
                next_cursor = f"{digest}.{index}"
                break
            if row != minimal:
                row = dict(minimal, metadata_omitted=True)
            candidate["files"] = [row]
            if wire_size(json_text(candidate)) > ctx.budget:
                raise EditError("LIMIT_EXCEEDED", "Response budget too small to return a file entry.")
        rows.append(row)

    result = {"files": rows, "next_cursor": next_cursor}
    if partial:
        result["partial"] = True
    return result
