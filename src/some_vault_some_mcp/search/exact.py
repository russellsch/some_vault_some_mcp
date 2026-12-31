"""Scan visible notes for literal matches and byte spans."""

import hashlib
import re

from ..core.note_source import EditError
from .live import _Unavailable, _check_cancelled
from .ranking import _Best

_LINES = re.compile(r"[^\r\n]*(?:\r\n?|\n|\Z)")
_CANCEL_INTERVAL = 256


def _original_span(line, start, end, sensitive):
    # lower() can expand a code point (İ). Keep complete original characters.
    if sensitive or line.isascii():
        return start, end
    pos = 0
    first = None
    for i, char in enumerate(line):
        pos += len(char.lower())
        if first is None and pos > start:
            first = i
        if pos >= end:
            return first, i + 1
    raise ValueError("Invalid lower-case span")


def _exact_hit(ctx, path, raw, text, needle, sensitive, cancelled):
    count = offset = 0
    previews = []
    width = min(300, ctx.budget // 4)
    for number, match in enumerate(_LINES.finditer(text), 1):
        if number % _CANCEL_INTERVAL == 0:
            _check_cancelled(cancelled)
        line = match[0].rstrip("\r\n")
        position = (line if sensitive else line.lower()).find(needle)
        if position >= 0:
            count += 1
            if count <= 20:
                first, last = _original_span(line, position, position + len(needle), sensitive)
                start = offset + len(line[:first].encode())
                end = start + len(line[first:last].encode())
                left = min(max(0, len(line) - width), max(0, first - width // 3))
                right = min(len(line), left + width)
                snippet = line[left:right]
                leading = min(first - left, len(snippet) - len(snippet.lstrip()))
                entry = {"line": number, "preview": snippet[leading:].rstrip(),
                         "_match_start_byte": start, "_match_end_byte": end,
                         "_hit_offset": first - left - leading}
                if left or right < len(line):
                    entry["clipped"] = True
                previews.append(entry)
        if count < 20:
            offset += len(match[0].encode())
    if not count:
        return None
    hit = {"vault": ctx.vault, "path": path, "matches": previews,
           "_matching_lines": count, "_digest": hashlib.sha256(raw).hexdigest()}
    if count > len(previews):
        hit["matching_lines"] = count
    return hit


def _exact_vault(ctx, cancelled, filters, needle, sensitive, wildcard, top_k):
    if not ctx.available:
        raise _Unavailable("offline")
    paths, uncertain, skipped = filters.inventory(ctx, cancelled)
    best = _Best(top_k)
    for path in paths:
        _check_cancelled(cancelled)
        try:
            note = filters.live(ctx, path)
        except (OSError, UnicodeError, EditError):
            skipped.add(path)
            continue
        if note is not None and (hit := _exact_hit(ctx, path, *note, needle, sensitive, cancelled)):
            rank = -hit["_matching_lines"] if wildcard else 0
            best.add((rank, ctx.vault, path, hit["matches"][0]["_match_start_byte"]), hit)
    if not ctx.available:
        raise _Unavailable("offline")
    return best, bool(uncertain or skipped)
