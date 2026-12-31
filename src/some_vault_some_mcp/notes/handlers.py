"""Note and daily resource reads and guarded note transformations."""
import json

from ..core.frontmatter import parse_frontmatter
from ..core.note_navigation import find_in_note
from .pages import page, parse_cursor
from ..core.note_source import EditError, revision, verify_revision
from ..core.paths import ensure_md_extension
from ..mcp.responses import wire_size
from . import daily, edit
from ..tools import write
from ..vault.runtime import logical_path
from ..vault.view import can_edit_path

READERS = {"get_note": "note", "get_note_outline": "outline", "get_note_section": "section",
           "get_daily_note": "daily", "find_in_note": "lookup"}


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


def daily_create_args(ctx, args):
    if args.get("content") is not None and args.get("template_path") is not None:
        raise EditError("INVALID_ARGUMENT", "Supply only one of content and template_path.")
    rel, formatted, _ = daily_target(ctx, args.get("date"))
    ctx.require(rel, "create")
    content = args.get("content") or ""
    if args.get("template_path") is not None:
        template = ensure_md_extension(logical_path(args["template_path"], local=ctx.unfiltered_local))
        content = ctx.read(template).decode().replace("{{date}}", formatted)
    return dict(path=rel, content=content)


def _properties(value):
    parsed = json.loads(value)
    if not isinstance(parsed, dict):
        raise ValueError("INVALID_ARGUMENT")
    return parsed


async def write_note(ctx, name, args, input_path, before, result):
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
    if name == "create_note":
        if args.get("frontmatter") is not None:
            args["frontmatter"] = _properties(args["frontmatter"])
        await write.create_note(ctx.root, **args, blocked_suffixes=ctx.config.blocked_path_suffixes)
    elif name == "update_frontmatter":
        await write.update_note_frontmatter(ctx.root, input_path, _properties(args["properties"]))
    elif name in ("append_to_note", "prepend_to_note"):
        await getattr(write, name)(ctx.root, **args)
    else:
        raise ValueError("NOT_FOUND")
    return result
