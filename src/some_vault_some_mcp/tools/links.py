"""Link/graph tools: backlinks, outlinks, orphans, broken links, graph neighbors."""

from collections import deque
from collections.abc import Sequence
from heapq import merge
from operator import itemgetter

from some_vault_some_mcp.core.note_source import json_text, wire_size
from some_vault_some_mcp.core.paths import resolve_note_path
from some_vault_some_mcp.core.wikilinks import (
    CanvasIndex,
    ImageIndex,
    build_alias_map,
    build_canvas_index,
    extract_wikilinks,
    image_target,
    iter_markdown_images,
    iter_wikilinks,
    resolve_wikilink,
)

_MAX_IMAGE_CANDIDATES = 16
# Discoverable Markdown paths and the subset whose contents the caller can read.
_GraphInput = tuple[list[str], dict[str, str]]


def _located_links(content: str):
    line = 1
    previous = line_start = 0
    for offset, link in iter_wikilinks(content):
        crossed = content.count("\n", previous, offset)
        if crossed:
            line += crossed
            line_start = content.rfind("\n", previous, offset) + 1
        previous = offset
        yield (line, offset - line_start), link


def get_backlinks(graph: _GraphInput, path: str) -> list[dict]:
    """Return list of {source, line, context} for notes linking to path."""
    all_notes, contents = graph
    alias_map = build_alias_map(all_notes, contents)
    target = resolve_note_path(path, all_notes)
    if target is None:
        return []

    results = []
    for note in all_notes:
        if note == target:
            continue
        content = contents.get(note, "")
        lines = content.split("\n")
        last_match = None
        for (line, _), link in _located_links(content):
            if line == last_match:
                continue
            target_base = link["target"].split("#")[0].strip()
            if resolve_wikilink(target_base, note, all_notes, alias_map) == target:
                results.append({"source": note, "line": line, "context": lines[line - 1].strip()})
                last_match = line
    return results


def _is_canvas_target(target_base: str) -> bool:
    return target_base.split("^", 1)[0].strip().lower().endswith(".canvas")


def _canvas_loader(all_notes: Sequence[str], canvases: Sequence[str] | None):
    if canvases is None:
        return lambda _target_base: None
    index: CanvasIndex | None = None

    def get(target_base: str) -> CanvasIndex | None:
        nonlocal index
        if not _is_canvas_target(target_base):
            return None
        if index is None:
            index = build_canvas_index(canvases, all_notes)
        return index

    return get


def _outbound_links(content, note, all_notes, alias_map, canvas_for, image_index):
    located = _located_links(content)
    if image_index is not None:
        located = merge(located, iter_markdown_images(content), key=itemgetter(0))
    for (line, _), link in located:
        target_base = link["target"].split("#", 1)[0].strip()
        if not target_base:
            continue
        if image_index is not None:
            markdown = "image_target" in link
            target = link["image_target"] if markdown else image_target(link["target"])
            if target is not None:
                candidates = image_index.candidates(
                    target, note, markdown=markdown, limit=_MAX_IMAGE_CANDIDATES + 1,
                )
                resolved = candidates[0] if len(candidates) == 1 else None
                extras = {}
                if len(candidates) > 1:
                    extras["candidates"] = candidates[:_MAX_IMAGE_CANDIDATES]
                    if len(candidates) > _MAX_IMAGE_CANDIDATES:
                        extras["candidates_truncated"] = True
                if link["display_text"]:
                    extras["display_text"] = link["display_text"]
                yield line, link, resolved, extras
                continue
        resolved = resolve_wikilink(target_base, note, all_notes, alias_map, canvas_for(target_base))
        yield line, link, resolved, {}


def get_outlinks(
    graph: _GraphInput,
    path: str,
    *,
    canvases: Sequence[str] | None = None,
    images: Sequence[str] | None = None,
    budget: int | None = None,
) -> dict:
    """Return outgoing links; optional image paths must already be discoverable."""
    all_notes, contents = graph
    alias_map = build_alias_map(all_notes, contents)

    target = resolve_note_path(path, all_notes)
    if target is None:
        raise FileNotFoundError(f"Note not found: {path}")

    content = contents.get(target, "")
    canvas_for = _canvas_loader(all_notes, canvases)
    image_index = ImageIndex(images) if images is not None else None

    result = {"valid": [], "broken": [], "embeds": []}
    if budget is not None:
        size = wire_size(json_text(result))
        envelope = wire_size("")

    for _, link, resolved, extras in _outbound_links(
        content, target, all_notes, alias_map, canvas_for, image_index,
    ):
        entry = {
            "target": link["target"],
            "resolved_path": resolved,
            "is_valid": resolved is not None,
            "is_embed": link["is_embed"],
            **extras,
        }
        group = "embeds" if link["is_embed"] else "valid" if resolved else "broken"
        if budget is not None:
            # Each entry adds its escaped JSON and a comma if the array is nonempty.
            size += wire_size(json_text(entry)) - envelope + bool(result[group])
            if size > budget:
                raise ValueError("LIMIT_EXCEEDED")
        result[group].append(entry)

    return result


def find_orphans(
    graph: _GraphInput,
    include_outlinks_check: bool = True,
    max_results: int = 200,
) -> dict:
    """Find notes with no connections."""
    all_notes, contents = graph
    alias_map = build_alias_map(all_notes, contents)

    outlinks_map: dict[str, set[str]] = {n: set() for n in all_notes}
    backlinks_map: dict[str, set[str]] = {n: set() for n in all_notes}

    for note in all_notes:
        content = contents.get(note, "")
        for link in extract_wikilinks(content):
            target_base = link["target"].split("#")[0].strip()
            if not target_base:
                continue
            resolved = resolve_wikilink(target_base, note, all_notes, alias_map)
            if resolved:
                outlinks_map[note].add(resolved)
                backlinks_map.setdefault(resolved, set()).add(note)

    fully_isolated = []
    no_backlinks = []
    no_outlinks = []

    for note in all_notes:
        if note not in contents:
            continue
        has_back = bool(backlinks_map.get(note))
        has_out = bool(outlinks_map.get(note))
        if not has_back and not has_out:
            fully_isolated.append(note)
        elif not has_back:
            no_backlinks.append(note)
        elif not has_out and include_outlinks_check:
            no_outlinks.append(note)

    remaining = max_results
    capped_iso = fully_isolated[:remaining]
    remaining -= len(capped_iso)
    capped_nob = no_backlinks[:max(0, remaining)]
    remaining -= len(capped_nob)
    capped_noo = (no_outlinks[:max(0, remaining)] if include_outlinks_check else [])

    return {
        "fully_isolated": capped_iso,
        "fully_isolated_total": len(fully_isolated),
        "no_backlinks": capped_nob,
        "no_backlinks_total": len(no_backlinks),
        "no_outlinks": capped_noo if include_outlinks_check else [],
        "no_outlinks_total": len(no_outlinks) if include_outlinks_check else 0,
        "total_notes": len(contents),
    }


def iter_broken_links(
    graph: _GraphInput,
    folder: str | None = None,
    *,
    canvases: Sequence[str] | None = None,
    images: Sequence[str] | None = None,
):
    all_notes, contents = graph
    alias_map = build_alias_map(all_notes, contents)

    scan_notes = all_notes
    if folder:
        scan_notes = [n for n in all_notes if n.startswith(folder.rstrip("/") + "/") or n == folder]

    canvas_for = _canvas_loader(all_notes, canvases)
    image_index = ImageIndex(images) if images is not None else None
    for note in scan_notes:
        content = contents.get(note, "")
        for line_num, link, resolved, extras in _outbound_links(
            content, note, all_notes, alias_map, canvas_for, image_index,
        ):
            if not resolved:
                extras.pop("display_text", None)
                yield {"source_path": note, "target_link": link["target"], "line": line_num, **extras}


def get_graph_neighbors(
    graph: _GraphInput,
    path: str,
    depth: int = 1,
    direction: str = "both",
) -> list[dict]:
    """BFS traversal of the wikilink graph from a starting note."""
    all_notes, contents = graph
    alias_map = build_alias_map(all_notes, contents)

    start = resolve_note_path(path, all_notes)
    if start is None:
        raise FileNotFoundError(f"Note not found: {path}")

    # Build outlinks and backlinks maps
    outlinks: dict[str, set[str]] = {n: set() for n in all_notes}
    backlinks: dict[str, set[str]] = {n: set() for n in all_notes}
    for note in all_notes:
        content = contents.get(note, "")
        for link in extract_wikilinks(content):
            target_base = link["target"].split("#")[0].strip()
            if not target_base:
                continue
            resolved = resolve_wikilink(target_base, note, all_notes, alias_map)
            if resolved:
                outlinks[note].add(resolved)
                backlinks.setdefault(resolved, set()).add(note)

    # BFS
    visited: dict[str, dict] = {start: {"path": start, "depth": 0, "direction": "both"}}
    queue = deque([(start, 0)])

    while queue:
        current, cur_depth = queue.popleft()
        if cur_depth >= depth:
            continue
        neighbors = []
        if direction in ("outbound", "both"):
            for t in outlinks.get(current, set()):
                neighbors.append((t, "outbound"))
        if direction in ("inbound", "both"):
            for s in backlinks.get(current, set()):
                neighbors.append((s, "inbound"))
        for neighbor_path, dir_ in neighbors:
            if neighbor_path not in visited:
                visited[neighbor_path] = {
                    "path": neighbor_path,
                    "depth": cur_depth + 1,
                    "direction": dir_,
                }
                if neighbor_path in contents:
                    queue.append((neighbor_path, cur_depth + 1))

    # Remove start from results
    del visited[start]

    return sorted(visited.values(), key=lambda x: (x["depth"], x["path"]))
