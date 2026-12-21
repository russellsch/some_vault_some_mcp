"""Cache note contents until the file changes or another note takes its place."""

from pathlib import Path

from some_vault_some_mcp.core.atomic_write import file_generation
from some_vault_some_mcp.core.paths import walk_vault

_cache: dict[str, tuple[tuple[int, ...], str]] = {}


def read_all(vault_path: str) -> tuple[list[str], dict[str, str]]:
    """Return (note_paths, {rel: content}) for the vault, using the mtime cache."""
    notes = walk_vault(vault_path)
    out: dict[str, str] = {}
    for rel in notes:
        key = f"{vault_path}\0{rel}"
        p = Path(vault_path) / rel
        try:
            info = p.stat()
            # Use the same target as the writer, including linked notes and vault roots.
            stamp = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, file_generation(str(p.resolve())))
        except (OSError, RuntimeError):
            _cache.pop(key, None)
            continue
        hit = _cache.get(key)
        if hit is not None and hit[0] == stamp:
            out[rel] = hit[1]
            continue
        try:
            content = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            _cache.pop(key, None)
            continue
        _cache[key] = (stamp, content)
        out[rel] = content
    return notes, out
