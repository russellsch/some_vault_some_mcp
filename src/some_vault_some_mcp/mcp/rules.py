"""Static MCP requirements. No server, credentials or vault are needed."""

from dataclasses import dataclass

from ..core.wikilinks import IMAGE_SUFFIXES


@dataclass(frozen=True)
class Execution:
    worker: str
    check_activation: bool = False
    write_lock: bool = False
    transaction: bool = False
    preflight: bool = False


INVENTORY = Execution("gateway")
SEARCH = Execution("search")
READ = Execution("read")
WRITE = Execution("change", check_activation=True, write_lock=True)
PLAN = Execution("change", preflight=True)
TRANSACTION = Execution("change", check_activation=True, write_lock=True, transaction=True, preflight=True)
STATUS = Execution("change")
REINDEX = Execution("index", check_activation=True)


@dataclass(frozen=True)
class Rule:
    execution: Execution
    feature: str
    extension: str | tuple[str, ...]
    actions: frozenset[str]


_TOOL_GROUPS = (
    (INVENTORY, "", "", "", "list_vaults"),
    (READ, "", "", "", "list_files"),
    (SEARCH, "", ".md", "read", "search"),
    (READ, "", ".md", "read", "get_note get_note_outline get_note_section find_in_note"),
    (READ, "", ".md", "read", "get_tags"),
    (WRITE, "", ".md", "create", "create_note"),
    (WRITE, "", ".md", "append", "append_to_note"),
    (WRITE, "", ".md", "read edit", "prepend_to_note update_frontmatter"),
    (TRANSACTION, "", ".md", "read move", "move_note"),
    (WRITE, "", ".md", "read delete_soft", "delete_note"),
    (WRITE, "editing", ".md", "read edit", "edit_note patch_note"),
    (PLAN, "splitting", ".md", "read edit", "plan_note_split"),
    (TRANSACTION, "splitting", ".md", "read edit", "apply_note_split"),
    (PLAN, "", ".md", "read", "get_note_split_status"),
    (TRANSACTION, "", ".md", "read edit", "undo_note_split finalize_note_split"),
    (READ, "daily_notes", ".md", "read", "get_daily_note"),
    (WRITE, "daily_notes", ".md", "create", "create_daily_note"),
    (READ, "graph", ".md", "read", "get_backlinks get_outlinks get_graph_neighbors find_orphans find_broken_links"),
    (READ, "images", IMAGE_SUFFIXES, "read", "view_image"),
    (WRITE, "images", IMAGE_SUFFIXES, "create", "create_image"),
    (READ, "canvas", ".canvas", "read", "read_canvas"),
    (WRITE, "canvas", ".canvas", "create", "create_canvas"),
    (WRITE, "canvas", ".canvas", "read edit",
     "add_canvas_node update_canvas_node remove_canvas_nodes add_canvas_edge update_canvas_edge remove_canvas_edges"),
    (STATUS, "", "", "diagnostics", "vault_index_status"),
    (REINDEX, "semantic_search", "", "reindex", "vault_reindex"),
)


def _rules():
    rules = {}
    for execution, feature, extension, actions, tools in _TOOL_GROUPS:
        for name in tools.split():
            if name in rules:
                raise ValueError(f"Duplicate canonical tool {name}")
            rules[name] = Rule(execution, feature, extension, frozenset(actions.split()))
    return rules


RULES = _rules()
