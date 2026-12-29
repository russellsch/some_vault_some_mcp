"""FastMCP server: tool registration with override support + MCP resources."""

import logging
import threading
from typing import Annotated, Literal

from fastmcp import FastMCP
from pydantic import Field, StrictBool, StrictInt

from .core.note_source import NoteLimits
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


def build_server(config: VaultMcpConfig, provider: EmbeddingProvider | None, gate: IndexGate | None = None,
                 *, navigation_only: bool = False) -> FastMCP:
    """Build the single-vault MCP server using the common tool dispatcher."""
    from .shared_server import build_single_server
    return build_single_server(config, provider, gate, navigation_only)


def tool_catalog(config, navigation_only):
    """Signatures and descriptions only. Gateway dispatches the registered calls."""
    catalog = {}
    overrides = config.tool_overrides
    disabled = config.disabled_tools

    _READ_ONLY = {
        "plan_note_split", "get_note_split_status", "get_note_outline", "get_note_section",
        "search", "list_files", "get_note", "get_daily_note", "get_tags", "get_backlinks",
        "get_outlinks", "find_orphans", "find_broken_links", "get_graph_neighbors",
        "vault_index_status", "view_image", "read_canvas", "find_in_note",
    }
    _DESTRUCTIVE = {"update_frontmatter", "update_canvas_node", "update_canvas_edge",
                    "apply_note_split", "undo_note_split", "finalize_note_split",
                    "edit_note", "patch_note", "delete_note", "move_note", "remove_canvas_nodes", "remove_canvas_edges"}
    _IDEMPOTENT = {"update_frontmatter", "update_canvas_node", "update_canvas_edge"}
    names = set()
    limits = NoteLimits(config.max_read_response_bytes, config.max_source_bytes)

    def _reg(default_name: str, default_desc: str, fn):
        """Register a tool with override applied and MCP hint annotations; skip if disabled."""
        if default_name in disabled:
            logger.info(f"Tool '{default_name}' disabled by override file")
            return
        name, desc = apply_override(default_name, default_desc, overrides)
        if name in names:
            raise ValueError(
                f"Duplicate tool name '{name}' after overrides — two tools resolved "
                f"to the same name."
            )
        names.add(name)
        annotations = {
            "readOnlyHint": default_name in _READ_ONLY,
            "destructiveHint": default_name in _DESTRUCTIVE,
            "idempotentHint": default_name in _IDEMPOTENT,
        }
        catalog[default_name] = (name, desc, annotations, fn)

    get_note_name = None if "get_note" in disabled else apply_override("get_note", "", overrides)[0]
    register_notes(_reg, config, limits, navigation_only, get_note_name=get_note_name)
    if navigation_only:
        return catalog

    # ── search ──────────────────────────────────────────────────────────
    def search(
        query: str,
        mode: Literal["hybrid", "semantic", "exact"] = "hybrid",
        top_k: Annotated[StrictInt, Field(ge=1, le=100)] = 10,
        tags: list[str] | None = None,
        folder: str | None = None,
        case_sensitive: bool = False,
    ):
        ...

    search_desc = ("Search by meaning, hybrid ranking (default), or exact text. "
                   "Ranked hits are best first (score is 0–100). "
                   "Exact hits group matches by file, with previews in line order.")
    if get_note_name:
        search_desc += (f" Open a hit with {get_note_name}(path). "
                        "If a hit or exact match includes start_byte, pass it with expected_revision "
                        "from the hit's revision.")
    search_desc += " Narrow truncated results."
    _reg("search", search_desc, search)

    def list_files(
        folder: str | None = None,
        kinds: list[Literal["markdown", "canvas", "image"]] | None = None,
        tags: list[str] | None = None,
        projects: list[str] | None = None,
        status: str | None = None,
        area: str | None = None,
        frontmatter_property: str | None = None,
        frontmatter_value: str | None = None,
        include_content: bool = False,
        limit: Annotated[StrictInt, Field(ge=1)] = 50,
        cursor: _OptionalText = None,
    ):
        ...

    _reg(
        "list_files",
        "List discoverable Markdown notes, canvases and supported images in a vault. "
        "Filter by folder or kinds. Note metadata filters select Markdown only. "
        "Supply frontmatter_property and frontmatter_value together. An empty value matches an empty string. "
        "Repeat the same filters with cursor=next_cursor to continue. "
        "include_content is accepted for compatibility and has no effect.",
        list_files,
    )

    # ── write ─────────────────────────────────────────────────────────────
    def create_note(path: str, content: str, frontmatter: str | None = None):
        ...

    _reg(
        "create_note",
        "Create a note. Fails if it exists. Omit the extension (.md is added). "
        "Pass frontmatter as a string containing a JSON object, e.g. '{\"tags\":[\"idea\"]}'. "
        "For YAML, omit frontmatter and start content with a block between --- lines. "
        "Never create redirect stubs, backups, or temporary files.",
        create_note,
    )

    def append_to_note(path: str, content: str):
        ...

    _reg("append_to_note", "Append text to the end of an existing note. The .md extension is added automatically.", append_to_note)

    def prepend_to_note(path: str, content: str):
        ...

    _reg("prepend_to_note", "Insert text after frontmatter, before the note body. The .md extension is added automatically.", prepend_to_note)

    def update_frontmatter(path: str, properties: str):
        ...

    _reg(
        "update_frontmatter",
        "Merge properties into YAML frontmatter. Pass properties as a string containing a JSON object, "
        "e.g. '{\"status\":\"done\"}'. Unlisted keys are preserved. The .md extension is optional.",
        update_frontmatter,
    )

    def move_note(old_path: str, new_path: str, update_links: bool = True):
        ...

    _reg("move_note", "Move or rename a note. Referencing wikilinks are updated by default. Check the result for any skipped files — do not create redirect stubs at the old path. The .md extension is added automatically.", move_note)

    def delete_note(path: str, permanent: StrictBool = False):
        ...

    delete_desc = (
        "Trash is disabled. Delete a note irreversibly only with permanent=true."
        if config.soft_delete_is_permanent else
        "Delete a note. Moves to .trash by default (restore or empty trashed notes from within Obsidian or the filesystem — no tool lists/restores .trash); set permanent=true for an irreversible hard delete."
    )
    _reg("delete_note", delete_desc, delete_note)

    # ── daily ─────────────────────────────────────────────────────────────
    def create_daily_note(
        date: str | None = None,
        content: str | None = None,
        template_path: str | None = None,
    ):
        ...

    _reg(
        "create_daily_note",
        "Create a daily note. Omit date for today or use YYYY-MM-DD. "
        "Supply at most one of content and template_path. Fails if the note exists.",
        create_daily_note,
    )

    # ── tags ──────────────────────────────────────────────────────────────
    def get_tags(sort_by: Literal["count", "name"] = "count"):
        ...

    _reg("get_tags", "List all unique tags in the vault with usage counts.", get_tags)

    # ── links ─────────────────────────────────────────────────────────────
    def get_backlinks(path: str):
        ...

    _reg("get_backlinks", "Find notes that link to a given note.", get_backlinks)

    def get_outlinks(path: str):
        ...

    _reg("get_outlinks", "List outgoing wikilinks from a note. Includes local PNG and JPEG "
         "references when image discovery is enabled. Shows valid and broken links.", get_outlinks)

    def find_orphans(include_outlinks_check: bool = True, max_results: _PositiveLimit = 200):
        ...

    _reg("find_orphans", "Find disconnected notes — no inbound links, no outbound links, or both.", find_orphans)

    def find_broken_links(folder: str | None = None, max_results: _PositiveLimit = 200):
        ...

    _reg("find_broken_links", "Find unresolved wikilinks and, when image discovery is enabled, "
         "local PNG and JPEG references.", find_broken_links)

    def get_graph_neighbors(path: str, depth: Annotated[StrictInt, Field(ge=1, le=5)] = 1,
                            direction: Literal["inbound", "outbound", "both"] = "both"):
        ...

    _reg("get_graph_neighbors", "Walk the link graph outward from a note. Depth 1-5, default 1.", get_graph_neighbors)

    # ── index ─────────────────────────────────────────────────────────────
    def vault_index_status():
        ...

    _reg("vault_index_status", "Check search index health and statistics.", vault_index_status)

    def vault_reindex(path: str | None = None):
        ...

    _reg("vault_reindex", "Omit path for a full vault rebuild. Supply a vault-relative note path for an incremental update that may upgrade to a full rebuild during recovery or index migration.", vault_reindex)

    # ── canvas ────────────────────────────────────────────────────────────

    if config.enable_images:
        def view_image(path: str):
            ...

        def create_image(data: str, path: _OptionalText = None, filename: _OptionalText = None,
                         target_note: _OptionalText = None):
            ...

        _reg("view_image", "View a vault PNG or JPEG, with a bounded preview when needed.", view_image)
        _reg("create_image", "Create a vault PNG or JPEG from a base64 artifact. "
             "Supply path or filename and target_note. Returns the path and Obsidian embed.", create_image)

    def read_canvas(path: str, node_id: _OptionalText = None, edge_id: _OptionalText = None,
                    cursor: _OptionalText = None):
        ...

    _reg("read_canvas", "Read the full canvas or supply one node_id or edge_id for details. "
                    "Join text pages by repeating with cursor=next_cursor until null.", read_canvas)

    def create_canvas(path: str, nodes: str | None = None, edges: str | None = None):
        ...

    _reg(
        "create_canvas",
        "Create a .canvas file. Optional nodes and edges each take a string containing a JSON array of objects. "
        "Set type on each node. Use fromNode and toNode for edge endpoint IDs.",
        create_canvas,
    )

    def add_canvas_node(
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
        ...

    _reg("add_canvas_node", "Add a node (text/file/link/group) to a canvas. Auto-layout when position omitted.", add_canvas_node)

    def update_canvas_node(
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
        ...

    _reg("update_canvas_node", "Update any property of an existing canvas node by ID.", update_canvas_node)

    def remove_canvas_nodes(canvas_path: str, node_ids: str):
        ...

    _reg(
        "remove_canvas_nodes",
        "Remove nodes and their connected edges. "
        "Pass node_ids as a string containing a JSON array of non-empty ID strings, e.g. '[\"a\",\"b\"]'.",
        remove_canvas_nodes,
    )

    def add_canvas_edge(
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
        ...

    _reg("add_canvas_edge", "Add an edge between two canvas nodes with full property support.", add_canvas_edge)

    def update_canvas_edge(
        canvas_path: str,
        edge_id: str,
        from_side: _EdgeSide | None = None,
        to_side: _EdgeSide | None = None,
        from_end: _EdgeEnd | None = None,
        to_end: _EdgeEnd | None = None,
        color: str | None = None,
        label: str | None = None,
    ):
        ...

    _reg("update_canvas_edge", "Update properties of an existing canvas edge by ID.", update_canvas_edge)

    def remove_canvas_edges(canvas_path: str, edge_ids: str):
        ...

    _reg(
        "remove_canvas_edges",
        "Remove canvas edges. "
        "Pass edge_ids as a string containing a JSON array of non-empty ID strings, e.g. '[\"e1\",\"e2\"]'.",
        remove_canvas_edges,
    )

    return catalog
