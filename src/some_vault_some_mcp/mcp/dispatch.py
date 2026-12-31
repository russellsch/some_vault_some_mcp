"""Authorized adapters for the existing tool schemas."""
import asyncio

from anyio import to_thread

from ..canvas.handlers import read_canvas
from ..core.note_source import EditError
from ..core.storage_identity import cursor_root
from ..discovery.files import list_files
from ..discovery.graph import query_graph
from ..discovery.tags import get_tags
from ..images.handlers import create_image, view_image
from ..notes.handlers import READERS, note_page
from ..shared_search import search
from ..vault.publication import write_file
from .rules import RULES

SPLITS = {"plan_note_split", "apply_note_split", "get_note_split_status", "undo_note_split", "finalize_note_split"}


def _reindex_local(ctx, path):
    from ..core.indexer import has_compatible_index
    from ..vault.paths import AmbiguousNoteError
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
                              verify_root=cfg.active.lock.verify if cfg.active.lock else None)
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
    from ..transactions.handlers import mutate
    from ..transactions.recovery import outstanding, needs_recovery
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
