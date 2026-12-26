"""Live literal lookup and conservative, revision-local Markdown sections."""

import base64
import hashlib

from .storage_identity import cursor_root
import re
from array import array
from bisect import bisect_right
from collections.abc import Iterator
from typing import NamedTuple

from markdown_it.rules_block.html_block import HTML_SEQUENCES

from .note_source import (MAX_ARGUMENT_BYTES, MIN_RESPONSE, WIRE_REV_DIGEST_RE, EditError,
                          NoteLimits, Snapshot, fits, json_text, read_snapshot, resolve_read_path,
                          verify_revision, wire_digest, wire_revision, wire_size)


class _Heading(NamedTuple):
    start: int
    line: int
    level: int
    section_id: str
    titles: tuple[str, ...]

    def breadcrumb(self, limit: int) -> str | None:
        if sum(map(len, self.titles)) <= limit:
            return " > ".join(self.titles)
        return None


_BREAK = re.compile(rb"\r\n?|\n")
_ATX = re.compile(rb" {0,3}(#{1,6})(?=[ \t]|$)")
_FENCE = re.compile(rb"([ \t]*)(`{3,}|~{3,})")
_CONTAINER = re.compile(rb"(?:[ \t]*(?:>|[-+*][ \t]|[0-9]+[.)][ \t]))+[ \t]*")
_LIST = re.compile(rb" {0,3}(?:[-+*]|[0-9]+[.)])(?:[ \t]|$)")


def _unsupported():
    return EditError("UNSUPPORTED_STRUCTURE", "Cannot identify Markdown sections reliably.")


def _headings(snapshot: Snapshot) -> Iterator[_Heading]:
    raw, start = snapshot.raw, snapshot.body_start
    line = 1 + raw.count(b"\n", 0, start)
    fence = b""
    parents = []
    ordinal = 0
    paragraph = in_list = False
    while start < len(raw):
        separator = _BREAK.search(raw, start)
        text = raw[start:separator.start() if separator else len(raw)]
        offset, number = start, line
        start = separator.end() if separator else len(raw)
        line += 1
        delimiter = _FENCE.match(text)
        if delimiter:
            indent, markers = delimiter.groups()
            if len(indent) > 3 or b"\t" in indent:
                raise _unsupported()
            tail = text[delimiter.end():]
            if fence:
                if markers.startswith(fence) and not tail.strip(b" \t"):
                    fence = b""
            else:
                if (in_list and indent) or (markers.startswith(b"`") and b"`" in tail):
                    raise _unsupported()
                fence = markers
                paragraph = in_list = False
            continue
        if fence:
            continue
        container = _CONTAINER.match(text)
        candidate = text[container.end():] if container else text.lstrip(b" \t")
        if container and candidate.startswith((b"```", b"~~~")):
            raise _unsupported()
        # A block can hide apparent headings and fences. Never assign it section IDs.
        if candidate.startswith(b"<"):
            line_text = candidate.decode().replace("\0", "\ufffd")  # MarkdownIt normalizes NUL.
            if any(opener.match(line_text) for opener, _, _ in HTML_SEQUENCES):
                raise _unsupported()
        if paragraph and re.fullmatch(rb" {0,3}(?:=+|-+)[ \t]*", text):
            raise _unsupported()
        if _LIST.match(text):
            in_list = True
        heading = _ATX.match(text)
        paragraph = not heading and bool(text.strip(b" \t"))
        if heading:
            # A lazy list continuation can be flush left. Only a definite
            # top-level block lets us forget the preceding list.
            if text.startswith(b"#"):
                in_list = False
            level = len(heading[1])
            title = text[heading.end():].rstrip(b" \t")
            without_hashes = title.rstrip(b"#")
            if without_hashes.endswith((b" ", b"\t")):
                title = without_hashes
            while parents and parents[-1][0] >= level:
                parents.pop()
            parents.append((level, title.strip(b" \t").decode()))
            ordinal += 1
            yield _Heading(offset, number, level, f"s-{ordinal:04d}", tuple(t for _, t in parents))
    if fence:
        raise _unsupported()


def section_range(snapshot: Snapshot, section: str | None, section_id: str | None,
                  expected_revision: str | None) -> tuple[int, int]:
    selector = section if section is not None else section_id
    if (section is not None and section_id is not None) or not isinstance(selector, str) or not selector.strip():
        raise EditError("INVALID_ARGUMENT", "Supply one nonempty section selector.")
    if section_id and expected_revision is None:
        raise EditError("INVALID_ARGUMENT", "A section ID requires expected_revision.")
    if expected_revision is not None:
        verify_revision(expected_revision, snapshot.revision)
    found = None
    end = None
    candidates = []
    prefix_ends = [0]
    for heading in _headings(snapshot):
        if found and end is None and heading.level <= found.level:
            end = heading.start
        if len(candidates) == 2:
            continue  # Still validate the remaining structure.
        if section_id is not None:
            matches = section_id == heading.section_id
        else:
            # Compare each ancestor once, even for a huge title with many children.
            depth = len(heading.titles)
            del prefix_ends[depth:]
            title = heading.titles[-1]
            component = (" > " if depth > 1 else "") + title
            offset = prefix_ends[-1]
            if offset >= 0 and selector.startswith(component, offset):
                offset += len(component)
            else:
                offset = -1
            prefix_ends.append(offset)
            matches = selector == title or offset == len(selector)
        if matches:
            found = heading
            candidate = {"section_id": heading.section_id, "line": heading.line}
            breadcrumb = heading.breadcrumb(512)
            if breadcrumb is not None and fits({"breadcrumb": breadcrumb}, 2048):
                candidate["breadcrumb"] = breadcrumb
            candidates.append(candidate)
    if not found:
        raise EditError("NO_MATCH", "No such section. Check the current headings.")
    if len(candidates) > 1:
        raise EditError("AMBIGUOUS_MATCH", "Choose a section ID and revision.",
                        current_revision=wire_revision(snapshot.revision), candidates=candidates)
    return found.start, end if end is not None else len(snapshot.raw)


def _matches(raw: bytes, query: str, sensitive: bool, start: int) -> Iterator[tuple[int, int]]:
    if sensitive or raw.isascii():
        needle = (query if sensitive else query.casefold()).encode()
        source = raw if sensitive else raw.lower()
        while (pos := source.find(needle, start)) >= 0:
            yield pos, pos + len(needle)
            start = pos + 1
        return

    # Track folded character offsets lazily, without a per-character Python map.
    text = raw[start:].decode()
    folded, needle = text.casefold(), query.casefold()
    byte, index = start, 0
    pos = 0
    chars = iter(text)
    while (pos := folded.find(needle, pos)) >= 0:
        # A hit can start or end within a fold such as ß -> ss. Emit one
        # complete span per original start, so a byte cursor never repeats it.
        while index <= pos:
            char = next(chars)
            first = byte
            index += len(char.casefold())
            byte += len(char.encode())
        end, length = byte, index
        if length < pos + len(needle):
            for char in raw[byte:byte + 4 * len(needle)].decode(errors="ignore"):
                length += len(char.casefold())
                end += len(char.encode())
                if length >= pos + len(needle):
                    break
        yield first, end
        pos = index


def _hints(snapshot: Snapshot, spans: list[tuple[int, int]]) -> dict[int, _Heading]:
    raw = snapshot.raw
    if b"#" not in raw or re.search(rb"\r(?!\n)", raw):
        return {}
    hints = {}
    previous = None
    i = 0
    try:
        for heading in _headings(snapshot):
            while i < len(spans) and spans[i][0] < heading.start:
                a, b = spans[i]
                if previous and b <= heading.start:
                    hints[a] = previous
                i += 1
            previous = heading
    except EditError:
        return {}
    if previous:
        hints.update((a, previous) for a, _ in spans[i:])
    return hints


def find_in_note(vault_path: str, path: str, query: str, *, context_lines: int = 3,
                 case_sensitive: bool = False, cursor: str | None = None,
                 max_bytes: int | None = None, limits: NoteLimits = NoteLimits(), snapshot=None) -> dict:
    budget = limits.response if max_bytes is None else max_bytes
    if type(budget) is not int or not MIN_RESPONSE <= budget <= limits.response:
        raise EditError("INVALID_PAGE_BUDGET", f"Use a page budget of {MIN_RESPONSE} to {limits.response} bytes.")
    if (type(context_lines) is not int or context_lines < 0 or type(case_sensitive) is not bool
            or not isinstance(query, str) or not query or "\0" in query):
        raise EditError("INVALID_ARGUMENT", "Provide a literal query and nonnegative line context.")
    if len(query) > budget:
        raise EditError("LIMIT_EXCEEDED", "Use a shorter query.")
    try:
        digest = hashlib.sha256(cursor_root.get().encode() + query.encode()).hexdigest()
    except UnicodeError:
        raise EditError("INVALID_ARGUMENT", "Use a UTF-8 query.") from None
    if snapshot is None:
        if cursor is None:
            path = resolve_read_path(vault_path, path)
        snapshot = read_snapshot(vault_path, path, limits=limits)
    raw = snapshot.raw
    key = base64.urlsafe_b64encode(snapshot.path.encode()).decode().rstrip("=")
    rev_digest = wire_digest(snapshot.revision)
    prefix = f"v1.{key}.{digest}.{int(case_sensitive)}.{context_lines:x}.{budget}."
    start = 0
    invalid = EditError("INVALID_CURSOR", "Use the continuation from this lookup.")
    if cursor is not None:
        if not isinstance(cursor, str) or len(cursor) > budget or not cursor.startswith(prefix):
            raise invalid
        parsed = re.fullmatch(rf"({WIRE_REV_DIGEST_RE})\.([1-9][0-9]{{0,18}})", cursor[len(prefix):], re.ASCII)
        if not parsed:
            raise invalid
        if parsed[1] != rev_digest:
            raise EditError("STALE_REVISION", "The note changed.", current_revision=wire_revision(snapshot.revision))
        start = int(parsed[2])
        if start >= len(raw) or raw[start] & 0xC0 == 0x80:
            raise invalid
    result = dict(kind="note_matches", resolved_path=snapshot.path, revision=wire_revision(snapshot.revision),
                  query=query, matches=[], next_cursor=None, truncated=False)
    used = wire_size(json_text(result))
    if used > budget:
        raise EditError("LIMIT_EXCEEDED", "Use a shorter query or a larger page budget.")
    # Count the minimum item overhead and the mandatory complete match.
    # The first item beyond the budget supplies the next cursor.
    spans = []
    remaining = budget
    for a, b in _matches(raw, query, case_sensitive, start):
        spans.append((a, b))
        remaining -= 100 + b - a
        if remaining < 0:
            break
    if cursor is not None and (not spans or spans[0][0] != start):
        raise invalid
    if not spans:
        return result
    lines = array("I" if len(raw) < 2**32 else "Q", [0])
    lines.extend(m.end() for m in _BREAK.finditer(raw))
    # Optional hints require parsing every line again, even for a single heading.
    hints = _hints(snapshot, spans) if len(lines) <= 4096 else {}
    lines.append(len(raw))
    for i, (a, b) in enumerate(spans):
        line = bisect_right(lines, a) - 1
        last = bisect_right(lines, b - 1) - 1
        left = lines[max(0, line - context_lines)]
        right = lines[min(len(lines) - 1, last + context_lines + 1)]
        match = dict(line=line + 1, page_start_byte=lines[line],
                     match_range=dict(start_byte=a, end_byte=b),
                     editable=snapshot.editable and a >= snapshot.body_start
                     and not (raw[a:a+1] == b"\n" and a and raw[a-1] == 13)
                     and raw[b-1:b+1] != b"\r\n")
        previous = result["next_cursor"]
        result["next_cursor"] = (f"{prefix}{rev_digest}.{spans[i+1][0]}"
                                 if i + 1 < len(spans) else None)
        result["matches"].append(match)
        if heading := hints.get(a):
            breadcrumb = heading.breadcrumb(budget)
            if breadcrumb is not None:
                match.update(section_id=heading.section_id, breadcrumb=breadcrumb)
        radius = min(budget, max(a - left, right - b))
        while True:
            lo, hi = max(left, a - radius), min(right, b + radius)
            while lo < a and raw[lo] & 0xC0 == 0x80:
                lo += 1
            while hi < len(raw) and raw[hi] & 0xC0 == 0x80:
                hi -= 1
            match.update(snippet_start_byte=lo, snippet=raw[lo:hi].decode(),
                         clipped=lo != left or hi != right)
            # The ASCII cursor replaces null with two escaped quotes plus its
            # text. Count each escaped match once instead of all prior matches.
            cost = len(json_text(json_text(match)).encode()) - 2 + int(i > 0)
            if used + cost + len(result["next_cursor"] or "") <= budget:
                used += cost
                break
            if radius:
                radius //= 2
            elif "breadcrumb" in match:
                del match["breadcrumb"], match["section_id"]
            elif i:
                result["matches"].pop()
                result["next_cursor"] = previous
                _check_continuation(result, path, raw, spans[i:], remaining < 0,
                                    case_sensitive, budget)
                return result
            else:
                raise EditError("INVALID_PAGE_BUDGET", "Use a shorter query or a larger page budget.")
    return result


def _check_continuation(result, path, raw, remaining, more_possible, case_sensitive, budget):
    # Reserve the widest offsets for both sending and replaying the cursor.
    width = len(raw)
    cursor = result["next_cursor"].rsplit(".", 1)[0] + f".{width}"
    query = result["query"]
    if len(path.encode()) + len(query.encode()) + len(cursor) > MAX_ARGUMENT_BYTES:
        raise EditError("LIMIT_EXCEEDED", "Use a shorter query to leave room for the cursor.")
    match = dict(line=width, page_start_byte=width, snippet_start_byte=width,
                 match_range=dict(start_byte=width, end_byte=width),
                 editable=False, clipped=False, snippet="")
    worst = dict(result, matches=[match], next_cursor=cursor)
    error = EditError("INVALID_PAGE_BUDGET", "Use a shorter query or a larger page budget.")
    if case_sensitive or raw.isascii():
        remaining = remaining[:1]  # Every spelling has the same encoded size.
    else:
        # A folded character costs at most seven bytes after double escaping.
        folded = query.casefold()
        if fits(worst, budget - 7 * len(folded)):
            return
        if more_possible:
            # Bound unseen spellings without rescanning every overlapping hit.
            extra = {}
            for char in set(raw.decode()):
                if not char.isascii():
                    for key in char.casefold():
                        extra[key] = max(extra.get(key, 0), len(char.encode()) - len(key.encode()))
            match["snippet"] = folded
            if not fits(worst, budget - sum(extra.get(c, 0) for c in folded)):
                raise error
            return
    for start, end in remaining:
        match["snippet"] = raw[start:end].decode()
        if not fits(worst, budget):
            raise error
