"""Prepare one authorized graph per request and fit the result."""

from ..core.note_source import json_text, wire_size
from . import links
from .results import bounded


def _snapshot(ctx, name, args):
    partial = False
    supports_canvases = name in {"find_broken_links", "get_outlinks"}
    kinds = ctx.discovery_kinds() if supports_canvases else {}
    canvases = []
    images = [] if "image" in kinds else None
    md_candidates = set()
    media_suffixes = kinds.get("image", ())
    suffixes = (".md",) + kinds.get("canvas", ()) + media_suffixes
    for rel in ctx.paths(suffixes, action="discover"):
        lowered = rel.lower()
        if lowered.endswith(".md"):
            md_candidates.add(rel)
        elif lowered.endswith(".canvas"):
            canvases.append(rel)
        elif images is not None:
            images.append(rel)
    if "path" in args:
        rel = ctx.resolve(args["path"])
        args["path"] = rel
        md_candidates.add(rel)
    paths = []
    contents = {}
    for rel in sorted(md_candidates):
        actions = ctx.actions(rel)
        if "discover" not in actions:
            if rel == args.get("path"):
                raise ValueError("NOT_FOUND")
            continue
        if "read" in actions:
            try:
                raw = ctx.read(rel) if rel == args.get("path") else ctx.read_sibling(rel)
                if raw is None:
                    continue
                contents[rel] = raw.decode().replace("\r\n", "\n").replace("\r", "\n")
            except (OSError, UnicodeError):
                if rel == args.get("path"):
                    raise ValueError("LIMIT_EXCEEDED") from None
                partial = True
        paths.append(rel)
    return links.GraphSnapshot(paths, contents, canvases, images, partial)


def query_graph(ctx, name, args):
    graph = _snapshot(ctx, name, args)
    if name == "find_broken_links":
        limit = args.pop("max_results", 200)
        report = {"results": [], "truncated": False}
        if graph.partial:
            report["partial"] = True
        size = wire_size(json_text(report))
        envelope = wire_size("")
        for entry in links.iter_broken_links(graph, **args):
            if len(report["results"]) >= limit:
                report["truncated"] = True
                return report
            size += wire_size(json_text(entry)) - envelope + bool(report["results"])
            if size > ctx.budget:
                report["truncated"] = True
                return report
            report["results"].append(entry)
        report["total"] = len(report["results"])
        if wire_size(json_text(report)) > ctx.budget:
            report.pop("total")
        return report
    if name == "get_outlinks":
        args["budget"] = ctx.budget
    result = getattr(links, name)(graph, **args)
    if isinstance(result, list):
        return bounded(ctx, "results", result, partial=graph.partial)
    if graph.partial:
        result["partial"] = True
    return result
