"""Plan and publish single-note edits against one live source revision."""

import re
from pathlib import Path

from ..core.atomic_write import atomic_replace_bytes, file_locks
from ..core.note_source import (
    MAX_ARGUMENT_BYTES, EditError, NoteLimits, Snapshot, body_offset, fits, read_snapshot, resolve_note, revision,
)


def _literal(text: str, newline: bytes) -> bytes:
    value = text.replace("\r\n", "\n")
    if "\r" in value or "\0" in value:
        raise EditError("INVALID_ARGUMENT", "Use LF or CRLF text without NUL.")
    return value.encode().replace(b"\n", newline)


def _excerpt(value: bytes) -> str:
    return value[:256].decode(errors="ignore")


def _candidates(raw: bytes, positions: list[int]) -> list[dict]:
    result = []
    for i in positions:
        start = raw.rfind(b"\n", max(0, i - 100), i) + 1
        result.append({"line": raw.count(b"\n", 0, i) + 1,
                       "snippet": _excerpt(raw[max(start, i - 100, 0):i + 156])})
    return result


def _literal_edit(note: Snapshot, old: bytes, new: bytes, line, replace_all, section, section_id, expected):
    if not old or (line is not None and (type(line) is not int or line < 1 or replace_all)):
        raise EditError("INVALID_ARGUMENT", "Provide nonempty old_string and use either line or replace_all.")
    raw = note.raw
    lo, hi = note.body_start, len(raw)
    if section is not None or section_id is not None:
        from ..core.note_navigation import section_range
        lo, hi = section_range(note, section, section_id, expected)
    start, stop = lo, hi
    if line is not None:
        offset = 0
        for _ in range(line - 1):
            offset = raw.find(b"\n", offset) + 1
            if not offset:
                offset = len(raw)
                break
        start = max(lo, offset)
        end = raw.find(b"\n", offset)
        if end >= 0:
            stop = min(hi, end + len(old))  # only the first byte must be on this line

    positions = []
    count = 0
    previous_end = start
    while (pos := raw.find(old, start, stop)) >= 0:
        if count and not replace_all:
            raise EditError("AMBIGUOUS_MATCH", "Include more context or select a line or section.",
                            candidates=_candidates(raw, [positions[0], pos]))
        if pos < previous_end:
            raise EditError("OVERLAP", "Bulk matches overlap. Use a longer literal.")
        count += 1
        if count > 100_000 or len(raw) + count * (len(new) - len(old)) > note.limits.source:
            raise EditError("LIMIT_EXCEEDED", "Reduce the replacement count or output size.")
        if len(positions) < 8:
            positions.append(pos)
        previous_end = pos + len(old)
        start = pos + 1  # include overlapping starts
    if not count:
        hints = []
        if line is not None:
            first = raw.find(old, lo, hi)
            if first >= 0:
                hints = _candidates(raw, [first])
        raise EditError("NO_MATCH", "Check the exact text and line against a fresh read.", candidates=hints)
    spans = [(p, p + len(old), new) for p in positions]
    if old == new:
        return raw, count, spans
    left = positions[0]
    return raw[:left] + raw[left:previous_end].replace(old, new) + raw[previous_end:], count, spans


def _patch_edit(note: Snapshot, patch: str, newline: bytes):
    from ..core.note_patch import patch_spans
    if "\0" in patch:
        raise EditError("INVALID_PATCH", "NUL is not allowed.")
    if len(patch) > MAX_ARGUMENT_BYTES or len(patch.encode()) > MAX_ARGUMENT_BYTES:
        raise EditError("LIMIT_EXCEEDED", "Patch exceeds the text argument limit.")
    start = note.body_start
    try:
        changes = patch_spans(note.raw[start:], patch, newline, max_source_bytes=note.limits.source)
    except EditError as exc:
        if offsets := exc.extras.pop("offsets", None):
            exc.extras["candidates"] = _candidates(note.raw, [start + offset for offset in offsets])
        raise
    spans = [(start + a, start + b, data) for a, b, data in changes]
    if len(note.raw) + sum(len(data) - (b - a) for a, b, data in spans) > note.limits.source:
        raise EditError("LIMIT_EXCEEDED", f"The edited note would exceed {note.limits.source} bytes.")
    pieces = []
    cursor = 0
    for a, b, data in spans:
        pieces.extend((note.raw[cursor:a], data))
        cursor = b
    pieces.append(note.raw[cursor:])
    return b"".join(pieces), len(spans), spans[:8]


def _result(note, output, count, spans, dry_run):
    raw = note.raw
    if body_offset(output) != note.body_start or output[:note.body_start] != raw[:note.body_start]:
        raise EditError("PROTECTED_FRONTMATTER", "The edit would change the metadata boundary.")
    kind = "unchanged" if output == raw else "preview"
    changes = []
    result = dict(kind=kind, resolved_path=note.path, source_revision=note.revision,
                  result_revision=revision(output), count=count, changes=changes,
                  truncated=count > len(spans))
    if not fits(result, note.limits.response):
        raise EditError("LIMIT_EXCEEDED", "The result cannot fit the response budget.")
    if kind == "unchanged":
        return result
    for a, b, replacement in spans:
        if b - a > 256 or len(replacement) > 256:
            result["truncated"] = True
        changes.append(dict(start_line=raw.count(b"\n", 0, a) + 1,
                            end_line=raw.count(b"\n", 0, b - 1) + 1,
                            before=_excerpt(raw[a:min(b, a + 256)]), after=_excerpt(replacement)))
        if not fits(result, note.limits.response):
            changes.pop()
            result["truncated"] = True
            break
    if not dry_run:
        result["kind"] = "edited"
    return result


async def _apply(vault_path, path, expected_revision, dry_run, limits, plan, protected_tags):
    target, linked = resolve_note(vault_path, path)
    if linked:
        raise EditError("INVALID_PATH", "Supply the actual note path.")

    async with file_locks(str(target)):
        note = read_snapshot(vault_path, path, writing=True, limits=limits)
        if Path(vault_path).resolve() / note.path != target:
            raise EditError("STALE_REVISION", "The note path changed.")
        if expected_revision is not None:
            if not re.fullmatch(r"sha256:[a-f0-9]{64}", expected_revision):
                raise EditError("INVALID_ARGUMENT", "Copy the complete sha256: revision token.")
            if expected_revision != note.revision:
                raise EditError("STALE_REVISION", "The note changed. Read it again.", current_revision=note.revision)
        newline = b"\r\n" if b"\r" in note.raw else b"\n"
        output, count, spans = plan(note, newline)
        if dry_run and protected_tags:
            from ..core.privacy import require_unchanged
            require_unchanged(note.raw, output, protected_tags)
        result = _result(note, output, count, spans, dry_run)
        if result["kind"] != "edited":
            return result

        def verify():
            current = read_snapshot(vault_path, path, writing=True, limits=limits)
            if current.path != note.path or current.identity != note.identity or current.raw != note.raw:
                raise EditError("STALE_REVISION", "The note changed before saving.", current_revision=current.revision)

        try:
            await atomic_replace_bytes(str(target), output, verify)
        except OSError:
            raise EditError("WRITE_FAILED", "Could not replace the note. Check write access.") from None

        return result


async def edit_note(vault_path: str, path: str, old_string: str, new_string: str, *,
                    line=None, replace_all=False, dry_run=False, expected_revision=None,
                    section=None, section_id=None, limits: NoteLimits = NoteLimits(), protected_tags=frozenset()):
    def plan(note, newline):
        return _literal_edit(note, _literal(old_string, newline), _literal(new_string, newline),
                             line, replace_all, section, section_id, expected_revision)
    return await _apply(vault_path, path, expected_revision, dry_run, limits, plan, protected_tags)


async def patch_note(vault_path: str, path: str, patch: str, *, dry_run=False,
                     expected_revision=None, limits: NoteLimits = NoteLimits(), protected_tags=frozenset()):
    return await _apply(vault_path, path, expected_revision, dry_run, limits,
                        lambda note, newline: _patch_edit(note, patch, newline), protected_tags)
