"""Live Markdown snapshots shared by targeted edits and lookup."""

import codecs
import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from .frontmatter import MAX_FRONTMATTER_BYTES, frontmatter_boundary
from .paths import VaultPathError, ensure_md_extension, resolve_vault_path

MAX_SOURCE = 8 * 1024 * 1024
MAX_RESPONSE = 12 * 1024


class EditError(Exception):
    def __init__(self, code: str, message: str, **extras):
        super().__init__(message)
        self.code = code
        self.extras = extras


def json_text(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def fits(payload: dict, budget: int = MAX_RESPONSE) -> bool:
    # Count JSON escaping twice, including the enclosing MCP text item.
    wire = {"content": [{"type": "text", "text": json_text(payload)}], "isError": False}
    return len(json_text(wire).encode()) <= budget


def revision(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def body_offset(raw: bytes) -> int:
    bom = len(codecs.BOM_UTF8) if raw.startswith(codecs.BOM_UTF8) else 0
    if not raw.startswith(b"---", bom):
        return bom
    text = raw[bom:].decode()
    if text.partition("\n")[0].rstrip(" \t\r") != "---":
        return bom
    boundary = frontmatter_boundary(text)
    if boundary is not None:
        end = len(text[:boundary[1]].encode())
        if end <= MAX_FRONTMATTER_BYTES:
            return bom + end
    raise EditError("PROTECTED_FRONTMATTER", "Cannot determine the YAML boundary.")


@dataclass(frozen=True)
class Snapshot:
    path: str
    raw: bytes
    revision: str
    body_start: int
    editable: bool
    identity: tuple[int, int, int]


def resolve_note(vault_path: str, path: str) -> tuple[Path, bool]:
    """Also inspect the supplied spelling, before resolving in-vault links."""
    if not path or "\0" in path or len(path) > 4096 or re.match(r"^([A-Za-z]:|[/\\])", path):
        raise EditError("INVALID_PATH", "Use a vault-relative Markdown path.")
    parts = path.replace(os.sep, "/").split("/")
    if any(part in ("", ".", "..") or (os.name == "nt" and ":" in part) for part in parts):
        raise EditError("INVALID_PATH", "Invalid note path.")
    rel = ensure_md_extension("/".join(parts))
    try:
        target = Path(resolve_vault_path(vault_path, rel))
        if target.suffix.lower() != ".md":
            raise EditError("INVALID_PATH", "Expected a Markdown note.")
        node = Path(vault_path)
        linked = False
        for part in Path(rel).parts:
            node /= part
            info = node.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                linked = True
        if not target.is_file():
            raise EditError("INVALID_PATH", "Expected a regular Markdown file.")
        return target, linked
    except FileNotFoundError:
        raise EditError("NOT_FOUND", "Note not found.") from None
    except (OSError, VaultPathError, ValueError):
        raise EditError("INVALID_PATH", "Cannot access this note path.") from None


def read_snapshot(vault_path: str, path: str, *, writing: bool = False) -> Snapshot:
    target, linked = resolve_note(vault_path, path)
    try:
        if writing and (linked or target.stat().st_nlink != 1):
            raise EditError("INVALID_PATH", "Editing requires an unlinked regular file.")
        with target.open("rb") as stream:
            info = os.fstat(stream.fileno())
            raw = stream.read(MAX_SOURCE + 1)
        if len(raw) > MAX_SOURCE:
            raise EditError("LIMIT_EXCEEDED", "The note exceeds 8 MiB.")
        raw.decode()
    except UnicodeDecodeError:
        raise EditError("INVALID_UTF8", "The note is not valid UTF-8.") from None
    except OSError:
        raise EditError("READ_FAILED", "Could not read the note.") from None
    editable = not linked and info.st_nlink == 1
    mixed = b"\r" in raw and not (raw.count(b"\r") == raw.count(b"\n") == raw.count(b"\r\n"))
    if b"\0" in raw or mixed:
        if writing:
            raise EditError("UNSUPPORTED_SOURCE", "Cannot edit NUL, mixed or bare CR line endings.")
        editable = False
    try:
        start = body_offset(raw)
    except EditError:
        if writing:
            raise
        start, editable = len(raw), False
    return Snapshot(
        target.relative_to(Path(vault_path).resolve()).as_posix(), raw, revision(raw), start,
        editable, (info.st_dev, info.st_ino, info.st_ctime_ns),
    )
