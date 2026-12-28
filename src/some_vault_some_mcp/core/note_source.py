"""Live Markdown snapshots shared by targeted edits and lookup."""

import base64
import codecs
import hashlib
import json
import os
import re
import stat
import sys
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from .frontmatter import MAX_FRONTMATTER_BYTES, frontmatter_boundary
from .paths import redirected, AmbiguousNoteError, VaultPathError, ensure_md_extension, resolve_note_reference, resolve_vault_path

MAX_SOURCE = 8 * 1024 * 1024
MAX_ARGUMENT_BYTES = 8 * 1024 * 1024
MAX_RESPONSE = 12 * 1024
MIN_RESPONSE = 512
FORMAT = "some-vault-some-mcp/format"
response_overhead = ContextVar("response_overhead", default=0)
rpc_request_id = ContextVar("rpc_request_id", default=0)
server_meta = ContextVar("server_meta", default=None)


@dataclass(frozen=True)
class NoteLimits:
    response: int = MAX_RESPONSE
    source: int = MAX_SOURCE

    def __post_init__(self):
        for name, value, minimum in (
            ("VAULT_MAX_READ_RESPONSE_BYTES", self.response, MIN_RESPONSE),
            ("VAULT_MAX_SOURCE_BYTES", self.source, 1),
        ):
            if type(value) is not int or not minimum <= value < sys.maxsize:
                raise ValueError(f"{name} must be an integer from {minimum} to {sys.maxsize - 1}.")


class EditError(Exception):
    def __init__(self, code: str, message: str, **extras):
        super().__init__(message)
        self.code = code
        self.extras = extras


def json_text(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def wire_result(text, kind=None, uri=None, *, is_error=False):
    if uri is None:
        wire = {"content": [{"type": "text", "text": text}], "isError": is_error or kind == "error"}
        item = wire
    else:
        item = {"uri": uri, "mimeType": "text/plain", "text": text}
        wire = {"contents": [item]}
    if kind:
        item["_meta"] = {FORMAT: kind}
    # The SDK adds these fields after dispatch only on modern connections.
    if meta := server_meta.get():
        wire.setdefault("_meta", {}).update(meta)
        wire["resultType"] = "complete"
        if uri is not None:
            wire.update(ttlMs=0, cacheScope="private")
    return wire


def wire_size(text, kind=None, uri=None):
    return len(json_text(wire_result(text, kind, uri)).encode()) + response_overhead.get()


def fits(payload: dict, budget: int = MAX_RESPONSE) -> bool:
    return wire_size(json_text(payload)) <= budget


WIRE_REV_DIGEST_RE = r"[A-Za-z0-9_-]{21}[AQgw]"
_WIRE_REV_RE = re.compile(rf"r1\.{WIRE_REV_DIGEST_RE}", re.ASCII)
_LEGACY_REV_RE = re.compile(r"sha256:[a-f0-9]{64}", re.ASCII)


def revision(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def wire_digest(raw_or_full: bytes | str) -> str:
    digest = (hashlib.sha256(raw_or_full).digest()
              if isinstance(raw_or_full, bytes) else bytes.fromhex(raw_or_full[7:]))
    return base64.urlsafe_b64encode(digest[:16]).decode().rstrip("=")


def wire_revision(raw_or_full: bytes | str) -> str:
    return "r1." + wire_digest(raw_or_full)


def verify_revision(supplied: str, full_rev: str, *, stale_code: str = "STALE_REVISION",
                    stale_message: str | None = None) -> None:
    if not isinstance(supplied, str):
        raise EditError("INVALID_ARGUMENT", "Copy the complete revision token.")
    if _WIRE_REV_RE.fullmatch(supplied):
        matched = supplied == wire_revision(full_rev)
    elif _LEGACY_REV_RE.fullmatch(supplied):
        matched = supplied == full_rev
    else:
        raise EditError("INVALID_ARGUMENT", "Copy the complete revision token.")
    if not matched:
        extras = {} if stale_code == "STALE_PLAN" else {"current_revision": wire_revision(full_rev)}
        default_msg = ("Recompute the split plan before applying."
                       if stale_code == "STALE_PLAN" else "The note changed.")
        raise EditError(stale_code, stale_message or default_msg, **extras)


def body_offset(raw: bytes) -> int:
    bom = len(codecs.BOM_UTF8) if raw.startswith(codecs.BOM_UTF8) else 0
    if not raw.startswith(b"---", bom):
        return bom
    text = raw[bom:].decode()
    if not re.match(r"---[ \t]*(?:[\r\n]|$)", text):
        return bom
    boundary = frontmatter_boundary(text)
    # A YAML document marker before a later thematic break makes writes ambiguous.
    if boundary is not None and not re.search(r"(?m)^(?:---|\.\.\.)(?=\s|$)", boundary[0]):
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
    limits: NoteLimits = NoteLimits()


def resolve_read_path(vault_path: str, path: str) -> str:
    """Resolve an initial read only. Bound reads and edits use exact paths."""
    if (not path or len(path) > 4096 or path.startswith(("/", "\\"))
            or ".." in path.replace("\\", "/").split("/") or path[1:2] == ":"):
        raise EditError("INVALID_PATH", "Use a vault-relative note path.")
    try:
        resolved = resolve_note_reference(vault_path, path)
    except AmbiguousNoteError as exc:
        raise EditError("AMBIGUOUS_PATH", str(exc)) from None
    except (OSError, ValueError):
        raise EditError("INVALID_PATH", "Cannot resolve the note path.") from None
    if resolved is None:
        raise EditError("NOT_FOUND", "Note not found.")
    return resolved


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
            if redirected(info):
                linked = True
        if not target.is_file():
            raise EditError("INVALID_PATH", "Expected a regular Markdown file.")
        return target, linked
    except FileNotFoundError:
        raise EditError("NOT_FOUND", "Note not found.") from None
    except (OSError, VaultPathError, ValueError):
        raise EditError("INVALID_PATH", "Cannot access this note path.") from None


def read_snapshot(vault_path: str, path: str, *, writing: bool = False,
                  limits: NoteLimits = NoteLimits()) -> Snapshot:
    target, linked = resolve_note(vault_path, path)
    try:
        if writing and (linked or target.stat().st_nlink != 1):
            raise EditError("INVALID_PATH", "Editing requires an unlinked regular file.")
        with target.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if info.st_size > limits.source:
                raise EditError("LIMIT_EXCEEDED", f"The note exceeds {limits.source} bytes.")
            raw = stream.read(info.st_size + 1)
            if len(raw) != info.st_size:
                raise EditError("STALE_REVISION", "The note changed during the read.")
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
        editable, (info.st_dev, info.st_ino, info.st_ctime_ns), limits,
    )
