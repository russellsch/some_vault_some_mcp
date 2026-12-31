"""Fit tag and graph lists into the response budget."""

from ..core.note_source import json_text, wire_size


def bounded(ctx, key, items, *, uri=None, partial=False):
    result = {key: [], "total": len(items), "truncated": False}
    if partial:
        result["partial"] = True
    for item in items:
        result[key].append(item)
        if wire_size(json_text(result), uri=uri) > ctx.budget:
            result[key].pop()
            result["truncated"] = True
            break
    return result
