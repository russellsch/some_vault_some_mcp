"""Authorized adapters for the existing tool schemas."""
import asyncio
import json
import os
from collections import Counter
from datetime import datetime
from pathlib import Path

from anyio import to_thread

from .core.atomic_write import write_guard, write_root
from .core.canvas import canvas_summary, find_edge, find_node, parse_canvas
from .core.frontmatter import extract_all_tags, parse_frontmatter
from .core.note_navigation import find_in_note
from .core.note_pages import page, parse_cursor
from .core.note_source import EditError, json_text, revision, wire_size
from .core.paths import ensure_canvas_extension, ensure_md_extension
from .core.text_pages import text_page
from .tools import canvas, daily, edit, links, write
from .shared_runtime import logical_path

READERS = {"get_note": "note", "get_note_outline": "outline", "get_note_section": "section",
           "get_daily_note": "daily", "find_in_note": "lookup"}
GRAPH = {"get_outlinks", "get_backlinks", "get_graph_neighbors", "find_broken_links", "find_orphans"}
SPLITS = {"plan_note_split", "apply_note_split", "get_note_split_status", "undo_note_split", "finalize_note_split"}


def daily_target(ctx, date=None, clock=None):
    from .shared_policy import path_parts

    captured = datetime.strptime(clock, "%Y%m%d%H%M%S") if clock else (
        daily.parse_date_str(date) if date else datetime.now())
    if clock and date and daily.parse_date_str(date).date() != captured.date():
        raise ValueError("INVALID_CURSOR")
    config = (daily._get_daily_note_config(ctx.root) if getattr(ctx, "legacy", False)
              else daily._shared_daily_settings(ctx.root))
    path, formatted = daily._daily_path(config, captured)
    path_parts(path)
    return logical_path(path), formatted, f"{captured.year:04d}" + captured.strftime("%m%d%H%M%S")


def note_page(ctx, name, args, uri):
    mode = READERS[name]
    if mode == "lookup":
        rel = ctx.resolve(args.pop("path"), fallback=not args.get("cursor"))
        note = ctx.snapshot(rel)
        return find_in_note(ctx.root, rel, snapshot=note, limits=ctx.limits, **args)
    parsed = parse_cursor(args.pop("cursor", None))
    clock = date = None
    literal = True
    if mode == "daily":
        rel, date, clock = daily_target(ctx, args.get("date"), parsed[4] if parsed else None)
        args.pop("date", None)
    else:
        fallback = not parsed and not args.get("expected_revision") and args.get("start_byte") is None
        path = args.pop("path")
        rel = ctx.resolve(path, fallback=fallback and mode != "section")
        literal = rel == ensure_md_extension(path)
    note = ctx.snapshot(rel)
    if (ctx.legacy and mode in ("daily", "note") and literal and not parsed
            and not any(args.get(k) is not None for k in ("expected_revision", "start_byte", "max_bytes"))):
        from .tools.read import _legacy_text
        try:
            text = _legacy_text(note, date, uri is not None)
            if wire_size(text, uri=uri) <= ctx.budget:
                return text
        except (AttributeError, TypeError, ValueError, RecursionError):
            pass
    if uri and mode == "daily" and "get_daily_note" not in ctx.names:
        mode, date, clock = "note", None, None
    reader = "get_daily_note" if mode == "daily" else "get_note"
    hints = [ctx.names[k] for k in (reader, "find_in_note") if k in ctx.names]
    result = page(note, mode=mode, parsed=parsed, clock=clock, date=date, read_tools=hints, uri=uri,
                  descendants=args.pop("include_descendants", False), **args)
    if uri and reader not in ctx.names and result.get("next_cursor"):
        raise EditError("NAVIGATION_DISABLED", "No enabled tool can continue this resource.")
    return result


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


def _bounded(ctx, key, items, limit=None, uri=None, partial=False):
    result = {key: [], "total": len(items), "truncated": False}
    if partial:
        result["partial"] = True
    for item in items:
        if limit and len(result[key]) >= limit:
            result["truncated"] = True
            break
        result[key].append(item)
        if wire_size(json_text(result), uri=uri) > ctx.budget:
            result[key].pop()
            result["truncated"] = True
            break
    return result


def browse(ctx, name, args, uri):
    partial = False
    if name == "get_tags":
        counts = Counter()
        for rel in ctx.paths():
            try:
                raw = ctx.read_sibling(rel)
                if raw is not None:
                    counts.update(set(extract_all_tags(raw.decode())))
            except (OSError, UnicodeError):
                partial = True
        tags = sorted(counts, key=lambda t: (0 if args.get("sort_by") == "name" else -counts[t], t))
        return _bounded(ctx, "tags", [{"tag": t, "count": counts[t]} for t in tags], uri=uri, partial=partial)
    if name in ("list_notes", "list_canvases"):
        prop, value = args.get("frontmatter_property"), args.get("frontmatter_value")
        if (prop is None) != (value is None) or prop is not None and not prop.strip():
            raise ValueError("INVALID_ARGUMENT")
        md = name == "list_notes"
        items = []
        for rel in ctx.paths(".md" if md else ".canvas", action="discover"):
            if _folder(rel, args.get("folder")):
                try:
                    entry = _entry(ctx, rel, args) if md else {"path": rel, "type": "canvas"}
                except (OSError, UnicodeError):
                    partial = True
                    if prop is not None or any(args.get(k) for k in ("tags", "projects", "status", "area")):
                        continue
                    entry = {"path": rel, "type": "markdown"}
                if entry:
                    items.append(entry)
        return _bounded(ctx, "notes" if md else "canvases", items, args.get("limit", 50 if md else None),
                        partial=partial)
    if name == "read_canvas":
        rel = ensure_canvas_extension(logical_path(args["path"]))
        data = parse_canvas(ctx.read(rel).decode())
        node, edge = args.get("node_id"), args.get("edge_id")
        if node is not None and edge is not None:
            raise ValueError("INVALID_ARGUMENT")
        scope = [name, rel, node, edge]
        if ctx.legacy and node is None and edge is None:
            report = canvas_summary(data, args["path"])
            result = text_page(report, args.get("cursor"), ctx.budget, scope)
            return report if result == report else json.loads(result)
        item = find_node(data, node) if node is not None else find_edge(data, edge) if edge is not None else data
        if item is None:
            raise ValueError("NOT_FOUND")
        key = "node" if node is not None else "edge" if edge is not None else "canvas"
        report = json_text({key: item.model_dump(mode="json", by_alias=True, exclude_none=True)})
        return json.loads(text_page(report, args.get("cursor"), ctx.budget, scope))
    if name in GRAPH:
        candidates = set(ctx.paths(action="discover"))
        if "path" in args:
            rel = ctx.resolve(args["path"])
            args["path"] = rel
            candidates.add(rel)
        paths = []
        contents = {}
        for rel in sorted(candidates):
            actions = ctx.actions(rel)
            if "discover" not in actions:
                if rel == args.get("path"):
                    raise ValueError("NOT_FOUND")
                continue
            if "read" in actions:
                try:
                    raw = ctx.read(rel) if rel == args.get("path") else ctx.read_sibling(rel)
                    if raw is None:
                        continue
                    contents[rel] = raw.decode().replace("\r\n", "\n").replace("\r", "\n")
                except (OSError, UnicodeError):
                    if rel == args.get("path"):
                        raise ValueError("LIMIT_EXCEEDED") from None
                    partial = True
            paths.append(rel)
        result = getattr(links, name)((paths, contents), **args)
        if isinstance(result, list):
            return _bounded(ctx, "results", result, partial=partial)
        if partial:
            result["partial"] = True
        return result
    raise ValueError("NOT_FOUND")


def _json(value, expected):
    parsed = json.loads(value)
    if not isinstance(parsed, expected):
        raise ValueError("INVALID_ARGUMENT")
    return parsed


async def write_file(ctx, name, args, *, retry_from=None):
    if name == "create_daily_note":
        if args.get("content") is not None and args.get("template_path") is not None:
            raise ValueError("INVALID_ARGUMENT")
        rel, formatted, _ = daily_target(ctx, args.get("date"))
        ctx.require(rel, "create")
        content = args.get("content") or ""
        if args.get("template_path") is not None:
            template = ensure_md_extension(logical_path(args["template_path"]))
            content = ctx.read(template).decode().replace("{{date}}", formatted)
        name, args = "create_note", dict(path=rel, content=content)

    is_canvas = "canvas" in name
    key = "canvas_path" if "canvas_path" in args else "path"
    input_path = logical_path(args[key])
    rel = (ensure_canvas_extension if is_canvas else ensure_md_extension)(input_path)
    creating = name in ("create_canvas", "create_note")
    deleting = name == "delete_note"
    permanent = deleting and args.get("permanent", False)
    required = (("create",) if creating else ("append",) if name == "append_to_note"
                else ("read", "delete_soft") if deleting else ("read", "edit"))
    if permanent:
        required += ("delete_hard",)
    ctx.require(rel, *required)
    managed = not creating and not deleting
    target = ctx.path(rel, prospective=creating, managed=managed)
    rel = target.relative_to(ctx.root).as_posix()
    args = {**args, key: rel}
    original = None if creating else target.lstat()
    before = None if creating else ctx.read_for_write(rel)
    if retry_from is not None and not before.startswith(retry_from):
        raise ValueError("STALE_REVISION")
    result = {"kind": "created" if creating else "updated", "path": rel}
    if name == "append_to_note":
        result = {"appended": True}
    if deleting:
        if ctx.config.soft_delete_is_permanent and not permanent:
            raise ValueError("PERMANENT_REQUIRED")
        result["kind"] = "deleted"
    if name not in ("edit_note", "patch_note") and wire_size(json_text(result)) > ctx.budget:
        raise ValueError("LIMIT_EXCEEDED")

    def check(path, raw):
        ctx.ensure_available()
        ctx.require(rel, *required)
        if (Path(path).relative_to(ctx.root).as_posix() != rel or
                ctx.path(rel, prospective=creating, managed=managed).relative_to(ctx.root).as_posix() != rel):
            raise ValueError("NOT_FOUND")
        if len(raw) > ctx.config.max_source_bytes:
            raise ValueError("LIMIT_EXCEEDED")
        if not creating:
            current = target.lstat()
            if (not os.path.samestat(current, original) or current.st_ctime_ns != original.st_ctime_ns
                    or ctx.read_for_write(rel) != before):
                raise EditError("STALE_REVISION", "The note changed before saving.")
        ctx.check_change(rel, before, raw)

    root_token = write_root.set(ctx.config)
    token = write_guard.set(check)
    try:
        if name in ("edit_note", "patch_note"):
            if ctx.excluded_tags:
                # A section ordinal needs the caller's revision even when we pin the preview.
                if args.get("section_id") is not None and args.get("expected_revision") is None:
                    raise ValueError("INVALID_ARGUMENT")
                expected = revision(before)
                if args.get("expected_revision") not in (None, expected):
                    return {"kind": "error", "code": "STALE_REVISION", "message": "The note changed.",
                            "current_revision": expected}
                args["expected_revision"] = expected
            return await getattr(edit, name)(ctx.root, **args, limits=ctx.limits,
                                             protected_tags=ctx.config.protected_tags)
        if deleting:
            from .shared_mutations import delete_shared
            await delete_shared(ctx, rel, (original, before), permanent)
        elif is_canvas:
            for field in ("nodes", "edges", "node_ids", "edge_ids"):
                if args.get(field) is not None:
                    args[field] = _json(args[field], list)
                    if field.endswith("_ids") and (not args[field] or
                            any(not isinstance(v, str) or not v for v in args[field])):
                        raise ValueError("INVALID_ARGUMENT")
            if name in {"create_canvas", "add_canvas_node", "update_canvas_node"}:
                args["resolve_target"] = ctx.attachment
            if creating:
                args["blocked_suffixes"] = ctx.config.blocked_path_suffixes
            changed = await getattr(canvas, name)(ctx.root, **args)
            if isinstance(changed, dict) and "id" in changed:
                result["id"] = changed["id"]
            if name == "add_canvas_edge":
                result["id"] = changed
            if wire_size(json_text(result)) > ctx.budget:
                result.pop("id", None)
        elif name == "create_note":
            if args.get("frontmatter") is not None:
                args["frontmatter"] = _json(args["frontmatter"], dict)
            await write.create_note(ctx.root, **args, blocked_suffixes=ctx.config.blocked_path_suffixes)
        elif name == "update_frontmatter":
            await write.update_note_frontmatter(ctx.root, input_path, _json(args["properties"], dict))
        elif name in ("append_to_note", "prepend_to_note"):
            await getattr(write, name)(ctx.root, **args)
        else:
            raise ValueError("NOT_FOUND")
        return result
    except EditError as exc:
        # Only a pre-publication conflict is safe to replay. Recheck access and
        # the protected tags against the new bytes before appending once.
        if name != "append_to_note" or exc.code != "STALE_REVISION" or retry_from is not None or not before:
            raise
    finally:
        write_guard.reset(token)
        write_root.reset(root_token)
    return await write_file(ctx, name, args, retry_from=before)


async def index_tool(ctx, name, args):
    runtime = ctx.runtime
    if name == "vault_reindex":
        ctx.require("/", "reindex")
        path = args.get("path")
        if path is not None:
            path = ctx.resolve(path)
        await to_thread.run_sync(runtime.reindex, path)
        return {"accepted": True}
    ctx.require("/", "diagnostics")
    if not ctx.features["semantic_search"]:
        return {"search": "exact_only"}
    if not ctx.gate.is_ready:
        return {"search": "unavailable" if ctx.gate.error else "indexing"}
    if ctx.excluded_tags:
        return {"search": "ready"}
    from .core.indexer import get_shared_index_status
    return await to_thread.run_sync(get_shared_index_status, ctx.config, ctx.provider)


async def execute(ctx, name, args, uri=None):
    runtime = ctx.runtime
    if name in READERS or name in GRAPH or name in {"get_tags", "list_notes", "read_canvas", "list_canvases"}:
        def read():
            with ctx.guard():
                ctx.ensure_available()
                result = (note_page if name in READERS else browse)(ctx, name, args, uri)
                ctx.ensure_available()
                return result
        return await runtime.io(read)
    # The existing write adapters also do synchronous I/O between awaits.
    def run():
        ctx.ensure_available()
        write = name not in {"plan_note_split", "get_note_split_status", "vault_index_status", "vault_reindex"}
        with ctx.guard(write=write, transaction=write and (name in SPLITS or name == "move_note")):
            result = asyncio.run(_change(ctx, name, args))
        if name in {"plan_note_split", "get_note_split_status", "vault_index_status"} or args.get("dry_run"):
            ctx.ensure_available()
        return result
    return await runtime.io(run)


async def _change(ctx, name, args):
    runtime = ctx.runtime
    if name in {"vault_reindex", "vault_index_status"}:
        return await index_tool(ctx, name, args)
    if name in SPLITS or name == "move_note":
        from .shared_mutations import mutate, outstanding, needs_recovery
        writes = not ctx.legacy and name not in {"plan_note_split", "get_note_split_status"}
        if writes:
            try:
                runtime.lock.mark(True)
            except OSError:
                runtime.offline = True
                raise
        try:
            return await mutate(ctx, name, args)
        except EditError as exc:
            if exc.code == "MOVE_RECOVERY_REQUIRED":
                runtime.offline = True
            raise
        finally:
            if writes and not runtime.offline:
                try:
                    if not ctx.available or needs_recovery(ctx.config, ctx.state_dir, ctx.vault):
                        runtime.offline = True
                    elif not outstanding(ctx.config, ctx.state_dir):
                        runtime.lock.mark(False)
                except Exception:
                    runtime.offline = True
                    raise
    return await write_file(ctx, name, args)
