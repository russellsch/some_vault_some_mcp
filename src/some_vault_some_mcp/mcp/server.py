"""One immutable MCP surface per principal over a shared set of vault runtimes."""
from __future__ import annotations

import asyncio
import inspect
import logging
import secrets
from collections import OrderedDict
from contextvars import ContextVar
from copy import copy
from dataclasses import replace
from urllib.parse import quote

from fastmcp import FastMCP
from fastmcp.server.middleware import Middleware
from fastmcp.resources import ResourceContent, ResourceResult
from fastmcp.tools import ToolResult

from ..core.note_source import EditError
from .responses import FORMAT, json_text, response_overhead, wire_size
from .arguments import NoteArguments, _bound_sdk, _OptionalText
from .catalog import tool_catalog
from ..vault.paths import AmbiguousNoteError
from ..images.handlers import ImageResult
from .rules import RULES
from .dispatch import HANDLERS, execute
from ..vault.view import VaultView

log = logging.getLogger(__name__)
_MIXED_READERS = {"get_note", "get_daily_note"}


class Gateway:
    def __init__(self, service, identity, names, catalog=None):
        self.service, self.policy, self.identity = service, service.policy, identity
        self.single_vault = self.policy is None
        if not self.single_vault and identity not in self.policy.identities:
            raise ValueError("Unknown shared identity")
        self.budget = service.config.max_read_response_bytes
        self.names = names
        self.on_activation = None
        self.cursors = OrderedDict()
        self._snapshot = None
        self._refresh_views()
        self.initial = {v: r.activation for v, r in service.runtimes.items()}
        self.catalog = catalog or {}
        self.session_roots = ContextVar("session_roots", default=self.initial)

    def _refresh_views(self):
        runtimes = self.service.runtimes
        snapshot = tuple((v, r.activation, r.ready) for v, r in runtimes.items())
        if self._snapshot == snapshot:
            return
        self.views = {v: VaultView(r, self.identity, self.names) for v, r in runtimes.items()
                      if self.single_vault or self.policy.accessible(self.identity, v)}
        self.partial = not self.single_vault and any(self.policy.eligibility(self.identity, v) is None for v in runtimes)
        self._snapshot = snapshot
        if self.on_activation:
            self.on_activation()

    async def refresh(self, *, discovery=False, vault=None):
        if self.single_vault:
            return
        async def check(runtime):
            if not runtime.ready and vault in (None, "*", runtime.vault):
                await runtime.reconnect()
            elif discovery and runtime.lock:
                # Clients can rediscover tools before unrelated calls. Avoid
                # queueing discovery behind a blocked vault worker.
                try:
                    await asyncio.to_thread(runtime.check_discovery)
                except (OSError, ValueError):
                    await runtime.io(runtime.valid)
        await asyncio.gather(*(check(runtime) for runtime in self.service.runtimes.values()))
        self._refresh_views()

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

    async def inventory(self):
        await self.refresh()
        try:
            default = self.policy.resolve(self.identity, None)
        except ValueError:
            default = None
        result = {"vaults": [], "partial": self.partial}
        if default is None and (self.policy.identities[self.identity].default_vault or self.policy.default_vault):
            result["default_unavailable"] = True
        for v, view in sorted(self.views.items()):
            enabled = {feature for key in view.names if (feature := RULES[key].feature)}
            kinds = await view.runtime.io(view.discovery_kinds)
            if "canvas" in kinds:
                enabled.add("canvas")
            if "image" in kinds:
                enabled.add("images")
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
        return result

    def response_budget(self, name, args, uri):
        if (not self.single_vault and name == "get_note" and uri is None
                and (args.get("max_bytes") is not None or args.get("cursor") is not None)):
            limit = self.policy.identities[self.identity].max_note_page_bytes
            return max(self.budget, limit or self.budget)
        return self.budget

    async def run(self, name, params, uri=None, *, budget=None):
        if name not in RULES:
            raise ValueError("NOT_FOUND")
        spec = self.catalog.get(name)
        handler = spec.handler if spec else HANDLERS[name]
        execution = RULES[name].execution
        if execution.worker == "gateway":
            return await handler(self)
        args = params.copy()
        vault = args.pop("vault", None)
        started = {v: r.activation for v, r in self.service.runtimes.items()}
        await self.refresh(vault=vault)
        if not self.single_vault and vault == "*" and execution.worker == "search":
            contexts = [v for v in self.views.values() if "search" in v.names]
            if not contexts:
                raise ValueError("VAULT_NOT_AVAILABLE")
            folder = (args.get("folder") or "").strip("/")
            uncertain = any(self.policy.read_eligibility(self.identity, v, folder) is None
                            for v in self.policy.vaults)
            return await handler(contexts, args, wildcard=True, partial=uncertain)
        resolved = "local" if self.single_vault else self.policy.resolve(self.identity, vault)
        ctx = self.views.get(resolved)
        if ctx is None:
            raise ValueError("NOT_FOUND")
        if execution.check_activation and not args.get("dry_run"):
            bound = self.session_roots.get()
            if started[resolved] != ctx.activation or bound.get(resolved) != ctx.activation:
                raise ValueError("VAULT_NOT_AVAILABLE")
        single_vault_resource = self.single_vault and uri and name in {"get_note", "get_daily_note", "get_tags"}
        if (name not in ctx.names and not single_vault_resource) or not await ctx.runtime.io(ctx.permits, name):
            raise ValueError("NOT_FOUND")
        if execution.worker == "search":
            with ctx.guard():
                return await handler([ctx], args, wildcard=False)
        fallback = single_vault_resource and name == "get_daily_note" and name not in ctx.names
        scope = ("get_note" if fallback else name, resolved, ctx.activation)
        # Plain single-vault cursors are stateless and survive restarts.
        opaque = not ctx.unfiltered_local
        if opaque and args.get("cursor") is not None:
            args["cursor"] = self.restore(scope, args["cursor"])
        if execution.preflight:
            # These tools preflight their own wire budgets, including recovery receipts.
            ctx = copy(ctx)
            ctx.budget -= ctx.overhead
            if ctx.budget < 128:
                raise ValueError("LIMIT_EXCEEDED")
            data = await execute(ctx, name, args, handler, uri)
        else:
            if budget is None:
                budget = self.response_budget(name, args, uri)
            if budget > ctx.budget:
                ctx = copy(ctx)
                ctx.limits = replace(ctx.limits, response=budget)
            token = response_overhead.set(ctx.overhead)
            try:
                data = await execute(ctx, name, args, handler, uri)
            finally:
                response_overhead.reset(token)
        await ctx.runtime.io(ctx.ensure_available)
        if isinstance(data, (str, ImageResult)):
            return data
        if opaque and data.get("next_cursor"):
            data["next_cursor"] = self.save(scope, data["next_cursor"])
        return data if self.single_vault else dict(data, vault=resolved)

    async def result(self, name, args, uri=None):
        try:
            budget = self.response_budget(name, args, uri)
            data = await self.run(name, args, uri, budget=budget)
            if isinstance(data, ImageResult):
                return data
            marker = data["kind"] if uri and self.single_vault and name in _MIXED_READERS and isinstance(data, dict) else None
            if isinstance(data, dict) and data.get("kind") == "error":
                return self.error(data, marker, uri)
            if wire_size(data if isinstance(data, str) else json_text(data), marker, uri) > budget:
                raise ValueError("LIMIT_EXCEEDED")
            return data
        except AmbiguousNoteError as exc:
            if self.single_vault:
                return self.error(dict(kind="error", code="AMBIGUOUS_PATH", message=str(exc)))
            code = "AMBIGUOUS_PATH"
        except EditError as exc:
            if self.single_vault and not self.service.config.excluded_tags:
                return self.error(dict(kind="error", code=exc.code, message=str(exc), **exc.extras))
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


    def error(self, data, marker=None, uri=None):
        def fits():
            return wire_size(json_text(data), marker, uri) <= self.budget

        if not fits() and data.get("candidates"):
            data = dict(data, candidates=[
                {k: v for k, v in item.items() if k in ("line", "section_id")}
                for item in data["candidates"]
            ])
        if not fits():
            data = {key: data[key] for key in ("kind", "code", "message", "hunk") if key in data}
        if not fits():
            data = dict(kind="error", code="LIMIT_EXCEEDED", message="Result too large. Narrow the request.")
        return data


def build_single_server(config, provider, gate, navigation_only):
    """Bind the single-vault tool catalog to one local runtime."""
    from pathlib import Path
    from types import SimpleNamespace
    from ..server import IndexGate
    from ..vault.runtime import Runtime
    from ..tools.split import recover_note_splits

    active = replace(config.active)
    config = replace(config, vault_path=str(Path(config.vault_path).resolve()),
                     protected_tags=config.excluded_tags)
    config.active = active
    if not navigation_only:
        if config.excluded_tags:
            config.db_path = config.private_index_path()
        if config.active.lock is None:
            recover_note_splits(config)
    runtime = Runtime(None, "local", config, provider, navigation_only)
    runtime.ready = True
    runtime.gate = gate or IndexGate()
    if gate is None and (provider is not None or not config.excluded_tags):
        runtime.gate.set_ready()
    service = SimpleNamespace(policy=None, config=config, navigation_only=navigation_only, runtimes={"local": runtime})
    server = build_shared_server(service, "local")
    server._local_runtime = runtime
    return server


def build_shared_server(service, identity):
    single_vault = service.policy is None
    config = service.config if single_vault else replace(service.config, tool_overrides=service.policy.tool_overrides,
                     disabled_tools=service.policy.disabled_tools, enable_note_editing=True, enable_images=True,
                     enable_note_split_apply=True, note_split_grammar="basic-v1")
    catalog = tool_catalog(config, service.navigation_only, shared=not single_vault)
    gateway = Gateway(service, identity, {k: spec.alias for k, spec in catalog.items()}, catalog)
    server = FastMCP("some-vault-some-mcp")
    if config.enable_note_editing and not service.navigation_only and server.strict_input_validation:
        raise ValueError("VAULT_ENABLE_NOTE_EDITING requires FASTMCP_STRICT_INPUT_VALIDATION=false")
    middleware = NoteArguments(gateway.budget, single_vault=single_vault)
    server.add_middleware(middleware)
    current_uri = ContextVar("shared_resource", default=None)
    _bound_sdk(server, middleware, current_uri, shared=not single_vault)

    def register(key, spec):
        alias, description, original = spec.alias, spec.description, spec.signature
        annotations = {"readOnlyHint": not spec.rule.execution.check_activation}
        if key != "list_vaults":
            annotations.update(destructiveHint=spec.destructive, idempotentHint=spec.idempotent)

        async def call(**params):
            data = await gateway.result(key, params)
            if isinstance(data, ImageResult):
                return data.to_tool_result()
            return ToolResult(content=json_text(data), is_error=data.get("kind") == "error")

        signature = inspect.signature(original, eval_str=True)
        fields = list(signature.parameters.values())
        if not single_vault and key != "list_vaults":
            fields.append(inspect.Parameter("vault", inspect.Parameter.KEYWORD_ONLY,
                                            default=None, annotation=_OptionalText))
            description += " Omit vault for the default."
            if key == "search":
                description += " Use vault='*' for all readable vaults."
            elif key == "delete_note":
                description += (" Requires read and delete_soft access to the note."
                                " Permanent deletion also requires delete_hard access.")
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
            if isinstance(data, str):
                return ResourceResult(data)
            if single_vault and key in _MIXED_READERS:
                return ResourceResult([ResourceContent(json_text(data), meta={FORMAT: data["kind"]})])
            if data.get("kind") == "error":
                raise ValueError("Resource unavailable")
            return ResourceResult(json_text(data))

        read.__name__ = ("vault_" if qualified else "default_") + kind
        keys = [k for k in ("vault", "path") if "{" + k + "}" in template]
        read.__signature__ = inspect.Signature([inspect.Parameter(k, inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                                 annotation=str) for k in keys])
        read.__annotations__ = {k: str for k in keys}
        server.resource(template, mime_type="text/plain")(read)
        return template

    installed = set()
    resources = {}

    class SessionRoots(Middleware):
        async def on_request(self, context, call_next):
            # MCP handshake connections retain state. Sessionless calls have no
            # previous connection to invalidate and still check the dispatch nonce.
            request = context.fastmcp_context.request_context
            connection = getattr(request.session, "_connection", None) if request else None
            active = {v: r.activation for v, r in service.runtimes.items()}
            roots = connection.state.setdefault("vault_activations", active) if connection else active
            token = gateway.session_roots.set(roots)
            try:
                return await call_next(context)
            finally:
                gateway.session_roots.reset(token)

    async def discover(request, call_next):
        # FastMCP also lists tools internally while dispatching a single call.
        if request.method in {"tools/list", "resources/list", "resources/templates/list"}:
            await gateway.refresh(discovery=True)
        return await call_next(request)

    server._mcp_server.middleware.append(discover)
    server.add_middleware(SessionRoots())

    def publish():
        visible = {"list_vaults"}.union(*(view.names for view in gateway.views.values()))
        for key in installed - visible:
            server.local_provider.remove_tool(catalog[key].alias)
            installed.remove(key)
        for key, row in catalog.items():
            if key in installed:
                continue
            if key in visible:
                register(key, row)
                installed.add(key)
        if single_vault:
            resource("note", "get_note", False)
            resource("daily", "get_daily_note", False)
            if not service.navigation_only:
                resource("tags", "get_tags", False)
            return
        try:
            default = gateway.views[service.policy.resolve(identity, None)]
        except (KeyError, ValueError):
            default = None
        for kind, key in (("note", "get_note"), ("daily", "get_daily_note"), ("tags", "get_tags")):
            for qualified in (True, False):
                item = (kind, qualified)
                enabled = key in installed and (qualified or default is not None and key in default.names)
                if enabled and item not in resources:
                    resources[item] = resource(kind, key, qualified)
                elif not enabled and item in resources:
                    uri = resources.pop(item)
                    if "{" in uri:
                        server.local_provider.remove_template(uri)
                    else:
                        server.local_provider.remove_resource(uri)

    gateway.on_activation = publish
    publish()
    return server
