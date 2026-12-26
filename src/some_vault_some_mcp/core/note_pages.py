"""Revision-bound byte pages and heading ranges for live Markdown snapshots."""

import base64
import hashlib

from .storage_identity import cursor_root
import re
from datetime import datetime

from .note_navigation import _headings, _unsupported
from .note_source import (MIN_RESPONSE, WIRE_REV_DIGEST_RE, EditError, Snapshot, body_offset,
                          fits, json_text, verify_revision, wire_digest, wire_revision, wire_size)


def invalid_cursor():
    return EditError("INVALID_CURSOR", "Use the matching continuation and the returned path.")


def _token(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def parse_cursor(cursor):
    if cursor is None:
        return None
    # Cursor fields are positioning hints. Every field is checked against live data.
    match = re.fullmatch(
        rf"p1\.([\w-]{{22}})\.({WIRE_REV_DIGEST_RE})\.([0-9]{{1,19}})\.([0-9]{{1,19}})\.([0-9]{{14}})?",
        cursor, re.ASCII,
    )
    if not match:
        raise invalid_cursor()
    binding, revision, pos, budget, clock = match.groups()
    if clock:
        try:
            datetime.strptime(clock, "%Y%m%d%H%M%S")
        except ValueError:
            raise invalid_cursor() from None
    return binding, revision, int(pos), int(budget), clock


def _prefix(note, mode, section_id, descendants, clock, budget):
    scope = json_text([cursor_root.get(), mode, note.path, section_id, descendants, clock, budget]).encode()
    binding = _token(hashlib.sha256(scope).digest()[:16])
    digest = wire_digest(note.revision)
    return binding, digest


def _budget_error():
    return EditError("INVALID_PAGE_BUDGET", "Use a larger page budget or a shorter path.")


def _sections(note, offset, count, selected=None):
    """Validate the entire structure, retaining only requested descriptors."""
    raw = note.raw
    if re.search(rb"\r(?!\n)", raw):
        raise _unsupported()
    try:
        body_offset(raw)
    except EditError:
        raise _unsupported() from None
    saved, parents = [], []
    index = 0
    previous = None

    def add(start, line, level, sid, titles):
        nonlocal index, previous
        if previous is not None:
            previous["own_range"]["end_byte"] = start
            previous["end_line"] = line - 1
        while parents and parents[-1]["level"] >= level:
            parents.pop()["hierarchy_end_byte"] = start
        previous = None
        if (selected == sid if selected else offset <= index < offset + count):
            previous = dict(section_id=sid, level=level, start_line=line,
                            own_range=dict(start_byte=start), titles=titles)
            saved.append(previous)
            parents.append(previous)
        index += 1

    for h in _headings(note):
        if index == 0 and h.start > note.body_start:
            add(note.body_start, 1 + raw.count(b"\n", 0, note.body_start), 7, "preamble", ("Preamble",))
        add(h.start, h.line, h.level, h.section_id, h.titles)
    if index == 0 and note.body_start < len(raw):
        add(note.body_start, 1 + raw.count(b"\n", 0, note.body_start), 7, "preamble", ("Preamble",))
    if previous is not None:
        previous["own_range"]["end_byte"] = len(raw)
        previous["end_line"] = raw.count(b"\n") + int(not raw.endswith(b"\n"))
    for item in parents:
        item["hierarchy_end_byte"] = len(raw)
    for item in saved:
        if item["section_id"] == "preamble":
            item["level"] = 0
    return saved, index


def _outline(note, pos, cursor_for, budget):
    sections, total = _sections(note, pos, budget // 100 + 1)
    if pos and pos >= total:
        raise invalid_cursor()
    result = dict(kind="note_outline", resolved_path=note.path, revision=wire_revision(note.revision),
                  sections=[], next_cursor=None)
    if not fits(result, budget):
        raise _budget_error()
    for i, item in enumerate(sections, pos + 1):
        titles = item.pop("titles")
        old_cursor = result["next_cursor"]
        result["next_cursor"] = cursor_for(i) if i < total else None
        result["sections"].append(item)
        # Never materialize a huge parent breadcrumb for each descendant.
        if sum(map(len, titles)) <= budget:
            item.update(heading=titles[-1], breadcrumb=" > ".join(titles))
            if fits(result, budget):
                continue
            del item["heading"], item["breadcrumb"]
        item["clipped"] = True
        if not fits(result, budget):
            result["sections"].pop()
            if not result["sections"]:
                raise _budget_error()
            result["next_cursor"] = old_cursor
            break
    if result["next_cursor"]:
        # A clipped descriptor must also fit when IDs and offsets grow wider.
        width = len(note.raw)
        smallest = dict(section_id=f"s-{total:04d}", level=6, start_line=width,
                        own_range=dict(start_byte=width, end_byte=width), end_line=width,
                        hierarchy_end_byte=width, clipped=True)
        if not fits(dict(result, sections=[smallest], next_cursor=cursor_for(total)), budget):
            raise _budget_error()
    return result


def page(note: Snapshot, *, mode="note", parsed=None, start_byte=None, expected_revision=None,
         max_bytes=None, section_id=None, descendants=False, clock=None, date=None,
         read_tools=(), uri=None, can_edit=True):
    budget = parsed[3] if parsed else note.limits.response if max_bytes is None else max_bytes
    binding, digest = _prefix(note, mode, section_id, descendants, clock, budget)
    pos = 0 if start_byte is None else start_byte
    if parsed:
        key, saved, pos, budget, saved_clock = parsed
        if (start_byte is not None or expected_revision is not None or key != binding
                or saved_clock != clock or (max_bytes is not None and max_bytes != budget)
                or not MIN_RESPONSE <= budget <= note.limits.response):
            raise invalid_cursor()
        if saved != digest:
            raise EditError("STALE_REVISION", "The note changed.", current_revision=wire_revision(note.revision))
    elif expected_revision is not None:
        verify_revision(expected_revision, note.revision)
    elif start_byte is not None or mode == "section":
        raise EditError("INVALID_ARGUMENT", "Supply expected_revision from a read or outline.")
    if not MIN_RESPONSE <= budget <= note.limits.response:
        raise _budget_error()

    def cursor_for(position):
        return f"p1.{binding}.{digest}.{position}.{budget}.{clock or ''}"

    if mode == "outline":
        return _outline(note, pos, cursor_for, budget)
    raw = note.raw
    lo, end = 0, len(raw)
    if mode == "section":
        if not section_id:
            raise EditError("INVALID_ARGUMENT", "Supply a section ID.")
        sections, _ = _sections(note, 0, 1, section_id)
        if not sections:
            raise EditError("NO_MATCH", "No such section on this revision.")
        item = sections[0]
        lo = item["own_range"]["start_byte"]
        end = item["hierarchy_end_byte"] if descendants else item["own_range"]["end_byte"]
        if not parsed:
            pos = lo
    if (not lo <= pos <= end or (parsed and (pos <= lo or pos == end))
            or (pos < len(raw) and raw[pos] & 0xc0 == 0x80)):
        if parsed:
            raise invalid_cursor()
        raise EditError("INVALID_ARGUMENT", "Use a UTF-8 byte boundary within the note.")

    def within_line(i):
        return 0 < i < len(raw) and raw[i-1] != 10 and (raw[i-1] != 13 or raw[i] == 10)

    def boundary(i):
        while i > pos and i < len(raw) and raw[i] & 0xc0 == 0x80:
            i -= 1
        if i > pos and raw[i-1:i+1] == b"\r\n":
            i -= 1
        return i

    compact_next = {"resolved_path": note.path}
    if date is not None:
        compact_next["date"] = date
    compact_next.update(
        source_bytes=len(raw),
        range=dict(start_byte=end, end_byte=end),
        content="\x01",
        continued_line_start=True,
        continued_line_end=True,
        next_cursor=cursor_for(end),
    )

    wire_rev = wire_revision(note.revision)
    compact = uri is None and mode in ("note", "daily")
    if compact:
        if parsed is None and start_byte is None and end - pos <= budget:
            complete = {"resolved_path": note.path}
            if date is not None:
                complete["date"] = date
            if can_edit:
                complete["revision"] = wire_rev
            complete["content"] = raw.decode()
            if wire_size(json_text(complete)) <= budget:
                return complete

        def build(stop, *, worst_end=False):
            item = {"resolved_path": note.path}
            if date is not None:
                item["date"] = date
            if parsed is None:
                item["revision"] = wire_rev
            item["source_bytes"] = len(raw)
            item["range"] = dict(start_byte=pos, end_byte=stop)
            item["content"] = raw[pos:stop].decode()
            if within_line(pos):
                item["continued_line_start"] = True
            if (worst_end and stop < end) or within_line(stop):
                item["continued_line_end"] = True
            if stop < end:
                item["next_cursor"] = cursor_for(stop)
            return item

        if (parsed is not None or start_byte is not None) and end - pos <= budget:
            terminal = build(end)
            if wire_size(json_text(terminal)) <= budget:
                return terminal

        worst_current = {"resolved_path": note.path}
        if date is not None:
            worst_current["date"] = date
        if parsed is None:
            worst_current["revision"] = wire_rev
        worst_current.update(
            source_bytes=len(raw),
            range=dict(start_byte=end, end_byte=end),
            content="\x01",
            continued_line_end=True,
            next_cursor=cursor_for(end),
        )
        if within_line(pos):
            worst_current["continued_line_start"] = True
        if max(wire_size(json_text(worst_current)), wire_size(json_text(compact_next))) > budget:
            raise _budget_error()

        left, right = pos, min(end, pos + budget)
        while left < right:
            mid = (left + right + 1) // 2
            if wire_size(json_text(build(boundary(mid), worst_end=True))) <= budget:
                left = mid
            else:
                right = mid - 1
        stop = boundary(left)
        advanced = False
        while stop < end:
            nl = raw.find(b"\n", stop, end)
            if nl == -1 or wire_size(json_text(build(nl + 1))) > budget:
                break
            stop = nl + 1
            advanced = True
        if stop < end and not advanced:
            newline = raw.rfind(b"\n", pos, stop)
            if newline >= pos:
                stop = newline + 1
        if stop == pos:
            raise _budget_error()
        result = build(stop)
        if wire_size(json_text(result)) > budget:
            raise _budget_error()
        return result

    kind = "note_section" if mode == "section" else "note_page"
    result = dict(kind=kind, resolved_path=note.path, revision=wire_rev,
                  continued_line_start=within_line(pos))
    if section_id is not None:
        result["section_id"] = section_id
    else:
        result.update(source_bytes=len(raw), read_tools=list(read_tools))
    if date is not None:
        result["date"] = date

    def fill(stop):
        result.update(range=dict(start_byte=pos, end_byte=stop), content=raw[pos:stop].decode(),
                      continued_line_end=within_line(stop),
                      next_cursor=cursor_for(stop) if stop < end else None)
        return wire_size(json_text(result), kind if uri else None, uri) <= budget

    if end - pos <= budget:
        while not fill(end):
            if not result.get("read_tools"):
                break
            result["read_tools"].pop()
        else:
            return result
        if "read_tools" in result:
            result["read_tools"] = list(read_tools)
    # A resource can only continue via a named tool. Keep its name mandatory.
    minimum = 1 if uri else 0
    if uri and wire_size(json_text(compact_next)) > budget:
        raise _budget_error()
    while True:
        # Reserve wide offsets, the longest boolean and a fully escaped code point.
        # A cursor must also make progress in the tool on the next call.
        worst = dict(result, range=dict(start_byte=end, end_byte=end), content="\x01",
                     continued_line_start=False, continued_line_end=False, next_cursor=cursor_for(end))
        if wire_size(json_text(worst), kind if uri else None, uri) <= budget:
            break
        if len(result.get("read_tools", [])) <= minimum:
            raise _budget_error()
        result["read_tools"].pop()

    left, right = pos, min(end, pos + budget)
    while left < right:
        mid = (left + right + 1) // 2
        if fill(boundary(mid)):
            left = mid
        else:
            right = mid - 1
    stop = boundary(left)
    if stop < end:
        newline = raw.rfind(b"\n", pos, stop)
        if newline >= pos:
            stop = newline + 1
    if stop == pos or not fill(stop):
        raise _budget_error()
    return result


def first_page_end(snapshot: Snapshot, *, can_edit: bool = True) -> int | None:
    try:
        first = page(snapshot, can_edit=can_edit)
    except EditError as exc:
        if exc.code == "INVALID_PAGE_BUDGET":
            return None
        raise
    if "range" in first:
        return first["range"]["end_byte"]
    return len(snapshot.raw)


def jump_for(snapshot: Snapshot, path: str, start: int, end: int, first_end: int | None) -> tuple[int, str] | None:
    raw = snapshot.raw
    if (snapshot.path != path or not 0 <= start < end <= len(raw)
            or (end < len(raw) and raw[end] & 0xc0 == 0x80)
            or raw[start] & 0xc0 == 0x80):
        return None
    if first_end is not None and start < first_end:
        return None
    line = max(raw.rfind(b"\r", 0, start), raw.rfind(b"\n", 0, start)) + 1
    if line < start and start - line < snapshot.limits.response:
        try:
            opened = page(snapshot, start_byte=line, expected_revision=snapshot.revision)
        except EditError:
            opened = None
        if opened is not None and opened["range"]["end_byte"] > start:
            return line, opened["revision"]
    try:
        opened = page(snapshot, start_byte=start, expected_revision=snapshot.revision)
    except EditError:
        return None
    return start, opened["revision"]


def can_open_page(snapshot: Snapshot, start_byte: int) -> bool:
    try:
        page(snapshot, start_byte=start_byte, expected_revision=snapshot.revision)
    except EditError:
        return False
    return True
