"""Count each tag once per readable note."""

from collections import Counter

from ..core.frontmatter import extract_all_tags
from ..core.note_source import json_text
from .results import bounded


def get_tags(ctx, args, uri):
    partial = False
    counts = Counter()
    for rel in ctx.paths():
        try:
            raw = ctx.read_sibling(rel)
            if raw is not None:
                counts.update(set(extract_all_tags(raw.decode())))
        except (OSError, UnicodeError):
            partial = True
    tags = sorted(counts, key=lambda t: (0 if args.get("sort_by") == "name" else -counts[t], t))
    items = [{"tag": t, "count": counts[t]} for t in tags]
    if uri and ctx.unfiltered_local:
        return json_text(items)
    return bounded(ctx, "tags", items, uri=uri, partial=partial)
