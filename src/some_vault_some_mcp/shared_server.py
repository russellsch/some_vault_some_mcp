"""One immutable MCP surface per principal over a shared set of vault runtimes."""
from __future__ import annotations

import inspect
import logging
import secrets
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import replace
from urllib.parse import quote

from fastmcp import FastMCP
from fastmcp.resources import ResourceResult
from fastmcp.tools import ToolResult

from .config import apply_override
from .core.note_source import EditError, json_text, response_overhead, wire_size
from .editing_tools import NoteArguments, _bound_sdk, _OptionalText
from .server import build_server
from .shared_policy import _REQUIREMENTS
from .shared_tools import SPLITS, execute
from .shared_view import View

log = logging.getLogger(__name__)


class Gateway:
    def __init__(self, service, identity, names):
        self.service, self.policy, self.identity = service, service.policy, identity
        if identity not in self.policy.identities:
            raise ValueError("Unknown shared identity")
        self.budget = service.config.max_read_response_bytes
        self.views = {v: View(runtime, identity, names) for v, runtime in service.runtimes.items()
                      if self.policy.accessible(identity, v)}
        self.names = names
        self.on_activation = None
        self.cursors = OrderedDict()
        self.partial = any(self.policy.eligibility(identity, v) is None for v in self.policy.vaults)

    def save(self, scope, value):
        token = secrets.token_urlsafe(16)
        self.cursors[token] = (scope, value)
        if len(self.cursors) > 4096:
            self.cursors.popitem(last=False)
        return token

    def restore(self, scope, token):
        if token not in self.cursors or self.cursors[token][0] != scope:
            raise ValueError("INVALID_CURSOR")
        return self.cursors[token][1]

    async def connect(self, view):
        await view.runtime.reconnect()
        if view.pending_daily and view.runtime.ready:
            for key in ("get_daily_note", "create_daily_note"):
                if key in self.names and await view.runtime.io(view.permits, key):
                    view.names[key] = self.names[key]
            view.pending_daily = False
            if self.on_activation:
                self.on_activation()

    async def inventory(self, cursor):
        try:
            default = self.policy.resolve(self.identity, None)
        except ValueError:
            default = None
        result = {"vaults": [], "partial": self.partial, "next_cursor": None}
        if default is None and (self.policy.identities[self.identity].default_vault or self.policy.default_vault):
            result["default_unavailable"] = True
        ids = sorted(self.views)
        first = self.restore(("inventory", tuple(ids)), cursor) if cursor is not None else 0
        for i in range(first, len(ids)):
            v = ids[i]
            view = self.views[v]
            await self.connect(view)
            enabled = {feature for key in view.names if key in _REQUIREMENTS
                       if (feature := _REQUIREMENTS[key][0])}
            available = await view.runtime.io(view.runtime.valid)
            entry = dict(vault=v, default=default == v, available=available)
            if "search" in view.names or "vault_index_status" in view.names:
                ranked = view.features["semantic_search"]
                entry["search"] = ("offline" if not available else "exact_only" if not ranked
                                   else "ready" if view.gate.is_ready else
                                   "unavailable" if view.gate.error else "indexing")
                if ranked and "search" in view.names:
                    enabled.add("semantic_search")
            if "search" not in view.names:
                enabled.discard("semantic_search")
            entry["features"] = sorted(enabled)
            result["vaults"].append(entry)
            result["next_cursor"] = "x" * 22 if i + 1 < len(ids) else None
            if wire_size(json_text(result)) > self.budget:
                result["vaults"].pop()
                if not result["vaults"]:
                    raise ValueError("LIMIT_EXCEEDED")
                result["next_cursor"] = self.save(("inventory", tuple(ids)), i)
                break
        return result

    async def run(self, name, params, uri=None):
        args = params.copy()
        if name == "list_vaults":
            return await self.inventory(args.get("cursor"))
        vault = args.pop("vault", None)
        if vault == "*" and name == "search":
            from .shared_search import search
            contexts = [v for v in self.views.values() if "search" in v.names]
            if not contexts:
                raise ValueError("VAULT_NOT_AVAILABLE")
            for view in contexts:
                await self.connect(view)
            folder = (args.get("folder") or "").strip("/")
            uncertain = any(self.policy.read_eligibility(self.identity, v, folder) is None
                            for v in self.policy.vaults)
            return await search(contexts, args, wildcard=True, partial=uncertain)
        resolved = self.policy.resolve(self.identity, vault)
        ctx = self.views.get(resolved)
        if ctx is None:
            raise ValueError("NOT_FOUND")
        await self.connect(ctx)
        if name not in ctx.names or not await ctx.runtime.io(ctx.permits, name):
            raise ValueError("NOT_FOUND")
        if name == "search":
            from .shared_search import search
            return await search([ctx], args, wildcard=False)
        scope = (name, resolved)
        if args.get("cursor") is not None:
            args["cursor"] = self.restore(scope, args["cursor"])
        if name in SPLITS or name == "move_note":
            # These tools preflight their own wire budgets, including recovery receipts.
            from copy import copy
            ctx = copy(ctx)
            ctx.budget -= ctx.overhead
            if ctx.budget < 128:
                raise ValueError("LIMIT_EXCEEDED")
            data = await execute(ctx, name, args, uri)
        else:
            token = response_overhead.set(ctx.overhead)
            try:
                data = await execute(ctx, name, args, uri)
            finally:
                response_overhead.reset(token)
        if data.get("next_cursor"):
            data["next_cursor"] = self.save(scope, data["next_cursor"])
        return dict(data, vault=resolved)

    async def result(self, name, args, uri=None):
        try:
            data = await self.run(name, args, uri)
            if wire_size(json_text(data), uri=uri) > self.budget:
                raise ValueError("LIMIT_EXCEEDED")
            return data
        except EditError as exc:
            code = exc.code
        except ValueError as exc:
            code = str(exc)
            if code not in {"VAULT_NOT_AVAILABLE", "VAULT_REQUIRED", "NOT_FOUND", "INVALID_CURSOR",
                            "STALE_REVISION", "LIMIT_EXCEEDED", "INDEX_BUSY", "INDEX_UNAVAILABLE",
                            "INVALID_ARGUMENT", "PERMANENT_REQUIRED"}:
                code = "INVALID_ARGUMENT"
        except (OSError, KeyError, UnicodeError):
            code = "NOT_FOUND"
        except Exception:
            log.exception("Shared operation failed: %s", name)
            code = "OPERATION_FAILED"
        return {"kind": "error", "code": code, "message": {
            "VAULT_REQUIRED": "Specify an accessible vault.",
            "VAULT_NOT_AVAILABLE": "Vault unavailable. Choose an explicit vault.",
            "NOT_FOUND": "Not found or unavailable.",
            "INVALID_CURSOR": "Restart without a cursor.",
            "MOVE_RECOVERY_REQUIRED": "Check recovery with the operator before retrying.",
            "PERMANENT_REQUIRED": "Permanent deletion requires permanent=true.",
        }.get(code, "Request could not be completed.")}


def build_shared_server(service, identity):
    # Reuse signatures and annotations without ever mounting the unfiltered handlers.
    config = replace(service.config, tool_overrides=service.policy.tool_overrides,
                     disabled_tools=service.policy.disabled_tools, enable_note_editing=True,
                     enable_note_split_apply=True, note_split_grammar="basic-v1")
    catalog = {}
    build_server(config, None, navigation_only=service.navigation_only, catalog=catalog)

    def list_vaults(cursor: _OptionalText = None):
        pass

    if "list_vaults" not in config.disabled_tools:
        alias, desc = apply_override("list_vaults", "List accessible vaults, availability and defaults.",
                                     config.tool_overrides)
        catalog["list_vaults"] = (alias, desc, {"readOnlyHint": True}, list_vaults)
    gateway = Gateway(service, identity, {k: row[0] for k, row in catalog.items()})
    server = FastMCP("some-vault-some-mcp")
    middleware = NoteArguments(gateway.budget)
    server.add_middleware(middleware)
    current_uri = ContextVar("shared_resource", default=None)
    _bound_sdk(server, middleware, current_uri, shared=True)

    def register(key, alias, description, annotations, original):
        async def call(**params):
            data = await gateway.result(key, params)
            return ToolResult(content=json_text(data), is_error=data.get("kind") == "error")

        signature = inspect.signature(original, eval_str=True)
        fields = list(signature.parameters.values())
        if key != "list_vaults":
            fields.append(inspect.Parameter("vault", inspect.Parameter.KEYWORD_ONLY,
                                            default=None, annotation=_OptionalText))
            description += " Omit vault for the default."
            if key == "search":
                description += " Use vault='*' for all readable vaults."
        call.__name__ = key
        call.__signature__ = signature.replace(parameters=fields, return_annotation=inspect.Signature.empty)
        call.__annotations__ = {p.name: p.annotation for p in fields}
        middleware.add(alias, call)
        server.tool(name=alias, description=description, annotations=annotations, output_schema=None)(call)

    def resource(kind, key, qualified):
        template = "obsidian://" + ("vault/{vault}/" if qualified else "") + kind
        if kind == "note":
            template += "/{path}"

        async def read(**params):
            uri = current_uri.get() or template.format(**{k: quote(v, safe="") for k, v in params.items()})
            data = await gateway.result(key, params, uri)
            if data.get("kind") == "error":
                raise ValueError("Resource unavailable")
            return ResourceResult(json_text(data))

        read.__name__ = ("vault_" if qualified else "default_") + kind
        keys = [k for k in ("vault", "path") if "{" + k + "}" in template]
        read.__signature__ = inspect.Signature([inspect.Parameter(k, inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                                 annotation=str) for k in keys])
        read.__annotations__ = {k: str for k in keys}
        server.resource(template, mime_type="text/plain")(read)

    installed = set()

    def publish():
        for key, row in catalog.items():
            if key in installed:
                continue
            if key == "list_vaults" or any(key in view.names for view in gateway.views.values()):
                register(key, *row)
                installed.add(key)
        try:
            default = gateway.views[service.policy.resolve(identity, None)]
        except (KeyError, ValueError):
            default = None
        for kind, key in (("note", "get_note"), ("daily", "get_daily_note"), ("tags", "get_tags")):
            if key not in installed:
                continue
            for qualified in (True, False):
                if not qualified and (default is None or key not in default.names):
                    continue
                if (kind, qualified) not in installed:
                    resource(kind, key, qualified)
                    installed.add((kind, qualified))

    gateway.on_activation = publish
    publish()
    return server
