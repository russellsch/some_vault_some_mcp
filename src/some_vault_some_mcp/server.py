"""FastMCP server: tool registration with override support + MCP resources."""

import asyncio
import json
import logging
import threading
from functools import wraps
from typing import Annotated, Literal

from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from pydantic import Field, StrictBool, StrictInt

from .core.note_source import EditError, NoteLimits
from .core.paths import AmbiguousNoteError
from .editing_tools import _OptionalText, register_notes

from some_vault_some_mcp.config import VaultMcpConfig, apply_override
from some_vault_some_mcp.core.embeddings import EmbeddingProvider

logger = logging.getLogger(__name__)


_PositiveLimit = Annotated[StrictInt, Field(ge=1)]
_EdgeSide = Literal["top", "bottom", "left", "right"]
_EdgeEnd = Literal["none", "arrow"]


class IndexGate:
    """Signals whether the search index is ready for queries.

    Written once from the background indexing thread; read from tool handlers.
    """

    def __init__(self):
        self._ready = threading.Event()
        self._error: str | None = None

    @property
    def is_ready(self) -> bool:
        return self._ready.is_set() and self._error is None

    @property
    def error(self) -> str | None:
        return self._error

    def set_ready(self):
        self._ready.set()

    def set_failed(self, error: str):
        self._error = error
        self._ready.set()

    def reset_to_ready(self):
        """Clear a prior failure so a manual vault_reindex can recover without a restart."""
        self._error = None
        self._ready.set()


def _check_index_gate(gate: "IndexGate | None", tool_name: str) -> str | None:
    """Return an error message if the index is unavailable, else None."""
    if gate is None or gate.is_ready:
        return None
    if gate.error:
        return (
            f"Tool '{tool_name}' is unavailable: initial indexing failed.\n"
            f"Error: {gate.error}\n"
            f"Restart the server to retry."
        )
    return (
        f"Tool '{tool_name}' is unavailable: the search index is being built.\n"
        f"You can use: get_note, search (with mode='exact'), get_tags, "
        f"get_backlinks, get_outlinks, and all write/canvas tools.\n"
        f"Call vault_index_status to check progress."
    )


def build_server(config: VaultMcpConfig, provider: EmbeddingProvider | None, gate: IndexGate | None = None,
                 *, navigation_only: bool = False, catalog=None) -> FastMCP:
    """Create and configure the FastMCP server with all tools registered."""
    if config.excluded_tags and catalog is None:
        from .shared_server import build_filtered_legacy
        return build_filtered_legacy(config, provider, gate, navigation_only)
    mcp = FastMCP("some-vault-some-mcp")

    if catalog is None and config.vault_path:
        import os
        import secrets
        from dataclasses import replace
        from .core.storage_identity import root_witness
        from .core.atomic_write import write_root
        from .core.storage_identity import cursor_root
        from contextlib import nullcontext

        # Keep public plan handles activation-scoped without changing journal digests.
        root = os.path.realpath(config.vault_path)
        config = replace(config, vault_path=root, activation=secrets.token_hex(16),
                         root_identity=os.stat(root))
        binding = root_witness(root) or config.activation

        async def owned(ctx, call_next):
            if ctx.method not in {"tools/call", "resources/read"}:
                return await call_next(ctx)
            lock = config.root_lock
            tool = (ctx.params or {}).get("name") if ctx.method == "tools/call" else None
            write = tool is not None and tool not in {names.get(key) for key in _READ_ONLY}
            transaction = write and tool in {names.get(key) for key in (
                "move_note", "apply_note_split", "undo_note_split", "finalize_note_split")}
            guard = lock.legacy(config, write=write, transaction=transaction) if lock else nullcontext()
            scope = cursor_root.set(binding)
            token = write_root.set(config)
            try:
                with guard:
                    if not os.path.samestat(config.root_identity, os.stat(root)):
                        raise ValueError("Vault changed. Restart the server.")
                    result = await call_next(ctx)
                    if not os.path.samestat(config.root_identity, os.stat(root)):
                        raise ValueError("Vault changed. Restart the server.")
                    return result
            finally:
                write_root.reset(token)
                cursor_root.reset(scope)

        mcp._mcp_server.middleware.append(owned)

    vault_path = config.vault_path
    db_path = config.db_path
    overrides = config.tool_overrides
    disabled = config.disabled_tools

    _READ_ONLY = {
        "plan_note_split", "get_note_split_status", "get_note_outline", "get_note_section",
        "search", "list_notes", "get_note", "get_daily_note", "get_tags", "get_backlinks",
        "get_outlinks", "find_orphans", "find_broken_links", "get_graph_neighbors",
        "vault_index_status", "list_canvases", "read_canvas", "find_in_note",
    }
    _DESTRUCTIVE = {"update_frontmatter", "update_canvas_node", "update_canvas_edge",
                    "apply_note_split", "undo_note_split", "finalize_note_split",
                    "edit_note", "patch_note", "delete_note", "move_note", "remove_canvas_nodes", "remove_canvas_edges"}
    _IDEMPOTENT = {"update_frontmatter", "update_canvas_node", "update_canvas_edge"}
    names = {}
    limits = NoteLimits(config.max_read_response_bytes, config.max_source_bytes)
    mutation_gate = asyncio.Lock()

    def gated(fn):
        # Only the outer MCP entry acquires this lock. Daily creation can call
        # create_note and transactions can take sorted file locks underneath it.
        @wraps(fn)
        async def run(**kwargs):
            if kwargs.get("dry_run"):
                return await fn(**kwargs)
            async with mutation_gate:
                return await fn(**kwargs)
        return run

    def _reg(default_name: str, default_desc: str, fn, **kwargs):
        """Register a tool with override applied and MCP hint annotations; skip if disabled."""
        if default_name in disabled:
            logger.info(f"Tool '{default_name}' disabled by override file")
            return
        name, desc = apply_override(default_name, default_desc, overrides)
        if name in names.values():
            raise ValueError(
                f"Duplicate tool name '{name}' after overrides — two tools resolved "
                f"to the same name."
            )
        names[default_name] = name
        if default_name not in _READ_ONLY and default_name != "vault_reindex":
            fn = gated(fn)
        annotations = {
            "readOnlyHint": default_name in _READ_ONLY,
            "destructiveHint": default_name in _DESTRUCTIVE,
            "idempotentHint": default_name in _IDEMPOTENT,
        }
        if catalog is not None:
            catalog[default_name] = (name, desc, annotations, fn)
        else:
            mcp.tool(name=name, description=desc, annotations=annotations, **kwargs)(fn)
        return name

    arguments = register_notes(mcp, _reg, config, limits, names, navigation_only)
    if navigation_only:
        return mcp

    # Startup is single-threaded. Recover before exposing any write operation.
    from .tools.split import recover_note_splits
    if catalog is None and config.root_lock is None:
        recover_note_splits(config)

    # ── search ──────────────────────────────────────────────────────────
    def search(
        query: str,
        mode: Literal["hybrid", "semantic", "exact"] = "hybrid",
        top_k: Annotated[StrictInt, Field(ge=1, le=100)] = 10,
        tags: list[str] | None = None,
        folder: str | None = None,
        case_sensitive: bool = False,
    ):
        """Find notes by text, meaning, or exact string.

        mode: hybrid (default), semantic, or exact.
        """
        from .tools.search import search_text
        return ToolResult(content=search_text(
            query, mode, top_k, tags, folder, case_sensitive, vault_path=vault_path, db_path=db_path,
            provider=provider, limits=limits, reader_name=names.get("get_note"),
            lookup_name=names.get("find_in_note"), gate_message=_check_index_gate(gate, "search"),
        ))

    if name := _reg("search", "Search by meaning, hybrid ranking (default), or exact text. "
                    "Narrow truncated results. Open live byte locators with their revision.", search,
                    output_schema=None):
        arguments.add(name, search)

    def list_notes(
        folder: str | None = None,
        tags: list[str] | None = None,
        projects: list[str] | None = None,
        status: str | None = None,
        area: str | None = None,
        frontmatter_property: str | None = None,
        frontmatter_value: str | None = None,
        include_content: bool = False,
        limit: Annotated[StrictInt, Field(ge=1)] = 50,
    ):
        """Enumerate vault notes with optional metadata filters."""
        if tags or projects or status or area:
            gate_msg = _check_index_gate(gate, "list_notes")
            if gate_msg:
                return ToolResult(content=gate_msg, is_error=True)
        from some_vault_some_mcp.tools.read import list_notes as _list_notes
        try:
            results, total = _list_notes(
                vault_path, db_path, folder, tags, projects, status, area,
                frontmatter_property, frontmatter_value, include_content, limit,
            )
        except (ValueError, RuntimeError) as exc:
            return ToolResult(content=str(exc), is_error=True)
        lines = [f"Found {total} note(s){f' (showing first {limit})' if total > limit else ''}:\n"]
        for r in results:
            tags_str = f" [{', '.join(r.tags)}]" if r.tags else ""
            status_str = f" ({r.status})" if r.status else ""
            lines.append(f"- {r.file_path}{status_str}{tags_str}")
        return "\n".join(lines)

    _reg(
        "list_notes",
        "List note metadata by folder, tags, projects, status, area, or frontmatter. "
        "Supply frontmatter_property and frontmatter_value together. An empty value matches an empty string. "
        "include_content is accepted for compatibility and has no effect.",
        list_notes,
    )

    # ── write ─────────────────────────────────────────────────────────────
    async def create_note(path: str, content: str, frontmatter: str | None = None):
        """Create a new note. Fails if it already exists.

        frontmatter: JSON string of frontmatter fields, e.g. '{"title":"My Note","tags":["idea"]}'.
        """
        from some_vault_some_mcp.tools.write import create_note as _create_note
        fm = None
        if frontmatter:
            try:
                fm = json.loads(frontmatter)
            except json.JSONDecodeError:
                return "Error: Invalid JSON in frontmatter parameter."
        try:
            resolved = await _create_note(
                vault_path, path, content, fm,
                config.blocked_path_suffixes, config.blocked_suffix_message,
            )
            return f"Created note at '{resolved}'."
        except ValueError as e:
            return f"Error: {e}"
        except FileExistsError as e:
            return f"Error: {e} Use append or update tools instead."
        except Exception as e:
            return f"Error creating note: {e}"

    _reg(
        "create_note",
        "Create a note. Fails if it exists. Omit the extension (.md is added). "
        "Pass frontmatter as a string containing a JSON object, e.g. '{\"tags\":[\"idea\"]}'. "
        "For YAML, omit frontmatter and start content with a block between --- lines. "
        "Never create redirect stubs, backups, or temporary files.",
        create_note,
    )

    async def append_to_note(path: str, content: str):
        """Append text to end of an existing note."""
        from some_vault_some_mcp.tools.write import append_to_note as _append
        try:
            await _append(vault_path, path, content)
            return f"Appended content to '{path}'."
        except FileNotFoundError:
            return f"Error: Note not found: {path}"
        except Exception as e:
            return f"Error appending: {e}"

    _reg("append_to_note", "Append text to the end of an existing note. The .md extension is added automatically.", append_to_note)

    async def prepend_to_note(path: str, content: str):
        """Insert content after frontmatter, before body."""
        from some_vault_some_mcp.tools.write import prepend_to_note as _prepend
        try:
            await _prepend(vault_path, path, content)
            return f"Prepended content to '{path}'."
        except FileNotFoundError:
            return f"Error: Note not found: {path}"
        except Exception as e:
            return f"Error prepending: {e}"

    _reg("prepend_to_note", "Insert text after frontmatter, before the note body. The .md extension is added automatically.", prepend_to_note)

    async def update_frontmatter(path: str, properties: str):
        """Merge key-value pairs into YAML frontmatter.

        properties: JSON string of key-value pairs, e.g. '{"status":"done","tags":["review"]}'.
        """
        from some_vault_some_mcp.tools.write import update_note_frontmatter
        try:
            parsed = json.loads(properties)
        except json.JSONDecodeError:
            return "Error: Invalid JSON in properties parameter."
        try:
            count = await update_note_frontmatter(vault_path, path, parsed)
            return f"Updated frontmatter of '{path}' with {count} properties."
        except FileNotFoundError:
            return f"Error: Note not found: {path}"
        except Exception as e:
            return f"Error updating frontmatter: {e}"

    _reg(
        "update_frontmatter",
        "Merge properties into YAML frontmatter. Pass properties as a string containing a JSON object, "
        "e.g. '{\"status\":\"done\"}'. Unlisted keys are preserved. The .md extension is optional.",
        update_frontmatter,
    )

    async def move_note(old_path: str, new_path: str, update_links: bool = True):
        """Move or rename a note, optionally rewriting wikilinks."""
        from some_vault_some_mcp.tools.write import move_note as _move
        from some_vault_some_mcp.core.paths import check_blocked_suffixes
        if config.blocked_path_suffixes:
            try:
                check_blocked_suffixes(new_path, config.blocked_path_suffixes, config.blocked_suffix_message)
            except ValueError as e:
                return f"Error: {e}"
        try:
            result = await _move(vault_path, old_path, new_path, update_links)
            lines = [f"Moved '{old_path}' to '{new_path}'."]
            if update_links:
                n_updated = len(result["updated_referrers"])
                failed = result.get("failed_referrers", [])
                if n_updated:
                    lines.append(f"Updated references in {n_updated} file(s).")
                elif not failed and not result.get("skipped_alias_referrers"):
                    lines.append("No other notes referenced this file.")
                if failed:
                    names = ", ".join(f["path"] for f in failed)
                    lines.append(
                        f"WARNING: could not rewrite references in {len(failed)} "
                        f"file(s), links may be broken: {names}"
                    )
                skipped = result.get("skipped_alias_referrers", [])
                if skipped:
                    lines.append(
                        f"{len(skipped)} file(s) reference this via an alias and were "
                        f"left as-is (the alias still resolves): {', '.join(skipped)}"
                    )
            return "\n".join(lines)
        except (FileNotFoundError, FileExistsError, ValueError) as e:
            return f"Error: {e}"
        except Exception as e:
            return f"Error moving note: {e}"

    _reg("move_note", "Move or rename a note. Referencing wikilinks are updated by default. Check the result for any skipped files — do not create redirect stubs at the old path. The .md extension is added automatically.", move_note)

    async def delete_note(path: str, permanent: StrictBool = False):
        """Delete a note according to the server trash policy."""
        from some_vault_some_mcp.tools.write import delete_note as _delete
        if config.soft_delete_is_permanent and not permanent:
            return ToolResult(content="Trash is disabled. Irreversible deletion requires permanent=true.", is_error=True)
        try:
            await _delete(vault_path, path, permanent)
            method = "permanently deleted" if permanent else "moved to trash"
            return f"Note '{path}' {method}."
        except FileNotFoundError:
            return f"Error: Note not found: {path}"
        except Exception as e:
            return f"Error deleting note: {e}"

    delete_desc = (
        "Trash is disabled. Delete a note irreversibly only with permanent=true."
        if config.soft_delete_is_permanent else
        "Delete a note. Moves to .trash by default (restore or empty trashed notes from within Obsidian or the filesystem — no tool lists/restores .trash); set permanent=true for an irreversible hard delete."
    )
    _reg("delete_note", delete_desc, delete_note)

    # ── daily ─────────────────────────────────────────────────────────────
    async def create_daily_note(
        date: str | None = None,
        content: str | None = None,
        template_path: str | None = None,
    ):
        """Create a daily note from optional template."""
        from some_vault_some_mcp.tools.daily import create_daily_note as _create_daily
        try:
            path = await _create_daily(vault_path, date, content, template_path)
            return f"Created daily note at '{path}'."
        except FileExistsError as e:
            return f"Error: {e}"
        except ValueError as e:
            return ToolResult(content=f"Error creating daily note: {e}", is_error=True)
        except Exception as e:
            return f"Error creating daily note: {e}"

    _reg(
        "create_daily_note",
        "Create a daily note. Omit date for today or use YYYY-MM-DD. "
        "Supply at most one of content and template_path. Fails if the note exists.",
        create_daily_note,
    )

    # ── tags ──────────────────────────────────────────────────────────────
    def get_tags(sort_by: Literal["count", "name"] = "count"):
        """Enumerate all unique tags with usage counts."""
        from some_vault_some_mcp.tools.tags import get_tags as _get_tags
        tag_list = _get_tags(vault_path, sort_by)
        lines = [f"Total unique tags: {len(tag_list)}", ""]
        for item in tag_list:
            n = item["count"]
            lines.append(f"#{item['tag']} ({n} {'note' if n == 1 else 'notes'})")
        return "\n".join(lines)

    _reg("get_tags", "List all unique tags in the vault with usage counts.", get_tags)

    # ── links ─────────────────────────────────────────────────────────────
    def get_backlinks(path: str):
        """List notes that link to a given note."""
        from some_vault_some_mcp.tools.links import get_backlinks as _backlinks
        results = _backlinks(vault_path, path)
        if not results:
            return f"No backlinks found for: {path}"
        lines = [f"Backlinks to: {path}", f"Found: {len(results)} backlink(s)\n"]
        for r in results:
            line_str = f":{r['line']}" if r["line"] > 0 else ""
            ctx = f"  → {r['context']}" if r["context"] else ""
            lines.append(f"- {r['source']}{line_str}{ctx}")
        return "\n".join(lines)

    _reg("get_backlinks", "Find notes that link to a given note.", get_backlinks)

    def get_outlinks(path: str):
        """List all outgoing wikilinks from a note."""
        from some_vault_some_mcp.tools.links import get_outlinks as _outlinks
        try:
            result = _outlinks(vault_path, path)
        except FileNotFoundError:
            return f"Note not found: {path}"
        valid = result["valid"]
        broken = result["broken"]
        embeds = result["embeds"]
        total = len(valid) + len(broken) + len(embeds)
        lines = [
            f"Outgoing links from: {path}",
            f"Total: {total} ({len(valid)} valid, {len(broken)} broken)\n",
        ]
        if valid:
            lines.append("Valid links:")
            for r in valid:
                lines.append(f"  [[{r['target']}]] → {r['resolved_path']}")
        if broken:
            lines.append("\nBroken links:")
            for r in broken:
                lines.append(f"  [[{r['target']}]] → (not found)")
        if embeds:
            lines.append("\nEmbeds:")
            for r in embeds:
                lines.append(f"  ![[{r['target']}]] → {r['resolved_path'] or '(not found)'}")
        return "\n".join(lines)

    _reg("get_outlinks", "List all outgoing wikilinks from a note. Shows valid and broken links.", get_outlinks)

    def find_orphans(include_outlinks_check: bool = True, max_results: _PositiveLimit = 200):
        """Find notes with no connections."""
        from some_vault_some_mcp.tools.links import find_orphans as _orphans
        result = _orphans(vault_path, include_outlinks_check, max_results)
        lines = [f"Orphan analysis ({result['total_notes']} notes total)\n"]
        lines.append(f"Fully isolated (no links in or out): {result['fully_isolated_total']}")
        for p in result["fully_isolated"]:
            lines.append(f"  - {p}")
        lines.append(f"\nNo backlinks: {result['no_backlinks_total']}")
        for p in result["no_backlinks"]:
            lines.append(f"  - {p}")
        if include_outlinks_check:
            lines.append(f"\nNo outlinks: {result['no_outlinks_total']}")
            for p in result["no_outlinks"]:
                lines.append(f"  - {p}")
        return "\n".join(lines)

    _reg("find_orphans", "Find disconnected notes — no inbound links, no outbound links, or both.", find_orphans)

    def find_broken_links(folder: str | None = None, max_results: _PositiveLimit = 200):
        """Find wikilinks pointing at non-existent notes."""
        from some_vault_some_mcp.tools.links import find_broken_links as _broken
        if max_results <= 0:
            return ToolResult(content="max_results must be positive", is_error=True)
        results = _broken(vault_path, folder, max_results + 1)
        if not results:
            scope = f" in folder: {folder}" if folder else ""
            return f"No broken links found{scope}"
        lines = [f"Broken links report{f' (folder: {folder})' if folder else ''}\n"]
        by_source: dict[str, list] = {}
        for r in results[:max_results]:
            by_source.setdefault(r["source_path"], []).append(r)
        for src, items in by_source.items():
            lines.append(f"{src}:")
            for item in items:
                line_str = f" (line {item['line']})" if item["line"] > 0 else ""
                lines.append(f"  - [[{item['target_link']}]]{line_str}")
            lines.append("")
        if len(results) > max_results:
            lines.append(f"Truncated: showing the first {max_results} broken link(s). Increase max_results for more.")
        else:
            lines.append(f"Total: {len(results)} broken link(s) across {len(by_source)} file(s)")
        return "\n".join(lines)

    _reg("find_broken_links", "Find wikilinks pointing at notes that don't exist.", find_broken_links)

    def get_graph_neighbors(path: str, depth: Annotated[StrictInt, Field(ge=1, le=5)] = 1,
                            direction: Literal["inbound", "outbound", "both"] = "both"):
        """BFS traversal of the wikilink graph."""
        from some_vault_some_mcp.tools.links import get_graph_neighbors as _neighbors
        try:
            results = _neighbors(vault_path, path, depth, direction)
        except FileNotFoundError:
            return f"Note not found: {path}"
        if not results:
            return f"No neighbors found for: {path} (depth: {depth}, direction: {direction})"
        lines = [
            f"Graph neighbors of: {path}",
            f"Direction: {direction} | Max depth: {depth} | Found: {len(results)} note(s)\n",
        ]
        for r in results:
            arrow = "←" if r["direction"] == "inbound" else ("→" if r["direction"] == "outbound" else "↔")
            indent = "  " * r["depth"]
            lines.append(f"{indent}{arrow} {r['path']} (depth {r['depth']})")
        return "\n".join(lines)

    _reg("get_graph_neighbors", "Walk the link graph outward from a note. Depth 1-5, default 1.", get_graph_neighbors)

    # ── index ─────────────────────────────────────────────────────────────
    def vault_index_status():
        """Check search index health."""
        from some_vault_some_mcp.tools.index import vault_index_status as _status
        status = _status(vault_path, db_path, provider.dimensions)
        index_state = "READY"
        if gate is not None and not gate.is_ready:
            index_state = "FAILED: " + (gate.error or "unknown error") if gate.error else "INDEXING"
        return (
            f"Vault Index Status:\n"
            f"  Status: {index_state}\n"
            f"  Files indexed: {status.total_files}\n"
            f"  Total chunks: {status.total_chunks}\n"
            f"  Pending reindex: {status.pending_reindex}\n"
            f"  Rebuild in progress: {status.rebuild_in_progress}\n"
            f"  Serving degraded: {status.serving_degraded}\n"
            f"  Last rebuild error: {status.last_rebuild_error or 'none'}\n"
            f"  DB size: {status.db_size_mb} MB"
        )

    _reg("vault_index_status", "Check search index health and statistics.", vault_index_status)

    reindex_lock = threading.Lock()

    def vault_reindex(path: str | None = None):
        if not reindex_lock.acquire(blocking=False):
            return "A reindex is already running."
        try:
            return run_reindex(path)
        finally:
            reindex_lock.release()

    def run_reindex(path):
        """Rebuild the vault or request a targeted update.

        Sync def on purpose: the body is entirely blocking (embedding can take
        minutes), so FastMCP runs it in a threadpool instead of on the event
        loop — otherwise a reindex freezes every other client's requests.
        """
        if gate is not None and not gate.is_ready:
            if gate.error is None:
                return "vault_reindex is unavailable: the initial index is already being built."
            # Prior failure — fall through and retry, recovering on success.
        from some_vault_some_mcp.tools.index import vault_reindex as _reindex
        try:
            result = _reindex(vault_path, db_path, provider, single_file=path,
                              verify_root=config.root_lock.verify if config.root_lock else None)
        except AmbiguousNoteError as exc:
            return ToolResult(content=str(exc), is_error=True)
        except Exception as e:
            # A failed compatible generation rebuild leaves the prior active
            # table queryable. Only fail the gate when no active table remains.
            from some_vault_some_mcp.core.indexer import has_compatible_index
            if gate is not None and not has_compatible_index(db_path, provider):
                gate.set_failed(str(e))
            return f"Reindex failed: {e}"
        if gate is not None and not gate.is_ready:
            gate.reset_to_ready()
        return (
            f"Reindex complete:\n"
            f"  Files indexed: {result.files_indexed}\n"
            f"  Chunks created: {result.chunks_created}\n"
            f"  Files removed: {result.files_removed}\n"
            f"  Files skipped: {result.files_skipped}\n"
            f"  Duration: {result.duration_seconds}s"
        )

    _reg("vault_reindex", "Omit path for a full vault rebuild. Supply a vault-relative note path for an incremental update that may upgrade to a full rebuild during recovery or index migration.", vault_reindex)

    # ── canvas ────────────────────────────────────────────────────────────

    def list_canvases(folder: str | None = None):
        """List all .canvas files in the vault."""
        from some_vault_some_mcp.tools.canvas import list_canvases as _list
        paths = _list(vault_path, folder)
        if not paths:
            scope = f" in folder: {folder}" if folder else ""
            return f"No canvases found{scope}."
        lines = [f"Found {len(paths)} canvas(es):\n"]
        for p in paths:
            lines.append(f"- {p}")
        return "\n".join(lines)

    _reg("list_canvases", "List all .canvas files in the vault.", list_canvases)

    def read_canvas(path: str, node_id: _OptionalText = None, edge_id: _OptionalText = None,
                    cursor: _OptionalText = None):
        from .core.text_pages import text_page

        try:
            report = _canvas_report(path, node_id, edge_id)
            scope = ["read_canvas", path, node_id, edge_id]
            return ToolResult(content=text_page(report, cursor, limits.response, scope))
        except EditError as exc:
            return ToolResult(content=str(exc), is_error=True)

    def _canvas_report(path, node_id, edge_id):
        """Read the structure of a canvas file."""
        from some_vault_some_mcp.tools.canvas import read_canvas as _read
        from .core.canvas import find_edge, find_node
        from .core.note_source import json_text

        if node_id is not None and edge_id is not None:
            raise EditError("INVALID_ARGUMENT", "Specify only one of node_id and edge_id.")
        canvas = _read(vault_path, path)
        if canvas is None:
            raise EditError("NOT_FOUND", "Canvas not found.")
        if node_id is not None or edge_id is not None:
            if node_id is not None:
                kind, item = "node", find_node(canvas, node_id)
            else:
                kind, item = "edge", find_edge(canvas, edge_id)
            if item is None:
                raise EditError("NOT_FOUND", f"Canvas {kind} not found.")
            return json_text({kind: item.model_dump(exclude_unset=True)})
        from .core.canvas import canvas_summary
        return canvas_summary(canvas, path)

    if name := _reg("read_canvas", "Read canvas summary or complete JSON for one node_id or edge_id. "
                    "Join text pages by repeating with cursor=next_cursor until null.", read_canvas,
                    output_schema=None):
        arguments.add(name, read_canvas)

    async def create_canvas(path: str, nodes: str | None = None, edges: str | None = None):
        """Create a new canvas file. Fails if it already exists.

        nodes: JSON array of node objects, e.g. '[{"type":"text","text":"Hello"}]'
        edges: JSON array of edge objects.
        """
        from some_vault_some_mcp.tools.canvas import create_canvas as _create
        parsed_nodes = None
        parsed_edges = None
        if nodes:
            try:
                parsed_nodes = json.loads(nodes)
            except json.JSONDecodeError:
                return "Error: Invalid JSON in nodes parameter."
        if edges:
            try:
                parsed_edges = json.loads(edges)
            except json.JSONDecodeError:
                return "Error: Invalid JSON in edges parameter."
        try:
            resolved = await _create(
                vault_path, path, parsed_nodes, parsed_edges,
                config.blocked_path_suffixes, config.blocked_suffix_message,
            )
            return f"Created canvas at '{resolved}'."
        except FileExistsError as e:
            return f"Error: {e}"
        except (ValueError, FileNotFoundError) as e:
            return f"Error: {e}"

    _reg(
        "create_canvas",
        "Create a .canvas file. Optional nodes and edges each take a string containing a JSON array of objects. "
        "Set type on each node. Use fromNode and toNode for edge endpoint IDs.",
        create_canvas,
    )

    async def add_canvas_node(
        canvas_path: str,
        node_type: Literal["text", "file", "link", "group"],
        text: str | None = None,
        file: str | None = None,
        url: str | None = None,
        label: str | None = None,
        x: int | None = None,
        y: int | None = None,
        width: int = 250,
        height: int = 60,
        color: str | None = None,
    ):
        """Add a node to an existing canvas. Position auto-computed if omitted.

        For file nodes, the .md extension is optional on markdown targets (the
        full vault path is stored); attachments need their literal extension.
        """
        from some_vault_some_mcp.tools.canvas import add_canvas_node as _add
        try:
            result = await _add(
                vault_path, canvas_path, node_type,
                text=text, file=file, url=url, label=label,
                x=x, y=y, width=width, height=height, color=color,
            )
            return f"Added {node_type} node [{result['id']}] at ({result['x']}, {result['y']})."
        except (ValueError, FileNotFoundError) as e:
            return f"Error: {e}"

    _reg("add_canvas_node", "Add a node (text/file/link/group) to a canvas. Auto-layout when position omitted.", add_canvas_node)

    async def update_canvas_node(
        canvas_path: str,
        node_id: str,
        x: int | None = None,
        y: int | None = None,
        width: int | None = None,
        height: int | None = None,
        color: str | None = None,
        text: str | None = None,
        file: str | None = None,
        url: str | None = None,
        label: str | None = None,
    ):
        """Update properties of an existing canvas node."""
        from some_vault_some_mcp.tools.canvas import update_canvas_node as _update
        try:
            await _update(
                vault_path, canvas_path, node_id,
                x=x, y=y, width=width, height=height,
                color=color, text=text, file=file, url=url, label=label,
            )
            return f"Updated node [{node_id}]."
        except (ValueError, FileNotFoundError) as e:
            return f"Error: {e}"

    _reg("update_canvas_node", "Update any property of an existing canvas node by ID.", update_canvas_node)

    def parse_canvas_ids(value: str) -> list[str]:
        ids = json.loads(value)
        if not isinstance(ids, list) or not all(isinstance(item, str) and item.strip() for item in ids):
            raise ValueError
        for item in ids:
            item.encode("utf-8")  # Reject unpaired surrogates before removing anything.
        return ids

    async def remove_canvas_nodes(canvas_path: str, node_ids: str):
        """Remove nodes from a canvas. Auto-cleans dangling edges.

        node_ids: JSON array of node ID strings, e.g. '["id1","id2"]'
        """
        from some_vault_some_mcp.tools.canvas import remove_canvas_nodes as _remove
        try:
            ids = parse_canvas_ids(node_ids)
        except ValueError:
            return ToolResult(content="node_ids must be a JSON array of non-empty strings.", is_error=True)
        try:
            result = await _remove(vault_path, canvas_path, ids)
            lines = [f"Removed {len(result['removed_nodes'])} node(s)."]
            if result["removed_edges"]:
                lines.append(f"Cleaned up {len(result['removed_edges'])} dangling edge(s).")
            if result["not_found"]:
                lines.append(f"Not found: {', '.join(result['not_found'])}")
            return "\n".join(lines)
        except (ValueError, FileNotFoundError) as e:
            return f"Error: {e}"

    _reg(
        "remove_canvas_nodes",
        "Remove nodes and their connected edges. "
        "Pass node_ids as a string containing a JSON array of non-empty ID strings, e.g. '[\"a\",\"b\"]'.",
        remove_canvas_nodes,
    )

    async def add_canvas_edge(
        canvas_path: str,
        from_node: str,
        to_node: str,
        from_side: _EdgeSide | None = None,
        to_side: _EdgeSide | None = None,
        from_end: _EdgeEnd | None = None,
        to_end: _EdgeEnd | None = None,
        color: str | None = None,
        label: str | None = None,
    ):
        """Add an edge between two nodes in a canvas."""
        from some_vault_some_mcp.tools.canvas import add_canvas_edge as _add
        try:
            edge_id = await _add(
                vault_path, canvas_path, from_node, to_node,
                from_side=from_side, to_side=to_side,
                from_end=from_end, to_end=to_end,
                color=color, label=label,
            )
            return f"Added edge [{edge_id}] from {from_node} to {to_node}."
        except (ValueError, FileNotFoundError) as e:
            return f"Error: {e}"

    _reg("add_canvas_edge", "Add an edge between two canvas nodes with full property support.", add_canvas_edge)

    async def update_canvas_edge(
        canvas_path: str,
        edge_id: str,
        from_side: _EdgeSide | None = None,
        to_side: _EdgeSide | None = None,
        from_end: _EdgeEnd | None = None,
        to_end: _EdgeEnd | None = None,
        color: str | None = None,
        label: str | None = None,
    ):
        """Update properties of an existing canvas edge."""
        from some_vault_some_mcp.tools.canvas import update_canvas_edge as _update
        try:
            await _update(
                vault_path, canvas_path, edge_id,
                from_side=from_side, to_side=to_side,
                from_end=from_end, to_end=to_end,
                color=color, label=label,
            )
            return f"Updated edge [{edge_id}]."
        except (ValueError, FileNotFoundError) as e:
            return f"Error: {e}"

    _reg("update_canvas_edge", "Update properties of an existing canvas edge by ID.", update_canvas_edge)

    async def remove_canvas_edges(canvas_path: str, edge_ids: str):
        """Remove edges from a canvas.

        edge_ids: JSON array of edge ID strings.
        """
        from some_vault_some_mcp.tools.canvas import remove_canvas_edges as _remove
        try:
            ids = parse_canvas_ids(edge_ids)
        except ValueError:
            return ToolResult(content="edge_ids must be a JSON array of non-empty strings.", is_error=True)
        try:
            result = await _remove(vault_path, canvas_path, ids)
            lines = [f"Removed {len(result['removed'])} edge(s)."]
            if result["not_found"]:
                lines.append(f"Not found: {', '.join(result['not_found'])}")
            return "\n".join(lines)
        except (ValueError, FileNotFoundError) as e:
            return f"Error: {e}"

    _reg(
        "remove_canvas_edges",
        "Remove canvas edges. "
        "Pass edge_ids as a string containing a JSON array of non-empty ID strings, e.g. '[\"e1\",\"e2\"]'.",
        remove_canvas_edges,
    )

    # ── MCP resources ─────────────────────────────────────────────────────
    @mcp.resource("obsidian://tags")
    def resource_tags() -> str:
        """Tag index with usage counts as JSON."""
        from some_vault_some_mcp.tools.tags import get_tags as _get_tags
        tags = _get_tags(vault_path)
        return json.dumps(tags)

    return mcp
