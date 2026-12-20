"""Resolve context patches against an immutable Markdown body."""

from io import BytesIO
from typing import Iterator

from .note_source import MAX_SOURCE, EditError

MAX_PATCH_HUNKS = 128
MAX_PATCH_SCAN_BYTES = 128 * 1024 * 1024


def _hunks(patch: str, newline: bytes) -> Iterator[tuple[bytearray, bytearray]]:
    hunk = 0
    original = bytearray(newline)
    replacement = bytearray()
    changed = False

    for framed in BytesIO(patch.encode("utf-8")):
        line = framed[:-2] if framed.endswith(b"\r\n") else framed.removesuffix(b"\n")
        if line == b"@@":
            if hunk:
                if len(original) == len(newline) or not changed:
                    raise EditError("INVALID_PATCH", "Include original lines and a change.", hunk=hunk)
                yield original, replacement
            hunk += 1
            if hunk > MAX_PATCH_HUNKS:
                raise EditError("LIMIT_EXCEEDED", "Patch has too many hunks.", hunk=hunk)
            original = bytearray(newline)
            replacement = bytearray()
            changed = False
            continue

        prefix = line[:1]
        if not hunk or prefix not in (b" ", b"-", b"+") or b"\r" in line:
            raise EditError("INVALID_PATCH", "Expected an @@ header or a prefixed record.", hunk=hunk or 1)
        payload = line[1:]
        if prefix != b"+":
            original.extend(payload)
            original.extend(newline)
        if prefix != b"-":
            replacement.extend(payload)
            replacement.extend(newline)
        changed |= prefix != b" "

    if not hunk or len(original) == len(newline) or not changed:
        raise EditError("INVALID_PATCH", "Include original lines and a change.", hunk=hunk or 1)
    yield original, replacement


def patch_spans(body: bytes, patch: str, newline: bytes, *,
                max_source_bytes: int = MAX_SOURCE) -> list[tuple[int, int, bytes]]:
    """Return disjoint body-relative byte spans in source order."""
    # Prefix both the body and each pattern with a separator to match only at line starts.
    framed_body = newline + body
    unterminated = bool(body) and not body.endswith(newline)
    spans: list[tuple[int, int, bytes]] = []
    remaining_scan = MAX_PATCH_SCAN_BYTES
    replacement_bytes = 0

    for hunk, (original, replacement) in enumerate(_hunks(patch, newline), 1):
        remaining_scan -= len(framed_body) + len(original)
        if remaining_scan < 0:
            raise EditError("LIMIT_EXCEEDED", "Patch scan budget exceeded.", hunk=hunk)

        start = framed_body.find(original)
        original_size = len(original) - len(newline)
        end = start + original_size
        at_unterminated_eof = unterminated and framed_body.endswith(memoryview(original)[:original_size])
        if start >= 0:
            second = framed_body.find(original, start + 1)
            if second >= 0 or at_unterminated_eof:
                if second < 0:
                    second = len(framed_body) - original_size
                raise EditError("AMBIGUOUS_MATCH", "Hunk matches more than one location.",
                                hunk=hunk, offsets=[start, second])
        if at_unterminated_eof:
            start = len(framed_body) - original_size
            end = len(body)
        elif start < 0:
            raise EditError("NO_MATCH", "Hunk did not match. Fetch fresh context.", hunk=hunk)

        if any(start < previous_end and previous_start < end for previous_start, previous_end, _ in spans):
            raise EditError("OVERLAP", "Hunk shares source lines with an earlier hunk.", hunk=hunk)
        if at_unterminated_eof and replacement:
            if replacement == newline or replacement.endswith(newline + newline):
                raise EditError("INVALID_PATCH", "An unterminated final line cannot be empty.", hunk=hunk)
            del replacement[-len(newline):]
        if len(replacement) == end - start and body.startswith(replacement, start):
            raise EditError("INVALID_PATCH", "Hunk makes no change.", hunk=hunk)
        replacement_bytes += len(replacement)
        if replacement_bytes > max_source_bytes:
            raise EditError("LIMIT_EXCEEDED", "Patch replacements exceed the note size limit.", hunk=hunk)
        spans.append((start, end, bytes(replacement)))

    return sorted(spans)
