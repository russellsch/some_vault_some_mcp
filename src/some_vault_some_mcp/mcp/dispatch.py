"""Authorized adapters for the existing tool schemas."""
import asyncio
import json
import os
from pathlib import Path

from anyio import to_thread

from ..shared_images import create_image, view_image
from ..shared_search import search
from ..core.atomic_write import write_guard, write_root
from ..core.canvas import find_edge, find_node, parse_canvas
from ..core.frontmatter import parse_frontmatter
from ..core.note_navigation import find_in_note
from ..core.note_pages import page, parse_cursor
from ..core.note_source import EditError, revision, verify_revision
from .responses import json_text, wire_size
from ..core.paths import check_blocked_suffixes, ensure_canvas_extension, ensure_md_extension
from ..core.text_pages import text_page
from ..core.storage_identity import cursor_root
from ..discovery.files import list_files
from ..discovery.graph import query_graph
from ..discovery.tags import get_tags
from ..tools import canvas, daily, edit, write
from ..shared_runtime import logical_path
from ..shared_view import can_edit_path
from .rules import RULES

READERS = {"get_note": "note", "get_note_outline": "outline", "get_note_section": "section",
           "get_daily_note": "daily", "find_in_note": "lookup"}
SPLITS = {"plan_note_split", "apply_note_split", "get_note_split_status", "undo_note_split", "finalize_note_split"}


def daily_target(ctx, date=None, clock=None):
    from ..permissions.policy import path_parts

    captured = daily.datetime.strptime(clock, "%Y%m%d%H%M%S") if clock else (
        daily.parse_date_str(date) if date else daily.datetime.now())
    if clock and date and daily.parse_date_str(date).date() != captured.date():
        raise ValueError("INVALID_CURSOR")
    config = (daily._get_daily_note_config(ctx.root) if getattr(ctx, "single_vault", False)
              else daily._shared_daily_settings(ctx.root))
    path, formatted = daily._daily_path(config, captured)
    if getattr(ctx, "unfiltered_local", False):
        path = daily._validated_daily_relpath(ctx.root, path)
    else:
        path_parts(path)
        logical_path(path)
    return path, formatted, f"{captured.year:04d}" + captured.strftime("%m%d%H%M%S")


def note_page(ctx, name, args, uri):
    mode = READERS[name]
    if name == "get_note":
        ctx = ctx.for_note_read()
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
    if uri and ctx.single_vault and literal:
        text = note.raw.decode().replace("\r\n", "\n").replace("\r", "\n")
        _, body = parse_frontmatter(text)
        if wire_size(body, uri=uri) <= ctx.budget:
            return body
    if uri and mode == "daily" and "get_daily_note" not in ctx.names:
        mode, date, clock = "note", None, None
    reader = "get_daily_note" if mode == "daily" else "get_note"
    hints = [ctx.names[k] for k in (reader, "find_in_note") if k in ctx.names]
    result = page(note, mode=mode, parsed=parsed, clock=clock, date=date, read_tools=hints, uri=uri,
                  descendants=args.pop("include_descendants", False),
                  can_edit=can_edit_path(ctx, note.path), **args)
    if uri and reader not in ctx.names and result.get("next_cursor"):
        raise EditError("NAVIGATION_DISABLED", "No enabled tool can continue this resource.")
    return result


def read_canvas(ctx, name, args, uri):
    rel = ensure_canvas_extension(logical_path(args["path"], local=ctx.unfiltered_local))
    data = parse_canvas(ctx.read(rel).decode())
    node, edge = args.get("node_id"), args.get("edge_id")
    if node is not None and edge is not None:
        raise ValueError("INVALID_ARGUMENT")
    scope = [name, rel, node, edge]
    item = find_node(data, node) if node is not None else find_edge(data, edge) if edge is not None else data
    if item is None:
        raise ValueError("NOT_FOUND")
    key = "node" if node is not None else "edge" if edge is not None else "canvas"
    report = json_text({key: item.model_dump(mode="json", by_alias=True, exclude_unset=True)})
    return json.loads(text_page(report, args.get("cursor"), ctx.budget, scope))


def _json(value, expected):
    parsed = json.loads(value)
    if not isinstance(parsed, expected):
        raise ValueError("INVALID_ARGUMENT")
    return parsed


async def write_file(ctx, name, args, *, retry_from=None):
    if name == "create_daily_note":
        if args.get("content") is not None and args.get("template_path") is not None:
            raise EditError("INVALID_ARGUMENT", "Supply only one of content and template_path.")
        rel, formatted, _ = daily_target(ctx, args.get("date"))
        ctx.require(rel, "create")
        content = args.get("content") or ""
        if args.get("template_path") is not None:
            template = ensure_md_extension(logical_path(args["template_path"], local=ctx.unfiltered_local))
            content = ctx.read(template).decode().replace("{{date}}", formatted)
        name, args = "create_note", dict(path=rel, content=content)

    is_canvas = "canvas" in name
    key = "canvas_path" if "canvas_path" in args else "path"
    input_path = logical_path(args[key], local=ctx.unfiltered_local)
    rel = (ensure_canvas_extension if is_canvas else ensure_md_extension)(input_path)
    creating = name in ("create_canvas", "create_note")
    deleting = name == "delete_note"
    permanent = deleting and args.get("permanent", False)
    required = (("create",) if creating else ("append",) if name == "append_to_note"
                else ("read", "delete_soft") if deleting else ("read", "edit"))
    if permanent:
        required += ("delete_hard",)
    ctx.require(rel, *required)
    if creating:
        try:
            check_blocked_suffixes(input_path, ctx.config.blocked_path_suffixes, ctx.config.blocked_suffix_message)
        except ValueError as exc:
            raise EditError("INVALID_ARGUMENT", str(exc)) from None
    managed = not creating and not deleting
    target = ctx.path(rel, prospective=creating, managed=managed)
    rel = target.relative_to(ctx.root).as_posix()
    args = {**args, key: rel}
    original = None if creating else target.lstat()
    before = None if creating or (deleting and ctx.unfiltered_local) else ctx.read_for_write(rel)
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
                if args.get("expected_revision") is not None:
                    try:
                        verify_revision(args["expected_revision"], expected)
                    except EditError as exc:
                        if exc.code == "STALE_REVISION":
                            return {"kind": "error", "code": "STALE_REVISION",
                                    "message": str(exc), **exc.extras}
                        raise
                args["expected_revision"] = expected
            return await getattr(edit, name)(ctx.root, **args, limits=ctx.limits,
                                             protected_tags=ctx.config.protected_tags)
        if deleting:
            from ..shared_mutations import delete_shared
            await delete_shared(ctx, rel, (original, before), permanent)
        elif is_canvas:
            for field in ("nodes", "edges", "node_ids", "edge_ids"):
                if args.get(field) is not None:
                    args[field] = _json(args[field], list)
                    if field.endswith("_ids") and (not args[field] or
                            any(not isinstance(v, str) or not v.strip() for v in args[field])):
                        raise ValueError("INVALID_ARGUMENT")
                    if field.endswith("_ids"):
                        for value in args[field]:
                            value.encode("utf-8")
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


def _reindex_local(ctx, path):
    from ..core.indexer import has_compatible_index
    from ..core.paths import AmbiguousNoteError
    from ..tools.index import vault_reindex

    runtime, cfg = ctx.runtime, ctx.config
    # Shutdown drains this lock even when the request has been cancelled.
    if not runtime.index_lock.acquire(blocking=False):
        raise ValueError("INDEX_BUSY")
    try:
        if runtime.closed or not ctx.provider or not cfg.db_path:
            raise ValueError("INDEX_UNAVAILABLE")
        with ctx.guard():
            ctx.ensure_available()
            try:
                vault_reindex(ctx.root, cfg.db_path, ctx.provider, single_file=path,
                              verify_root=cfg.root_lock.verify if cfg.root_lock else None)
            except AmbiguousNoteError:
                raise
            except Exception as exc:
                if not has_compatible_index(cfg.db_path, ctx.provider):
                    ctx.gate.set_failed(str(exc))
                raise ValueError("INDEX_UNAVAILABLE") from exc
            ctx.gate.reset_to_ready()
    finally:
        runtime.index_lock.release()


async def index_tool(ctx, name, args):
    runtime = ctx.runtime
    if name == "vault_reindex":
        ctx.require("/", "reindex")
        path = args.get("path")
        if ctx.single_vault and not ctx.gate.is_ready and not ctx.gate.error:
            raise ValueError("INDEX_BUSY")
        if ctx.unfiltered_local:
            await to_thread.run_sync(_reindex_local, ctx, path)
        else:
            await to_thread.run_sync(runtime.reindex, ctx.resolve(path) if path is not None else None)
        return {"accepted": True}
    ctx.require("/", "diagnostics")
    if not ctx.features["semantic_search"]:
        return {"search": "exact_only"}
    if not ctx.gate.is_ready:
        return {"search": "unavailable" if ctx.gate.error else "indexing"}
    if ctx.excluded_tags:
        return {"search": "ready"}
    if ctx.unfiltered_local:
        from ..core.indexer import get_index_status, has_compatible_index
        if (ctx.provider is None or not ctx.config.db_path
                or not await to_thread.run_sync(has_compatible_index, ctx.config.db_path, ctx.provider)):
            return {"search": "unavailable"}
        status = await to_thread.run_sync(get_index_status, ctx.root, ctx.config.db_path, ctx.provider.dimensions)
        return {"search": "ready", "files": status["total_files"], "chunks": status["total_chunks"],
                "pending": status["pending_reindex"], "degraded": status["serving_degraded"]}
    from ..core.indexer import get_shared_index_status
    return await to_thread.run_sync(get_shared_index_status, ctx.config, ctx.provider)


async def transaction(ctx, name, args):
    runtime = ctx.runtime
    from ..shared_mutations import mutate, outstanding, needs_recovery
    writes = not ctx.single_vault and RULES[name].execution.transaction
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


async def execute(ctx, name, args, handler, uri=None):
    runtime = ctx.runtime
    execution = RULES[name].execution
    # Unfiltered local reindex owns a separate lock, keeping ordinary reads available.
    if execution.worker == "index" and ctx.unfiltered_local:
        return await handler(ctx, name, args)
    if execution.worker == "read":
        def read():
            with ctx.guard():
                ctx.ensure_available()
                result = handler(ctx, name, args, uri)
                ctx.ensure_available()
                return result

        token = cursor_root.set(ctx.binding if ctx.unfiltered_local else "")
        try:
            return await runtime.io(read)
        finally:
            cursor_root.reset(token)

    def run():
        ctx.ensure_available()
        with ctx.guard(write=execution.write_lock, transaction=execution.transaction):
            result = asyncio.run(handler(ctx, name, args))
        if not execution.check_activation or args.get("dry_run"):
            ctx.ensure_available()
        return result

    return await runtime.io(run)


HANDLERS = {
    "list_vaults": lambda gateway: gateway.inventory(),
    "search": search,
    "list_files": lambda ctx, name, args, uri: list_files(ctx, args),
    "get_tags": lambda ctx, name, args, uri: get_tags(ctx, args, uri),
    **dict.fromkeys(("get_outlinks", "get_backlinks", "get_graph_neighbors", "find_broken_links", "find_orphans"),
                    lambda ctx, name, args, uri: query_graph(ctx, name, args)),
    **dict.fromkeys(READERS, note_page),
    "read_canvas": read_canvas,
    "view_image": lambda ctx, name, args, uri: view_image(ctx, **args),
    "create_image": lambda ctx, name, args: create_image(ctx, **args),
    "vault_index_status": index_tool,
    "vault_reindex": index_tool,
    **dict.fromkeys(SPLITS | {"move_note"}, transaction),
    **dict.fromkeys(("create_daily_note", "create_note", "append_to_note", "prepend_to_note", "edit_note",
                     "patch_note", "update_frontmatter", "delete_note", "create_canvas", "add_canvas_node",
                     "update_canvas_node", "remove_canvas_nodes", "add_canvas_edge", "update_canvas_edge",
                     "remove_canvas_edges"), write_file),
}
