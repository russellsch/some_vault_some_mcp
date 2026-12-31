"""Shared preflight and publication guards for note and canvas writes."""

import os
from pathlib import Path

from ..canvas.handlers import write_canvas
from ..core.atomic_write import write_guard, write_root
from ..core.note_source import EditError
from ..core.paths import check_blocked_suffixes, ensure_canvas_extension, ensure_md_extension
from ..mcp.responses import json_text, wire_size
from ..notes.handlers import daily_create_args, write_note
from .runtime import logical_path


async def write_file(ctx, name, args, *, retry_from=None):
    if name == "create_daily_note":
        name, args = "create_note", daily_create_args(ctx, args)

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
        if deleting:
            from ..shared_mutations import delete_shared
            await delete_shared(ctx, rel, (original, before), permanent)
            return result
        if is_canvas:
            return await write_canvas(ctx, name, args, result)
        return await write_note(ctx, name, args, input_path, before, result)
    except EditError as exc:
        # Only a pre-publication conflict is safe to replay. Recheck access and
        # the protected tags against the new bytes before appending once.
        if name != "append_to_note" or exc.code != "STALE_REVISION" or retry_from is not None or not before:
            raise
    finally:
        write_guard.reset(token)
        write_root.reset(root_token)
    return await write_file(ctx, name, args, retry_from=before)
