"""Write tools: create, append, prepend, update_frontmatter, move, delete."""

import logging
import os
import re
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from some_vault_some_mcp.core.atomic_write import (
    atomic_create,
    atomic_replace_bytes,
    atomic_write,
    file_generation,
    file_locks,
    mark_mutation,
    with_file_lock,
)
from some_vault_some_mcp.core.exclusive_move import exclusive_move
from some_vault_some_mcp.core.frontmatter import (
    parse_frontmatter,
    serialize_frontmatter,
    split_frontmatter,
    update_frontmatter,
)
from some_vault_some_mcp.core.note_source import body_offset
from some_vault_some_mcp.core.paths import (
    check_blocked_suffixes,
    discoverable_note_path,
    ensure_md_extension,
    resolve_vault_path,
    VaultPathError,
    walk_vault,
)
from some_vault_some_mcp.core.wikilinks import iter_wikilinks, resolve_wikilink, build_alias_map

logger = logging.getLogger(__name__)


async def create_note(
    vault_path: str,
    path: str,
    content: str,
    frontmatter: dict | None = None,
    blocked_suffixes: list[str] | None = None,
    blocked_message: str = "",
) -> str:
    """Create a new note. Raises FileExistsError if note already exists.

    Blocked-suffix enforcement lives here (the write layer) so every creation
    path — including create_daily_note — is covered, not just the server wrapper.
    """
    if blocked_suffixes:
        check_blocked_suffixes(path, blocked_suffixes, blocked_message)  # raises ValueError
    resolved_path = ensure_md_extension(path)
    try:
        full_path = resolve_vault_path(vault_path, resolved_path)
    except VaultPathError as e:
        raise ValueError(str(e))

    final_content = content
    if frontmatter:
        final_content = serialize_frontmatter(frontmatter, content)

    async def _create():
        p = Path(full_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        # Exclusive atomic create — no check-then-write TOCTOU window.
        try:
            await atomic_create(full_path, final_content)
        except FileExistsError:
            err = FileExistsError(f"Note already exists at '{resolved_path}'")
            err.errno = 17  # EEXIST
            raise err

    await with_file_lock(full_path, _create)
    return resolved_path


async def append_to_note(vault_path: str, path: str, content: str) -> None:
    """Append content to end of existing note."""
    resolved_path = ensure_md_extension(path)
    try:
        full_path = resolve_vault_path(vault_path, resolved_path)
    except VaultPathError as e:
        raise ValueError(str(e))

    async def _append():
        p = Path(full_path)
        if not p.exists():
            raise FileNotFoundError(f"Note not found: {resolved_path}")
        existing = p.read_text(encoding="utf-8", errors="replace")
        separator = "" if existing.endswith("\n") else "\n"
        await atomic_write(full_path, existing + separator + content)

    await with_file_lock(full_path, _append)


async def prepend_to_note(vault_path: str, path: str, content: str) -> None:
    """Insert content after frontmatter, before body."""
    resolved_path = ensure_md_extension(path)
    try:
        full_path = resolve_vault_path(vault_path, resolved_path)
    except VaultPathError as e:
        raise ValueError(str(e))

    async def _prepend():
        p = Path(full_path)
        if not p.exists():
            raise FileNotFoundError(f"Note not found: {resolved_path}")
        existing = p.read_text(encoding="utf-8", errors="replace")
        raw_fm, body = split_frontmatter(existing)
        if raw_fm is not None:
            # Keep the frontmatter block byte-for-byte; insert content after it.
            new_content = f"---\n{raw_fm}---\n" + content + "\n" + body
        else:
            new_content = content + "\n" + existing
        await atomic_write(full_path, new_content)

    await with_file_lock(full_path, _prepend)


async def update_note_frontmatter(vault_path: str, path: str, properties: dict) -> int:
    """Merge properties into existing frontmatter. Returns count of properties written."""
    resolved_path = ensure_md_extension(path)
    try:
        full_path = resolve_vault_path(vault_path, resolved_path)
    except VaultPathError as e:
        raise ValueError(str(e))

    async def _update():
        p = Path(full_path)
        if not p.exists():
            raise FileNotFoundError(f"Note not found: {resolved_path}")
        existing = p.read_text(encoding="utf-8", errors="replace")
        new_content = update_frontmatter(existing, properties)
        await atomic_write(full_path, new_content)

    await with_file_lock(full_path, _update)
    return len(properties)


async def delete_note(vault_path: str, path: str, permanent: bool = False) -> None:
    """Delete note. Default: move to .trash. permanent=True: unlink from disk."""
    resolved_path = ensure_md_extension(path)
    try:
        full_path = resolve_vault_path(vault_path, resolved_path)
    except VaultPathError as e:
        raise ValueError(str(e))

    async def _delete():
        p = Path(full_path)
        if not p.exists():
            raise FileNotFoundError(f"Note not found: {resolved_path}")
        if permanent:
            p.unlink()
        else:
            trash_dir = Path(vault_path) / ".trash"
            trash_target = trash_dir / resolved_path
            trash_target.parent.mkdir(parents=True, exist_ok=True)
            # os.rename overwrites — disambiguate on collision so a repeat delete
            # of the same name doesn't destroy the previously trashed copy.
            if trash_target.exists():
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                trash_target = trash_target.with_name(
                    f"{trash_target.stem}.{stamp}{trash_target.suffix}"
                )
            os.rename(full_path, str(trash_target))
        mark_mutation(full_path)

    await with_file_lock(full_path, _delete)


@dataclass(frozen=True)
class _ScannedNote:
    path: str
    raw: bytes
    identity: tuple[int, int, int, int]


def _identity(info: os.stat_result, generation: int) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_ctime_ns, generation


def _scan_note(vault_path: str, rel: str) -> _ScannedNote:
    path = resolve_vault_path(vault_path, rel)
    generation = file_generation(path)
    with open(path, "rb") as stream:
        identity = _identity(os.fstat(stream.fileno()), generation)
        return _ScannedNote(path, stream.read(), identity)


async def move_note(
    vault_path: str,
    old_path: str,
    new_path: str,
    update_links: bool = True,
) -> dict:
    """Move/rename a note. Optionally rewrites all referencing wikilinks."""
    resolved_old = ensure_md_extension(old_path)
    resolved_new = ensure_md_extension(new_path)

    try:
        full_old = resolve_vault_path(vault_path, resolved_old)
        full_new = resolve_vault_path(vault_path, resolved_new)
    except VaultPathError as e:
        raise ValueError(str(e))

    # Some case-insensitive hosts canonicalize an existing leaf during path
    # resolution.  Keep the validated parent but restore the requested leaf so
    # the move primitive can distinguish a case-only rename from an exact no-op.
    full_new = str(Path(full_new).with_name(Path(resolved_new).name))
    if update_links:
        root = Path(vault_path).resolve()
        resolved_old = Path(full_old).relative_to(root).as_posix()
        resolved_new = Path(full_new).relative_to(root).as_posix()
        target = resolved_new[:-3]
        if (not discoverable_note_path(resolved_new)
                or not target or target != target.strip() or target.lower().endswith(".md")
                or any(c in target for c in "#^|[]\r\n\\")):
            raise ValueError("Destination cannot be represented as a wikilink. Choose another name or disable link updates.")

    # Without inode identity, keep every scanned path locked until all rewrites finish.
    fallback = None
    if update_links and Path(full_old).exists() and not os.stat(full_old).st_ino:
        fallback = walk_vault(vault_path)
    guard = nullcontext() if fallback is None else file_locks(
        full_old, full_new, *(resolve_vault_path(vault_path, rel) for rel in fallback)
    )
    async with guard:
        return await _move(vault_path, resolved_old, resolved_new, full_old, full_new, update_links, fallback)


async def _move(vault_path, resolved_old, resolved_new, full_old, full_new, update_links, fallback):
    scanned: dict[str, _ScannedNote] = {}
    failed_referrers = []
    destination = None
    async with file_locks(full_old, full_new) if fallback is None else nullcontext():
        if not Path(full_old).exists():
            raise FileNotFoundError(f"Note not found: {resolved_old}")

        if update_links:
            import anyio

            all_notes = walk_vault(vault_path) if fallback is None else fallback
            if any(rel not in (resolved_old, resolved_new) and rel.lower() == resolved_new.lower()
                   for rel in all_notes):
                raise ValueError("Destination would make wikilinks ambiguous. Choose another name or disable link updates.")

            note_contents = {}

            def _read_all():
                for rel in all_notes:
                    try:
                        scanned[rel] = _scan_note(vault_path, rel)
                        # Keep offsets stable while recognizing lone CR as a line break.
                        note_contents[rel] = re.sub(r"\r(?!\n)", "\n", scanned[rel].raw.decode())
                    except (OSError, VaultPathError, UnicodeDecodeError) as error:
                        failed_referrers.append({"path": rel, "error": str(error)})

            await anyio.to_thread.run_sync(_read_all)
            alias_map = build_alias_map(all_notes, note_contents)

        Path(full_new).parent.mkdir(parents=True, exist_ok=True)
        source = os.stat(full_old)
        if update_links:
            # The thread yielded to other writers, including creators and notes
            # which did not contain any links when we scanned them.
            stale = "Notes changed during link scan. Retry the move."
            if set(walk_vault(vault_path)) != set(all_notes):
                raise ValueError(stale)
            for rel, note in scanned.items():
                path = resolve_vault_path(vault_path, rel)
                if path != note.path or _identity(os.stat(path), file_generation(path)) != note.identity:
                    raise ValueError(stale)
        exclusive_move(full_old, full_new, vault_path)
        mark_mutation(full_old)
        mark_mutation(full_new)
        if update_links:
            try:
                moved = os.lstat(full_new)
                if (moved.st_ino or fallback is not None) and os.path.samestat(source, moved):
                    destination = _identity(moved, file_generation(full_new))
            except OSError:
                pass  # The move committed. Report uncertainty on each affected rewrite.

    updated_referrers = []
    skipped_alias_referrers = []

    if update_links:
        new_no_ext = resolved_new[:-3]
        for rel in all_notes:
            if rel == resolved_old:
                continue
            pieces = []
            cursor = 0
            alias_only = False
            for start, link in iter_wikilinks(note_contents.get(rel, "")):
                link_base = re.split(r"[#^]", link["target"], maxsplit=1)[0].rstrip()
                if resolve_wikilink(link_base, rel, all_notes, alias_map) != resolved_old:
                    continue
                # Path/basename links resolve WITHOUT the alias map — rewrite those.
                # Alias links resolve only via the alias map; leave them (the alias
                # moves with the file) but record them so the change is visible.
                if resolve_wikilink(link_base, rel, all_notes, None) != resolved_old:
                    alias_only = True
                    continue
                if link_base == new_no_ext:
                    continue
                if not pieces:
                    content = scanned[rel].raw.decode()
                pieces.extend((content[cursor:start], new_no_ext))
                cursor = start + len(link_base)

            if pieces:
                pieces.append(content[cursor:])
                try:
                    note = scanned[rel]
                    rewritten = "".join(pieces).encode()
                    # Raw target substitution must not change YAML quoting or structure.
                    if len(pieces[0].encode()) < body_offset(note_contents[rel].encode()):
                        if (not re.fullmatch(r"[\w ./-]+", new_no_ext)
                                or not parse_frontmatter(rewritten[:body_offset(rewritten)].decode("utf-8-sig"))[0]):
                            raise ValueError("Cannot safely rewrite a frontmatter link. Update this referrer manually.")

                    def verify():
                        current = _identity(os.lstat(full_new), file_generation(full_new))
                        if destination is None or current != destination:
                            raise ValueError("Move destination changed before link rewrite")
                        if (not note.identity[1] and fallback is None) or _scan_note(vault_path, rel) != note:
                            raise ValueError("Referrer changed before link rewrite")

                    async with file_locks(full_new, note.path) if fallback is None else nullcontext():
                        if resolve_vault_path(vault_path, rel) != note.path:
                            raise ValueError("Referrer path changed before link rewrite")
                        await atomic_replace_bytes(note.path, rewritten, verify)
                    updated_referrers.append(rel)
                except Exception as e:
                    logger.warning(f"Failed to rewrite links in {rel}: {e}")
                    failed_referrers.append({"path": rel, "error": str(e)})
            elif alias_only:
                # Only alias reference(s) — still resolve post-move, nothing to do.
                skipped_alias_referrers.append(rel)

    return {
        "updated_referrers": updated_referrers,
        "failed_referrers": failed_referrers,
        "skipped_alias_referrers": skipped_alias_referrers,
    }
