"""Bounded MCP surface for live note reads, lookup, edits and split operations."""

import inspect

from fastmcp.server.middleware import Middleware
from fastmcp.tools import ToolResult
from mcp import types
from mcp.shared.exceptions import MCPError
from pydantic import ConfigDict, StrictBool, StrictInt, ValidationError, create_model
from pydantic.json_schema import SkipJsonSchema

from ..core.note_source import MAX_ARGUMENT_BYTES, EditError
from .responses import MIN_RESPONSE, json_text, rpc_request_id, server_meta, wire_result, wire_size

# The server uses None internally for omitted arguments. Null is not a selector.
_OptionalText = str | SkipJsonSchema[None]
_OptionalInt = StrictInt | SkipJsonSchema[None]


def _result(data, budget):
    if wire_size(json_text(data)) > budget:
        data = dict(kind="error", code="LIMIT_EXCEEDED", message="Result too large. Narrow the request.")
    return ToolResult(content=json_text(data), is_error=True)


class NoteArguments(Middleware):
    """Check raw input before FastMCP can coerce or log invalid arguments."""

    def __init__(self, budget, *, single_vault):
        self.budget = budget
        self.single_vault = single_vault
        self.schemas = {}

    def add(self, name, fn):
        fields = {
            key: (p.annotation, ... if p.default is p.empty else p.default)
            for key, p in inspect.signature(fn).parameters.items()
        }
        self.schemas[name] = create_model(fn.__name__, __config__=ConfigDict(extra="forbid", strict=True), **fields)

    def validate(self, name, args):
        schema = self.schemas[name]
        schema.model_validate(args)
        if any(value is None and schema.model_fields[key].annotation in (_OptionalText, _OptionalInt)
               for key, value in args.items()):
            raise EditError("INVALID_ARGUMENT", "Omit unused arguments instead of sending null.")

    async def on_call_tool(self, context, call_next):
        if context.message.name not in self.schemas:
            return await call_next(context)
        try:
            args = context.message.arguments or {}
            if self.single_vault and "vault" in args:
                args = {key: value for key, value in args.items() if key != "vault"}
                context = context.copy(message=context.message.model_copy(update={"arguments": args}))
            self.validate(context.message.name, args)
            # A preview must be replayable with the returned source revision.
            size = 25 if args.get("dry_run") and "expected_revision" not in args else 0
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
                           self.budget)
        except UnicodeError:
            return _result(dict(kind="error", code="INVALID_ARGUMENT", message="Check argument names, types and UTF-8."), self.budget)
        except EditError as exc:
            return _result(dict(kind="error", code=exc.code, message=str(exc), **exc.extras), self.budget)
        return await call_next(context)


def register_notes(register, config, limits, navigation_only, *, get_note_name: str | None = "get_note"):
    writing = config.enable_note_editing and not navigation_only

    def expose(fn, description):
        register(fn.__name__, description, fn)

    def find_in_note(path: str, query: str, context_lines: StrictInt = 3,
                           case_sensitive: StrictBool = False, cursor: _OptionalText = None,
                           max_bytes: _OptionalInt = None):
        ...

    def edit_note(path: str, old_string: str, new_string: str, line: _OptionalInt = None,
                        replace_all: StrictBool = False, dry_run: StrictBool = False,
                        expected_revision: _OptionalText = None, section: _OptionalText = None,
                        section_id: _OptionalText = None):
        ...

    def patch_note(path: str, patch: str, dry_run: StrictBool = False, expected_revision: _OptionalText = None):
        ...

    def get_note(path: str, cursor: _OptionalText = None, max_bytes: _OptionalInt = None,
                       start_byte: _OptionalInt = None, expected_revision: _OptionalText = None):
        ...

    def get_daily_note(date: str | None = None, cursor: _OptionalText = None,
                             max_bytes: _OptionalInt = None):
        ...

    def get_note_outline(path: str, cursor: _OptionalText = None):
        ...

    def get_note_section(path: str, section_id: str, expected_revision: _OptionalText = None,
                               include_descendants: StrictBool = False, cursor: _OptionalText = None,
                               max_bytes: _OptionalInt = None):
        ...

    expose(get_note, "Read Markdown. If next_cursor is present, continue with path=resolved_path and cursor=next_cursor. "
           "For a jump, supply start_byte and expected_revision together.")
    daily_desc = "Read today's note or YYYY-MM-DD. Continue with the returned cursor."
    if get_note_name:
        daily_desc += f" For a direct jump, use {get_note_name} on the resolved path."
    expose(get_daily_note, daily_desc)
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


def _bound_sdk(mcp, middleware, current_uri, *, shared=False):
    """Bound converted results and capture resource URIs before FastMCP canonicalizes them."""
    server = mcp._mcp_server

    async def bound(ctx, call_next):
        if ctx.request_id is None or ctx.method not in ("tools/call", "resources/read"):
            return await call_next(ctx)
        params = ctx.params or {}
        meta = ({types.SERVER_INFO_META_KEY: server.server_info_stamp}
                if ctx.protocol_version in types.version.MODERN_PROTOCOL_VERSIONS else None)
        id_token = rpc_request_id.set(ctx.request_id)
        token = server_meta.set(meta)
        try:
            if ctx.method == "resources/read":
                return await read(ctx, call_next, params.get("uri"))
            result = await call_next(ctx)
            name = params.get("name")
            if (name in middleware.schemas and result.get("isError")
                    and len(json_text(result).encode()) > middleware.budget):
                error = dict(kind="error", code="INVALID_ARGUMENT", message="Check argument names and types.")
                return wire_result(json_text(error), is_error=True)
            return result
        finally:
            server_meta.reset(token)
            rpc_request_id.reset(id_token)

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
    def plan_note_split(path: str, max_bytes: _OptionalInt = None, cursor: _OptionalText = None):
        ...

    def get_note_split_status(split_id: _OptionalText = None):
        ...

    def apply_note_split(path: str, plan_id: str, expected_revision: str, max_bytes: _OptionalInt = None):
        ...

    def undo_note_split(split_id: str):
        ...

    def finalize_note_split(split_id: str):
        ...

    expose(plan_note_split, "Preview a split into sibling Markdown files without writing. max_bytes targets child size. "
           "Inspect blockers, children and references. Repeat identical settings with cursor for more.")
    expose(get_note_split_status, "List pending split IDs and states. Supply split_id for the source path, child count and recovery advice.")
    if config.enable_note_split_apply and config.note_split_grammar == "basic-v1":
        expose(apply_note_split, "Publish an explicitly reviewed split on a quiet vault. Repeat the plan "
               "settings with plan_id and expected_revision. Keep the split_id for undo or finalize.")
    expose(undo_note_split, "Restore a split's original note only when outputs and references are safe.")
    expose(finalize_note_split, "Permanently discard the retained split backup and ability to undo.")
