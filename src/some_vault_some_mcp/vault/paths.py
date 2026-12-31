"""Vault-boundary path resolver.

All user-supplied paths from MCP tool parameters go through resolve_vault_path()
before any filesystem operation. The resolver:
- rejects null bytes
- rejects path traversal (../)
- rejects access to .obsidian, .git, .trash at any depth (MCP boundary)
- resolves symlinks to catch symlink escapes (realpath check)

Internal server code that needs to read .obsidian/ (e.g. daily-notes.json)
calls resolve_internal() which skips the excluded-dir check.

Two exclusion rules live here and they differ on purpose:
- The MCP boundary (`_check_excluded`) denies only the reserved names in
  EXCLUDED_DIRS. A tool call with an exact path into any other folder works.
- Index exclusion (`is_index_excluded`) is wider: it also skips any directory
  segment that starts with "." and any folder name set by
  `configure_excluded_dirs`. It drives the index scan, the watcher and the
  vault walkers, so those folders are hidden from search, listings, backlinks
  and link rewrites, but not denied.
"""

import os
import re
import stat
from collections.abc import Iterable
from pathlib import Path


EXCLUDED_DIRS = frozenset([".obsidian", ".git", ".trash", ".vault-mcp-transactions", ".vault-mcp-stages"])
_WINDOWS_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])\Z", re.I)


def local_entry(attributes: int, tag: int) -> bool:
    """Only hydrated Cloud Files reparse tags describe ordinary local data."""
    if attributes & (0x1000 | 0x40000 | 0x400000):  # OFFLINE / RECALL
        return False
    return not attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or tag & ~0xF000 == 0x9000001A


def redirected(info):
    return stat.S_ISLNK(info.st_mode) or not local_entry(getattr(info, "st_file_attributes", 0),
                                                        getattr(info, "st_reparse_tag", 0))


def valid_component(name: str, *, literal_backslash: bool = False) -> bool:
    """Validate a single logical path component before OS path parsing."""
    if (name in {"", ".", ".."} or any(c in '/\0' or 0xD800 <= ord(c) <= 0xDFFF for c in name)
            or "\\" in name and (os.name == "nt" or not literal_backslash)):
        return False
    if os.name == "nt":
        return (not name.endswith((".", " "))
                and not _WINDOWS_DEVICE.fullmatch(name.partition(".")[0].rstrip(" "))
                and not any(ord(c) < 32 or c in ':*?"<>|' for c in name))
    return True

# Extra folder names hidden from the index (see configure_excluded_dirs). Read
# this at call time via the module attribute; never `from paths import` it,
# because configure_excluded_dirs rebinds the name.
_extra_excluded: frozenset[str] = frozenset()


def configure_excluded_dirs(names: Iterable[str]) -> None:
    """Set the extra folder names that `is_index_excluded` hides.

    Names are stripped and lowercased; empties are dropped. Rebinds the module
    global atomically, so no lock is needed. Call it before any index thread
    starts.
    """
    global _extra_excluded
    _extra_excluded = frozenset(
        str(n).strip().lower() for n in names if n and str(n).strip()
    )


def is_index_excluded(rel: str, excluded_dirs=None) -> bool:
    """True if a vault-relative path is hidden from the index and the walkers.

    A path is excluded when any directory segment (every segment except the
    file name) starts with ".", or when any segment's lowercase name is in
    EXCLUDED_DIRS or in the configured extra set. Matching is by segment name
    at any depth, so "external" also hides "projects/external/". A dot-file
    such as "notes/.draft.md" is not excluded by the dot rule.

    Excluded folders are hidden, not denied: `resolve_vault_path` still
    permits an exact path into them.
    """
    parts = rel.replace("\\", "/").split("/")
    for seg in parts[:-1]:
        if seg.startswith("."):
            return True
    for seg in parts:
        low = seg.lower()
        if low in EXCLUDED_DIRS or low in (_extra_excluded if excluded_dirs is None else excluded_dirs):
            return True
    return False


def discoverable_note_path(rel: str) -> bool:
    """Whether a Markdown path matches vault discovery and exclusions."""
    return rel.lower().endswith(".md") and not is_index_excluded(rel)


class VaultPathError(Exception):
    """Raised when a user-supplied path violates vault boundary rules."""


def _check_excluded(rel: str) -> None:
    """Raise VaultPathError if any segment of rel is an excluded dir.

    This is the MCP boundary. It checks only EXCLUDED_DIRS, not the wider
    index rule in `is_index_excluded`.
    """
    parts = rel.replace("\\", "/").split("/")
    for seg in parts:
        if seg.lower() in EXCLUDED_DIRS:
            raise VaultPathError(f"Access to excluded directory denied: {rel}")


def _single_vault_link(root, rel, info):
    if info.st_nlink == 1 or not stat.S_ISREG(info.st_mode):
        return True
    from ..core.split_transaction import managed_link
    from ..config import VaultMcpConfig
    return managed_link(VaultMcpConfig(vault_path=str(root)), rel)


def resolve_vault_path(vault_path: str, relative_path: str, *, allow_file_symlink: bool = True) -> str:
    """Resolve a user-supplied relative path to an absolute path within vault.

    Raises VaultPathError on traversal, null bytes, or excluded dir access.
    Returns the resolved absolute path as str.
    """
    if not vault_path:
        raise VaultPathError("Vault path is not configured")
    if "\0" in relative_path:
        raise VaultPathError("Invalid path: contains null byte")

    # Check excluded segments on the user-supplied path too (before resolve), so a
    # symlink can't smuggle access to .obsidian/.git/.trash past the post-resolve
    # check (O8a). The post-resolve check below still guards realpath containment.
    _check_excluded(relative_path)

    if os.altsep == "/":
        relative_path = relative_path.replace(os.sep, "/")
    if ".." in relative_path.split("/") or relative_path.startswith(("/", "\\")):
        raise VaultPathError("Path traversal detected")
    relative_path = "/".join(part for part in relative_path.split("/") if part not in ("", "."))

    from .storage import canonical_relative, physical_root

    try:
        vault = physical_root(vault_path)
        rel = canonical_relative(vault, relative_path, prospective=True,
                                 allow_hardlinks=True, allow_file_symlink=allow_file_symlink,
                                 literal_backslash=True)
    except (ValueError, RuntimeError) as exc:
        raise VaultPathError(str(exc)) from exc
    from ..core.atomic_write import write_root
    config = write_root.get()
    if config is not None and config.shared_vault is None:
        try:
            if not _single_vault_link(vault, rel, (vault / rel).lstat()):
                raise VaultPathError("Unmanaged hard link")
        except FileNotFoundError:
            pass
    return str(vault / rel)


def resolve_internal(vault_path: str, relative_path: str) -> str:
    """Resolve a server-internal path (e.g. .obsidian/daily-notes.json).

    Checks traversal boundary but NOT the excluded-dir list — the server
    itself must be able to read .obsidian/ config files.
    """
    if not vault_path:
        raise VaultPathError("Vault path is not configured")
    if "\0" in relative_path:
        raise VaultPathError("Invalid path: contains null byte")

    try:
        vault = Path(vault_path).resolve()
        candidate = (vault / relative_path).resolve()
    except RuntimeError as exc:
        raise VaultPathError("Path resolution failed") from exc

    try:
        candidate.relative_to(vault)
    except ValueError:
        raise VaultPathError("Path traversal detected")

    return str(candidate)


def walk_vault(vault_path: str) -> list[str]:
    """Return vault-relative paths of all .md files, excluding index-excluded
    folders (see is_index_excluded) and any file whose real path escapes the
    vault (symlink boundary)."""
    from .storage import canonical_relative, physical_root

    try:
        root = physical_root(vault_path)
    except (OSError, ValueError):
        return []
    results = []
    for parent, dirs, files in os.walk(root):
        folder = Path(parent).relative_to(root)
        allowed = []
        for name in dirs:
            rel = (folder / name).as_posix()
            if is_index_excluded(rel + "/x"):
                continue
            try:
                canonical_relative(root, rel, literal_backslash=True)
            except (OSError, ValueError):
                continue
            allowed.append(name)
        dirs[:] = allowed
        for name in files:
            if not name.lower().endswith(".md"):
                continue
            rel = (folder / name).as_posix()
            if is_index_excluded(rel):
                continue
            try:
                actual = canonical_relative(root, rel, allow_hardlinks=True,
                                            allow_file_symlink=True,
                                            literal_backslash=True)
                if (root / actual).is_file() and _single_vault_link(root, actual, (root / actual).stat()):
                    results.append(rel)
            except (OSError, ValueError):
                continue
    return sorted(results)


def check_blocked_suffixes(path: str, blocked: list[str], message: str = "") -> None:
    """Raise ValueError if path ends with any blocked suffix (case-insensitive).

    Checked against the raw user-supplied path before ensure_md_extension runs,
    so "note.md.old" is caught by suffix ".old" before it becomes "note.md.old.md".
    """
    lower = path.lower()
    for suffix in blocked:
        if lower.endswith(suffix.lower()):
            raise ValueError(
                message or f"Path '{path}' uses blocked suffix '{suffix}'."
            )


def ensure_md_extension(path: str) -> str:
    """Append .md if the path doesn't already end with .md (case-insensitive)."""
    if not path.lower().endswith(".md"):
        return path + ".md"
    return path


def strip_md_suffix(path: str) -> str:
    """Remove a single trailing .md (case-insensitive). Leaves other dots alone."""
    return path[:-3] if path.lower().endswith(".md") else path


class AmbiguousNoteError(ValueError):
    """A user reference needs a more specific vault-relative path."""


def resolve_note_path(target: str, all_notes: list[str]) -> str | None:
    """Prefer a literal path. Only bare names may match across directories."""
    candidate = ensure_md_extension(target.replace("\\", "/"))
    if candidate in all_notes:
        return candidate
    key = strip_md_suffix(candidate).lower()
    matches = [note for note in all_notes if strip_md_suffix(note).lower() == key]
    if not matches and "/" not in key:
        matches = [note for note in all_notes if strip_md_suffix(note.rsplit("/", 1)[-1]).lower() == key]
    if len(matches) > 1:
        examples = ", ".join(sorted(matches)[:3])[:160]
        raise AmbiguousNoteError(f"Ambiguous note. Supply a vault-relative path. Matches include {examples}")
    return matches[0] if matches else None


def resolve_note_reference(vault_path: str, path: str) -> str | None:
    """Allow literal reads even in folders excluded from the index."""
    candidate = ensure_md_extension(path)
    try:
        full_path = resolve_vault_path(vault_path, candidate)
    except VaultPathError:
        return None
    if Path(full_path).is_file():
        # Keep the alias for snapshot editability. The snapshot reports its resolved target.
        if (Path(vault_path) / candidate).is_symlink():
            return candidate
        from .storage import physical_root
        return Path(full_path).relative_to(physical_root(vault_path)).as_posix()
    return resolve_note_path(candidate, walk_vault(vault_path))


def ensure_canvas_extension(path: str) -> str:
    """Append .canvas if the path doesn't already end with .canvas (case-insensitive)."""
    if not path.lower().endswith(".canvas"):
        return path + ".canvas"
    return path


def path_parts(path: str, *, root: bool = False) -> tuple[str, ...]:
    if root and path in ("", "/"):
        return ()
    if not isinstance(path, str) or not path:
        raise ValueError("Invalid vault-relative path")
    parts = tuple(path.split("/"))
    if any(not valid_component(part) or part.casefold() in EXCLUDED_DIRS
           or any(ord(c) < 32 or ord(c) == 127 or c in '\\:*' or 0xD800 <= ord(c) <= 0xDFFF for c in part)
           for part in parts):
        raise ValueError("Invalid vault-relative path")
    return parts
