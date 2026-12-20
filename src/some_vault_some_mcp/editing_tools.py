"""Opt-in MCP surface for live lookup and single-note changes."""

import inspect
from functools import partial, wraps

from anyio import to_thread
from fastmcp.server.middleware import Middleware
from fastmcp.tools import ToolResult
from pydantic import ConfigDict, StrictBool, StrictInt, ValidationError, create_model
from pydantic.json_schema import SkipJsonSchema

from .core.note_navigation import find_in_note as lookup
from .core.note_source import MAX_ARGUMENT_BYTES, MIN_RESPONSE, EditError, NoteLimits, fits, json_text
from .tools.edit import edit_note as edit, patch_note as apply_patch

# The server uses None internally for omitted arguments. Null is not a selector.
_OptionalText = str | SkipJsonSchema[None]
_OptionalInt = StrictInt | SkipJsonSchema[None]


def _result(data: dict, budget: int) -> ToolResult:
    if data["kind"] == "error" and not fits(data, budget):
        data = {key: data[key] for key in ("kind", "code", "message")}
    if not fits(data, budget):
        data = dict(kind="error", code="LIMIT_EXCEEDED", message="Result too large. Narrow the request.")
    return ToolResult(content=json_text(data), is_error=data["kind"] == "error")


class _EditArguments(Middleware):
    """Check raw input before FastMCP can coerce or log invalid arguments."""

    def __init__(self, budget):
        self.budget = budget
        self.schemas = {}

    def add(self, name, fn):
        fields = {
            key: (p.annotation, ... if p.default is p.empty else p.default)
            for key, p in inspect.signature(fn).parameters.items()
        }
        self.schemas[name] = create_model(fn.__name__, __config__=ConfigDict(extra="forbid", strict=True), **fields)

    async def on_call_tool(self, context, call_next):
        schema = self.schemas.get(context.message.name)
        if schema is None:
            return await call_next(context)
        try:
            args = context.message.arguments or {}
            if any(value is None for value in args.values()):
                raise EditError("INVALID_ARGUMENT", "Omit unused arguments instead of sending null.")
            schema.model_validate(args)
            size = 0
            for value in args.values():
                if isinstance(value, str):
                    if "\0" in value:
                        raise EditError("INVALID_ARGUMENT", "NUL is not allowed.")
                    size += len(value.encode()) if len(value) <= MAX_ARGUMENT_BYTES else MAX_ARGUMENT_BYTES + 1
                    if size > MAX_ARGUMENT_BYTES:
                        raise EditError("LIMIT_EXCEEDED", "Text arguments exceed 8 MiB.")
        except (ValidationError, UnicodeError):
            return _result(dict(kind="error", code="INVALID_ARGUMENT", message="Check argument names, types and UTF-8."), self.budget)
        except EditError as exc:
            return _result(dict(kind="error", code=exc.code, message=str(exc), **exc.extras), self.budget)
        return await call_next(context)


def _respond(fn, budget):
    @wraps(fn)
    async def run(**kwargs):
        try:
            return _result(await fn(**kwargs), budget)
        except EditError as exc:
            return _result(dict(kind="error", code=exc.code, message=str(exc), **exc.extras), budget)

    return run


def register_editing(mcp, register, config):
    vault_path = config.vault_path
    limits = NoteLimits(config.max_read_response_bytes, config.max_source_bytes)
    if mcp.strict_input_validation:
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

    middleware = _EditArguments(limits.response)
    for fn, description in (
        (find_in_note, "Find literal text in one live Markdown note. Copy exact snippets, 1-based lines and "
                       "revision for editing. Repeat the same query and options with next_cursor as cursor. "
                       f"Use max_bytes from {MIN_RESPONSE} to {limits.response}."),
        (edit_note, "Replace one exact Markdown body passage at a vault-relative path. Repeat an anchor to insert, "
                    "use empty new_string to delete. Constrain by starting line or section (includes children). "
                    "section_id requires expected_revision. replace_all cannot use line. Preview with dry_run, "
                    "then pass source_revision as expected_revision. Read before retrying an uncertain write."),
        (patch_note, "Apply all context hunks to one note body. Start each with @@ on its own line. Prefix whole "
                     "lines with space to keep, - to remove or + to insert. Each hunk needs unique original lines. "
                     "No file headers or line numbers. Preview with dry_run and apply with expected_revision."),
    ):
        name = register(fn.__name__, description, _respond(fn, limits.response), output_schema=None)
        if name is not None:
            middleware.add(name, fn)
    mcp.add_middleware(middleware)
