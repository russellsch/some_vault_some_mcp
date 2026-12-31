"""Public discovery contracts, independent of the server's registration tables."""

import json
from contextlib import ExitStack

import pytest
from fastmcp import Client

from some_vault_some_mcp.config import ToolOverride, VaultMcpConfig
from some_vault_some_mcp.server import build_server
from some_vault_some_mcp.shared_server import build_shared_server
from tests.integration.test_shared_server import setup


def nullable(kind="string", **constraints):
    return {"anyOf": [{"type": kind, **constraints}, {"type": "null"}], "default": None}


def input_contract(field):
    field = {k: v for k, v in field.items() if k not in {"title", "description"}}
    if "items" in field:
        field["items"] = input_contract(field["items"])
    if "anyOf" in field:
        field["anyOf"] = sorted(map(input_contract, field["anyOf"]), key=lambda item: json.dumps(item, sort_keys=True))
    if "enum" in field:
        field["enum"] = sorted(field["enum"])
    return field


# A property without a default is required in every baseline profile.
TEXT = {"type": "string"}
OPTIONAL = {"type": "string", "default": None}
NUMBER = {"type": "integer", "default": None}
FALSE = {"type": "boolean", "default": False}
TRUE = {"type": "boolean", "default": True}
STRINGS = nullable("array", items=TEXT)
LIMIT = {"type": "integer", "minimum": 1, "default": 200}
NODE = dict(text=nullable(), file=nullable(), url=nullable(), label=nullable(),
            x=nullable("integer"), y=nullable("integer"), color=nullable())
SIDE = nullable(enum=["top", "bottom", "left", "right"])
END = nullable(enum=["none", "arrow"])
EDGE = dict(from_side=SIDE, to_side=SIDE, from_end=END, to_end=END, color=nullable(), label=nullable())

READS = {
    "get_note": dict(path=TEXT, cursor=OPTIONAL, max_bytes=NUMBER, start_byte=NUMBER, expected_revision=OPTIONAL),
    "get_daily_note": dict(date=nullable(), cursor=OPTIONAL, max_bytes=NUMBER),
    "get_note_outline": dict(path=TEXT, cursor=OPTIONAL),
    "get_note_section": dict(path=TEXT, section_id=TEXT, expected_revision=OPTIONAL,
                             include_descendants=FALSE, cursor=OPTIONAL, max_bytes=NUMBER),
    "find_in_note": dict(path=TEXT, query=TEXT, context_lines=dict(type="integer", default=3),
                         case_sensitive=FALSE, cursor=OPTIONAL, max_bytes=NUMBER),
    "plan_note_split": dict(path=TEXT, max_bytes=NUMBER, cursor=OPTIONAL),
    "get_note_split_status": dict(split_id=OPTIONAL),
    "search": dict(query=TEXT, mode=dict(type="string", default="hybrid", enum=["hybrid", "semantic", "exact"]),
                   top_k=dict(type="integer", minimum=1, maximum=100, default=10),
                   tags=STRINGS, folder=nullable(), case_sensitive=FALSE),
    "list_files": dict(folder=nullable(), kinds=nullable("array", items=dict(type="string", enum=[
        "markdown", "canvas", "image"])), tags=STRINGS, projects=STRINGS, status=nullable(), area=nullable(),
        frontmatter_property=nullable(), frontmatter_value=nullable(), include_content=FALSE,
        limit=dict(type="integer", minimum=1, default=50), cursor=OPTIONAL),
    "get_tags": dict(sort_by=dict(type="string", default="count", enum=["count", "name"])),
    "get_backlinks": dict(path=TEXT),
    "get_outlinks": dict(path=TEXT),
    "find_orphans": dict(include_outlinks_check=TRUE, max_results=LIMIT),
    "find_broken_links": dict(folder=nullable(), max_results=LIMIT),
    "get_graph_neighbors": dict(path=TEXT, depth=dict(type="integer", minimum=1, maximum=5, default=1),
                                direction=dict(type="string", default="both", enum=["inbound", "outbound", "both"])),
    "vault_index_status": {},
    "read_canvas": dict(path=TEXT, node_id=OPTIONAL, edge_id=OPTIONAL, cursor=OPTIONAL),
}

WRITES = {
    "create_note": dict(path=TEXT, content=TEXT, frontmatter=nullable()),
    "append_to_note": dict(path=TEXT, content=TEXT),
    "prepend_to_note": dict(path=TEXT, content=TEXT),
    "create_daily_note": dict(date=nullable(), content=nullable(), template_path=nullable()),
    "vault_reindex": dict(path=nullable()),
    "create_canvas": dict(path=TEXT, nodes=nullable(), edges=nullable()),
    "add_canvas_node": dict(canvas_path=TEXT, node_type=dict(type="string", enum=["text", "file", "link", "group"]),
                            width=dict(type="integer", default=250), height=dict(type="integer", default=60), **NODE),
    "add_canvas_edge": dict(canvas_path=TEXT, from_node=TEXT, to_node=TEXT, **EDGE),
}

UPDATES = {
    "update_frontmatter": dict(path=TEXT, properties=TEXT),
    "update_canvas_node": dict(canvas_path=TEXT, node_id=TEXT, width=nullable("integer"), height=nullable("integer"), **NODE),
    "update_canvas_edge": dict(canvas_path=TEXT, edge_id=TEXT, **EDGE),
}

DESTRUCTIVE = {
    "move_note": dict(old_path=TEXT, new_path=TEXT, update_links=TRUE),
    "delete_note": dict(path=TEXT, permanent=FALSE),
    "undo_note_split": dict(split_id=TEXT),
    "finalize_note_split": dict(split_id=TEXT),
    "remove_canvas_edges": dict(canvas_path=TEXT, edge_ids=TEXT),
    "remove_canvas_nodes": dict(canvas_path=TEXT, node_ids=TEXT),
    "edit_note": dict(path=TEXT, old_string=TEXT, new_string=TEXT, line=NUMBER, replace_all=FALSE, dry_run=FALSE,
                      expected_revision=OPTIONAL, section=OPTIONAL, section_id=OPTIONAL),
    "patch_note": dict(path=TEXT, patch=TEXT, dry_run=FALSE, expected_revision=OPTIONAL),
    "apply_note_split": dict(path=TEXT, plan_id=TEXT, expected_revision=TEXT, max_bytes=NUMBER),
}

INPUTS = READS | WRITES | UPDATES | DESTRUCTIVE | {"list_vaults": {}}
LOCAL = INPUTS.keys() - {"list_vaults", "edit_note", "patch_note", "apply_note_split"}
SHARED = INPUTS.keys() - {"vault_index_status", "vault_reindex", "move_note"}
GRAPH = {"get_backlinks", "get_outlinks", "find_orphans", "find_broken_links", "get_graph_neighbors"}

PROFILES = {
    "local": LOCAL,
    "filtered": LOCAL,
    "viewer": (READS.keys() & SHARED | {"list_vaults"}) - {"plan_note_split", "read_canvas"},
    "user": SHARED,
    "bot": {"append_to_note", "list_vaults"},
    "navigation": {"get_note", "get_note_outline", "get_note_section", "get_daily_note", "find_in_note"},
    "disabled": {name for name in SHARED if "canvas" not in name} - GRAPH - {
        "get_daily_note", "create_daily_note", "edit_note", "patch_note"},
    "renamed": LOCAL - {"get_note", "vault_reindex"} | {"recall"},
}


@pytest.mark.parametrize("profile", PROFILES)
async def test_mcp_discovery(setup, profile):
    work, _, data, start = setup
    expected = PROFILES[profile]
    shared = "list_vaults" in expected
    if profile == "disabled":
        data["features"].update(canvas=False, editing=False, graph=False, daily_notes=False)
    with ExitStack() as stack:
        if shared:
            service = stack.enter_context(start())
            server = build_shared_server(service, "user" if profile == "disabled" else profile)
        else:
            cfg = VaultMcpConfig(vault_path=str(work), db_path=str(work.parent / "db"),
                                 excluded_tags=frozenset({"private"}) if profile == "filtered" else frozenset(),
                                 tool_overrides={"get_note": ToolOverride(name="recall")} if profile == "renamed" else {},
                                 disabled_tools={"vault_reindex"} if profile == "renamed" else set())
            server = build_server(cfg, None, navigation_only=profile == "navigation")
            stack.callback(server._local_runtime.close)
        async with Client(server) as client:
            tools = await client.list_tools()
            assert sorted(t.name for t in tools) == sorted(expected)
            for tool in tools:
                name = "get_note" if tool.name == "recall" else tool.name
                props = INPUTS[name]
                if shared and name != "list_vaults":
                    props = dict(props, vault=OPTIONAL)
                actual = {k: input_contract(v) for k, v in tool.input_schema["properties"].items()}
                assert actual == {k: input_contract(v) for k, v in props.items()}, name
                assert set(tool.input_schema.get("required", [])) == {k for k, v in props.items() if "default" not in v}
                hints = tool.annotations
                flags = (name in READS, name in DESTRUCTIVE or name in UPDATES, name in UPDATES)
                assert (hints.read_only_hint, hints.destructive_hint, hints.idempotent_hint) == (
                    (True, None, None) if name == "list_vaults" else flags), name

            resources = {"obsidian://tags"} if "get_tags" in expected else set()
            if "get_daily_note" in expected:
                resources.add("obsidian://daily")
            templates = set() if profile == "bot" else {"obsidian://note/{path}"}
            if shared:
                templates |= {uri.replace("obsidian://", "obsidian://vault/{vault}/") for uri in resources | templates}
            assert {str(r.uri) for r in await client.list_resources()} == resources
            assert {r.uri_template for r in await client.list_resource_templates()} == templates
            if profile != "bot":
                reader = "recall" if profile == "renamed" else "get_note"
                result = await client.call_tool_mcp(reader, {"path": "Inbox.md", "cursor": None})
                assert result.is_error and json.loads(result.content[0].text)["code"] == "INVALID_ARGUMENT"
