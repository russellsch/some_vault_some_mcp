"""Canvas reads, mutation arguments and ID receipts."""
import json

from ..core.canvas import find_edge, find_node, parse_canvas
from ..vault.paths import ensure_canvas_extension
from ..core.text_pages import text_page
from ..mcp.responses import json_text, wire_size
from . import mutations
from ..vault.storage import logical_path


def read_canvas(ctx, name, args, uri):
    rel = ensure_canvas_extension(logical_path(args["path"], local=ctx.unfiltered_local))
    data = parse_canvas(ctx.read(rel).decode())
    node, edge = args.get("node_id"), args.get("edge_id")
    if node is not None and edge is not None:
        raise ValueError("INVALID_ARGUMENT")
    scope = [name, rel, node, edge]
    item = find_node(data, node) if node is not None else find_edge(data, edge) if edge is not None else data
    if item is None:
        raise ValueError("NOT_FOUND")
    key = "node" if node is not None else "edge" if edge is not None else "canvas"
    report = json_text({key: item.model_dump(mode="json", by_alias=True, exclude_unset=True)})
    return json.loads(text_page(report, args.get("cursor"), ctx.budget, scope))


async def write_canvas(ctx, name, args, result):
    for field in ("nodes", "edges", "node_ids", "edge_ids"):
        if args.get(field) is not None:
            args[field] = json.loads(args[field])
            if not isinstance(args[field], list):
                raise ValueError("INVALID_ARGUMENT")
            if field.endswith("_ids") and (not args[field] or
                    any(not isinstance(v, str) or not v.strip() for v in args[field])):
                raise ValueError("INVALID_ARGUMENT")
            if field.endswith("_ids"):
                for value in args[field]:
                    value.encode("utf-8")
    if name in {"create_canvas", "add_canvas_node", "update_canvas_node"}:
        args["resolve_target"] = ctx.attachment
    if name == "create_canvas":
        args["blocked_suffixes"] = ctx.config.blocked_path_suffixes
    changed = await getattr(mutations, name)(ctx.root, **args)
    if isinstance(changed, dict) and "id" in changed:
        result["id"] = changed["id"]
    if name == "add_canvas_edge":
        result["id"] = changed
    if wire_size(json_text(result)) > ctx.budget:
        result.pop("id", None)
    return result
