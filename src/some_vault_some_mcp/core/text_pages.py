"""Wire-bounded pages for text reports, including single oversized lines."""

import hashlib

from .storage_identity import cursor_root
import re

from .note_source import EditError
from ..mcp.responses import fits, json_text, wire_size


def text_page(text, cursor, budget, scope):
    if cursor is None and len(text) <= budget and wire_size(text) <= budget:
        return text

    digest = hashlib.sha256(json_text([cursor_root.get(), scope]).encode())
    digest.update(text.encode())
    key = digest.hexdigest()[:32]
    start = 0
    if cursor is not None:
        match = re.fullmatch(r"([0-9a-f]{32})\.([1-9][0-9]{0,18})", cursor)
        if not match or match[1] != key or int(match[2]) >= len(text):
            raise EditError("INVALID_CURSOR", "Invalid or stale cursor. Restart without cursor.")
        start = int(match[2])

    def page(end):
        return {"text": text[start:end], "next_cursor": f"{key}.{end}" if end < len(text) else None}

    high = min(len(text), start + budget)
    if high == len(text) and fits(page(high), budget):
        return json_text(page(high))
    low = start
    while low + 1 < high:
        mid = (low + high) // 2
        if fits(page(mid), budget):
            low = mid
        else:
            high = mid
    if low == start:
        raise EditError("LIMIT_EXCEEDED", "Response budget too small to return a page.")
    return json_text(page(low))
