"""Bounded MCP surface for live note reads, lookup, edits and split operations."""

import inspect
from contextvars import ContextVar
from urllib.parse import quote
from functools import partial, wraps

from anyio import to_thread
from fastmcp.server.middleware import Middleware
from fastmcp.tools import ToolResult
from fastmcp.resources import ResourceContent, ResourceResult
from mcp import types
from mcp.shared.exceptions import MCPError
from pydantic import ConfigDict, StrictBool, StrictInt, ValidationError, create_model
from pydantic.json_schema import SkipJsonSchema

from .core.note_source import (
    FORMAT, MAX_ARGUMENT_BYTES, MIN_RESPONSE, EditError, json_text, server_meta, wire_result, wire_size,
)
from .tools.read import read_page
from .core.note_navigation import find_in_note as lookup
from .tools.edit import edit_note as edit, patch_note as apply_patch

# The server uses None internally for omitted arguments. Null is not a selector.
_OptionalText = str | SkipJsonSchema[None]
_OptionalInt = StrictInt | SkipJsonSchema[None]


def _result(data, budget, mixed=False):
    if isinstance(data, str):
        return ToolResult(content=data)
    marker = data["kind"] if mixed else None
    if data["kind"] == "error" and wire_size(json_text(data), marker) > budget:
        if data.get("candidates"):
            data = dict(data, candidates=[
                {k: v for k, v in candidate.items() if k in ("line", "section_id")}
                for candidate in data["candidates"]
            ])
        if wire_size(json_text(data), marker) > budget:
            data = {key: data[key] for key in ("kind", "code", "message", "hunk") if key in data}
    if wire_size(json_text(data), marker) > budget:
        data = dict(kind="error", code="LIMIT_EXCEEDED", message="Result too large. Narrow the request.")
    return ToolResult(content=json_text(data), is_error=data["kind"] == "error",
                      meta={FORMAT: data["kind"]} if mixed else None)


class NoteArguments(Middleware):
    """Check raw input before FastMCP can coerce or log invalid arguments."""

    def __init__(self, budget):
        self.budget = budget
        self.schemas = {}
        self.mixed = set()

    def add(self, name, fn):
        if fn.__name__ in ("get_note", "get_daily_note"):
            self.mixed.add(name)
        fields = {
            key: (p.annotation, ... if p.default is p.empty else p.default)
            for key, p in inspect.signature(fn).parameters.items()
        }
        self.schemas[name] = create_model(fn.__name__, __config__=ConfigDict(extra="forbid", strict=True), **fields)

    def validate(self, name, args):
        if any(value is None and key not in ("date", "tags", "folder") for key, value in args.items()):
            raise EditError("INVALID_ARGUMENT", "Omit unused arguments instead of sending null.")
        self.schemas[name].model_validate(args)

    async def on_call_tool(self, context, call_next):
        if context.message.name not in self.schemas:
            return await call_next(context)
        try:
            args = context.message.arguments or {}
            self.validate(context.message.name, args)
            # A preview must be replayable with the returned source revision.
            size = 71 if args.get("dry_run") and "expected_revision" not in args else 0
            for value in args.values():
                if isinstance(value, str):
                    if "\0" in value:
                        raise EditError("INVALID_ARGUMENT", "NUL is not allowed.")
                    size += len(value.encode()) if len(value) <= MAX_ARGUMENT_BYTES else MAX_ARGUMENT_BYTES + 1
                    if size > MAX_ARGUMENT_BYTES:
                        raise EditError("LIMIT_EXCEEDED", "Text arguments exceed 8 MiB.")
        except ValidationError as exc:
            error = exc.errors(include_input=False, include_url=False)[0]
            field = error["loc"][0] if error["loc"] else None
            message = "Check argument names, types and UTF-8."
            if field in self.schemas[context.message.name].model_fields:
                message = f"{field}: {error['msg']}"
            return _result(dict(kind="error", code="INVALID_ARGUMENT", message=message),
                           self.budget, context.message.name in self.mixed)
        except UnicodeError:
            return _result(dict(kind="error", code="INVALID_ARGUMENT", message="Check argument names, types and UTF-8."), self.budget, context.message.name in self.mixed)
        except EditError as exc:
            return _result(dict(kind="error", code=exc.code, message=str(exc), **exc.extras), self.budget, context.message.name in self.mixed)
        return await call_next(context)


def _respond(fn, budget):
    mixed = fn.__name__ in ("get_note", "get_daily_note")
    @wraps(fn)
    async def run(**kwargs):
        try:
            return _result(await fn(**kwargs), budget, mixed)
        except EditError as exc:
            return _result(dict(kind="error", code=exc.code, message=str(exc), **exc.extras), budget, mixed)

    return run


def register_notes(mcp, register, config, limits, names, navigation_only):
    vault_path = config.vault_path
    writing = config.enable_note_editing and not navigation_only
    if writing and mcp.strict_input_validation:
        raise ValueError("VAULT_ENABLE_NOTE_EDITING requires FASTMCP_STRICT_INPUT_VALIDATION=false")

    async def find_in_note(path: str, query: str, context_lines: StrictInt = 3,
                           case_sensitive: StrictBool = False, cursor: _OptionalText = None,
                           max_bytes: _OptionalInt = None):
        request = partial(lookup, vault_path, path, query, context_lines=context_lines,
                          case_sensitive=case_sensitive, cursor=cursor, max_bytes=max_bytes, limits=limits)
        return await to_thread.run_sync(request)

    async def edit_note(path: str, old_string: str, new_string: str, line: _OptionalInt = None,
                        replace_all: StrictBool = False, dry_run: StrictBool = False,
                        expected_revision: _OptionalText = None, section: _OptionalText = None,
                        section_id: _OptionalText = None):
        return await edit(vault_path, path, old_string, new_string, line=line,
                          replace_all=replace_all, dry_run=dry_run, expected_revision=expected_revision,
                          section=section, section_id=section_id, limits=limits)

    async def patch_note(path: str, patch: str, dry_run: StrictBool = False, expected_revision: _OptionalText = None):
        return await apply_patch(vault_path, path, patch, dry_run=dry_run,
                                 expected_revision=expected_revision, limits=limits)

    middleware = NoteArguments(limits.response)
    mcp.add_middleware(middleware)

    def expose(fn, description):
        name = register(fn.__name__, description, _respond(fn, limits.response), output_schema=None)
        if name is not None:
            middleware.add(name, fn)

    async def read(**kwargs):
        return await to_thread.run_sync(partial(read_page, vault_path, limits, names, **kwargs))

    async def get_note(path: str, cursor: _OptionalText = None, max_bytes: _OptionalInt = None,
                       start_byte: _OptionalInt = None, expected_revision: _OptionalText = None):
        return await read(path=path, cursor=cursor, max_bytes=max_bytes, start_byte=start_byte,
                          expected_revision=expected_revision)

    async def get_daily_note(date: str | None = None, cursor: _OptionalText = None,
                             max_bytes: _OptionalInt = None):
        return await read(mode="daily", date=date, cursor=cursor, max_bytes=max_bytes)

    async def get_note_outline(path: str, cursor: _OptionalText = None):
        return await read(mode="outline", path=path, cursor=cursor)

    async def get_note_section(path: str, section_id: str, expected_revision: _OptionalText = None,
                               include_descendants: StrictBool = False, cursor: _OptionalText = None,
                               max_bytes: _OptionalInt = None):
        return await read(mode="section", path=path, section_id=section_id,
                          expected_revision=expected_revision, include_descendants=include_descendants,
                          cursor=cursor, max_bytes=max_bytes)

    expose(get_note, "Read Markdown by vault-relative path or unique basename. Basename fallback, large notes or "
           "explicit max_bytes return a note_page with exact content, range and revision. "
           "If next_cursor is set, continue with path=resolved_path and cursor=next_cursor. "
           "To seek, supply start_byte and expected_revision. The read_tools field lists available readers.")
    expose(get_daily_note, "Read today's note or YYYY-MM-DD. Large notes return a note_page with date, "
           "resolved_path, revision, content and next_cursor. Repeat with cursor to continue.")
    expose(get_note_outline, "Page through note_outline sections, IDs and raw ranges. Use resolved_path, "
           "revision and section_id to read a section. Continue with cursor.")
    expose(get_note_section, "Read note_section content using the outline's resolved_path, section_id and "
           "expected_revision. Set include_descendants to inspect the full edit scope. Repeat path, "
           "section_id and include_descendants with cursor instead of expected_revision.")
    for fn, description in (
        (find_in_note, "Find literal text in one live Markdown note. Copy exact snippets, 1-based lines and "
                       "revision for editing. Repeat resolved_path as path and the same query and options with next_cursor as cursor. "
                       f"Use max_bytes from {MIN_RESPONSE} to {limits.response}."),
        (edit_note, "Replace one exact Markdown body passage at a vault-relative path. Repeat an anchor to insert, "
                    "use empty new_string to delete. Constrain by starting line or section (includes children). "
                    "section_id requires expected_revision. replace_all cannot use line. Preview with dry_run, "
                    "then pass source_revision as expected_revision. Read before retrying an uncertain write."),
        (patch_note, "Apply all context hunks to one note body. Start each with @@ on its own line. Prefix whole "
                     "lines with space to keep, - to remove or + to insert. Each hunk needs unique original lines. "
                     "No file headers or line numbers. Preview with dry_run and apply with expected_revision."),
    ):
        if writing or fn is find_in_note:
            expose(fn, description)

    if not navigation_only:
        _register_splits(expose, config)

    current_uri = ContextVar("resource_uri", default=None)
    _bound_sdk(mcp, middleware, current_uri)

    async def resource(uri, **kwargs):
        try:
            data = await read(uri=uri, **kwargs)
        except EditError as exc:
            data = dict(kind="error", code=exc.code, message=str(exc))
        if isinstance(data, str):
            return ResourceResult(data)
        return ResourceResult([ResourceContent(json_text(data), meta={FORMAT: data["kind"]})])

    @mcp.resource("obsidian://note/{path}")
    async def resource_note(path: str):
        """Read Markdown. Encode nested paths as one URI segment."""
        uri = current_uri.get() or "obsidian://note/" + quote(path, safe="")
        return await resource(uri, path=path)

    @mcp.resource("obsidian://daily")
    async def resource_daily():
        """Read today's daily note."""
        return await resource("obsidian://daily", mode="daily")

    return middleware


def _bound_sdk(mcp, middleware, current_uri, *, shared=False):
    """Bound converted results and capture resource URIs before FastMCP canonicalizes them."""
    server = mcp._mcp_server

    async def bound(ctx, call_next):
        if ctx.request_id is None or ctx.method not in ("tools/call", "resources/read"):
            return await call_next(ctx)
        params = ctx.params or {}
        meta = ({types.SERVER_INFO_META_KEY: server.server_info_stamp}
                if ctx.protocol_version in types.version.MODERN_PROTOCOL_VERSIONS else None)
        token = server_meta.set(meta)
        try:
            if ctx.method == "resources/read":
                return await read(ctx, call_next, params.get("uri"))
            result = await call_next(ctx)
            name = params.get("name")
            if (name in middleware.schemas and result.get("isError")
                    and len(json_text(result).encode()) > middleware.budget):
                error = dict(kind="error", code="INVALID_ARGUMENT", message="Check argument names and types.")
                return wire_result(json_text(error), "error" if name in middleware.mixed else None, is_error=True)
            return result
        finally:
            server_meta.reset(token)

    async def read(ctx, call_next, uri):
        if not isinstance(uri, str) or not (shared or uri.startswith("obsidian://note/") or uri == "obsidian://daily"):
            return await call_next(ctx)
        error = MCPError(code=-32602, message="Invalid or oversized note resource.")
        nested = uri.startswith("obsidian://note/") and "/" in uri.removeprefix("obsidian://note/")
        if shared:
            import re
            if not re.fullmatch(r"obsidian://(?:vault/[A-Za-z0-9_.-]+/)?(?:note/[^/?#]+|daily|tags)", uri):
                raise error
        if wire_size("", uri=uri) > middleware.budget or nested:
            raise error
        token = current_uri.set(uri)
        try:
            result = await call_next(ctx)
            if len(json_text(result).encode()) > middleware.budget:
                raise error
            return result
        except Exception:
            raise error from None
        finally:
            current_uri.reset(token)

    server.middleware.append(bound)


def _register_splits(expose, config):
    async def plan_note_split(path: str, max_bytes: _OptionalInt = None, cursor: _OptionalText = None):
        from .core.note_split import plan_note_split as plan
        return await to_thread.run_sync(plan, config, path, max_bytes, cursor)

    async def get_note_split_status(split_id: _OptionalText = None):
        from .tools.split import get_note_split_status as status
        return await to_thread.run_sync(status, config, split_id)

    async def apply_note_split(path: str, plan_id: str, expected_revision: str, max_bytes: _OptionalInt = None):
        from .tools.split import apply_note_split as apply
        return await apply(config, path, plan_id, expected_revision, max_bytes)

    async def undo_note_split(split_id: str):
        from .tools.split import undo_note_split as undo
        return await undo(config, split_id)

    async def finalize_note_split(split_id: str):
        from .tools.split import finalize_note_split as finalize
        return await finalize(config, split_id)

    expose(plan_note_split, "Preview a split into sibling Markdown files without writing. max_bytes targets child size. "
           "Inspect blockers, children and references. Repeat identical settings with cursor for more.")
    expose(get_note_split_status, "List pending split IDs and states. Supply split_id for the source path, child count and recovery advice.")
    if config.enable_note_split_apply and config.note_split_grammar == "basic-v1":
        expose(apply_note_split, "Publish an explicitly reviewed split on a quiet vault. Repeat the plan "
               "settings with plan_id and expected_revision. Keep the split_id for undo or finalize.")
    expose(undo_note_split, "Restore a split's original note only when outputs and references are safe.")
    expose(finalize_note_split, "Permanently discard the retained split backup and ability to undo.")
