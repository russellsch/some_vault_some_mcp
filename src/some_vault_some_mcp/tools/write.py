"""Write tools: create, append, prepend, update_frontmatter, move, delete."""

import logging
import os
import re
import secrets
import stat
from collections import Counter
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

import yaml

from some_vault_some_mcp.core.atomic_write import (
    _key as _lock_key,
    atomic_create,
    atomic_replace_bytes,
    ensure_parents,
    file_generation,
    file_locks,
    mark_mutation,
    with_file_lock,
    write_guard,
    write_root,
)
from some_vault_some_mcp.core.exclusive_move import _has_exact_leaf, exclusive_move
from some_vault_some_mcp.core.frontmatter import (
    extract_aliases,
    serialize_frontmatter,
    update_frontmatter,
)
from some_vault_some_mcp.core.note_source import EditError, body_offset
from some_vault_some_mcp.core.privacy import require_unchanged
from some_vault_some_mcp.core.split_references import _Candidates, _PARSER, hub_target
from some_vault_some_mcp.core.paths import (
    check_blocked_suffixes,
    redirected,
    discoverable_note_path,
    ensure_md_extension,
    resolve_vault_path,
    VaultPathError,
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
        full_path = resolve_vault_path(vault_path, resolved_path, allow_file_symlink=False)
    except VaultPathError as e:
        raise ValueError(str(e))

    final_content = content
    if frontmatter:
        final_content = serialize_frontmatter(frontmatter, content)

    async def _create():
        # Exclusive atomic create — no check-then-write TOCTOU window.
        try:
            await atomic_create(full_path, final_content)
        except FileExistsError:
            err = FileExistsError(f"Note already exists at '{resolved_path}'")
            err.errno = 17  # EEXIST
            raise err

    await with_file_lock(full_path, _create)
    return resolved_path


async def _rewrite_note(vault_path, path, transform):
    rel = ensure_md_extension(path)
    try:
        target = resolve_vault_path(vault_path, rel, allow_file_symlink=False)
        async with file_locks(target):
            note = _scan_note(vault_path, rel)
            if note.path != target:
                raise ValueError("Note path changed. Retry the write.")
            note.raw.decode()  # Never replace malformed bytes during a write.
            match = re.search(rb"\r\n?|\n", note.raw)
            newline = match[0] if match else b"\n"
            output = transform(note.raw, newline)

            def verify():
                if _scan_note(vault_path, rel) != note:
                    raise EditError("STALE_REVISION", "Note changed. Retry the write.")

            await atomic_replace_bytes(target, output, verify)
    except (VaultPathError, EditError) as exc:
        if write_guard.get() is not None and isinstance(exc, EditError) and exc.code in {
            "STALE_REVISION", "WRITE_OUTCOME_UNCERTAIN", "WRITE_STAGE_CHANGED"
        }:
            raise
        raise ValueError(str(exc)) from None
    except UnicodeDecodeError:
        raise ValueError("The note is not valid UTF-8.") from None


def _inserted(content, newline):
    return re.sub(rb"\r\n?|\n", newline, content.encode())


async def append_to_note(vault_path: str, path: str, content: str) -> None:
    """Append content to end of existing note."""
    def append(raw, newline):
        separator = b"" if raw.endswith((b"\n", b"\r")) else newline
        if separator and raw.endswith(b"---") and body_offset(raw) == len(raw):
            body_offset(raw + separator)
        return _join_body(raw + separator, _inserted(content, newline))

    await _rewrite_note(vault_path, path, append)


def _join_body(prefix, body):
    # A trailing CR must not consume a leading LF from the original body.
    if prefix.endswith(b"\r") and body.startswith(b"\n"):
        prefix += b"\n"
        if prefix.endswith(b"---\r\n"):
            body_offset(prefix)  # Completing a closing fence can exceed the YAML limit.
    return prefix + body


async def prepend_to_note(vault_path: str, path: str, content: str) -> None:
    """Insert content after frontmatter, before body."""
    def prepend(raw, newline):
        start = body_offset(raw)
        prefix = raw[:start]
        if prefix.endswith(b"---"):
            prefix += newline
            body_offset(prefix)
        inserted = _inserted(content, newline) + newline
        return _join_body(_join_body(prefix, inserted), raw[start:])

    await _rewrite_note(vault_path, path, prepend)


async def update_note_frontmatter(vault_path: str, path: str, properties: dict) -> int:
    """Merge properties into existing frontmatter. Returns count of properties written."""
    def merge(raw, newline):
        start = body_offset(raw)
        header = update_frontmatter(raw[:start].decode(), properties)
        body = raw[start:]
        output = _join_body(_inserted(header, newline), body)
        if body_offset(output) != len(output) - len(body):
            raise ValueError("Cannot safely write the frontmatter boundary.")
        return output

    await _rewrite_note(vault_path, path, merge)
    return len(properties)


async def delete_note(vault_path: str, path: str, permanent: bool = False) -> None:
    """Delete note. Default: move to .trash. permanent=True: unlink from disk."""
    resolved_path = ensure_md_extension(path)
    try:
        full_path = resolve_vault_path(vault_path, resolved_path, allow_file_symlink=False)
    except VaultPathError as e:
        raise ValueError(str(e))

    async def _delete():
        from some_vault_some_mcp.core.split_storage import Storage

        root = Path(vault_path).resolve()
        rel = Path(full_path).relative_to(root).as_posix()
        config = write_root.get()
        with Storage(root, config.active.identity if config else None) as store:
            before = store.stat(rel)
            if before is None:
                raise FileNotFoundError(f"Note not found: {resolved_path}")
            _delete_entry(store, rel, before, None, permanent)

    await with_file_lock(full_path, _delete)


def _delete_entry(store, rel, original, raw, permanent):
    def verify(parent, leaf):
        info = store.stat_at(parent, leaf)
        if info is None:
            raise FileNotFoundError("The note was deleted.")
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino:
            raise ValueError("Only a regular note file can be deleted.")
        if _identity(info, 0) != _identity(original, 0):
            raise ValueError("STALE_REVISION")
        if raw is not None:
            current, data = store.read_at(parent, leaf, info.st_size, sync=not permanent)
            if _identity(current, 0) != _identity(original, 0) or raw is not None and data != raw:
                raise ValueError("STALE_REVISION")

    def uncertain(error):
        remaining = store.stat(rel)
        if remaining is None or _identity(remaining, 0) != _identity(original, 0):
            raise EditError("DELETE_OUTCOME_UNCERTAIN", "Check the note and trash before retrying.") from error

    with store.parent(rel) as (parent, leaf):
        verify(parent, leaf)
    try:
        if permanent:
            store.remove(rel, verify_source=verify)
        else:
            target = Path(".trash") / rel
            try:
                ensure_parents(store, target.as_posix())
            except EditError:
                raise ValueError("INVALID_ARGUMENT") from None
            try:
                store.move(rel, target.as_posix(), verify_source=verify)
            except FileExistsError as error:
                uncertain(error)
                suffix = f".{secrets.token_hex(8)}{target.suffix or '.md'}"
                name = target.stem + suffix
                if len(os.fsencode(name)) > 255:
                    name = "note" + suffix
                target = target.with_name(name)
                store.move(rel, target.as_posix(), verify_source=verify)
        store.check_root()
        if store.stat(rel) is not None:
            raise EditError("DELETE_OUTCOME_UNCERTAIN", "Check the note and trash before retrying.")
        if not permanent:
            trashed = store.stat(target.as_posix())
            if trashed is None or not os.path.samestat(trashed, original):
                raise EditError("DELETE_OUTCOME_UNCERTAIN", "Check the note and trash before retrying.")
    except OSError as error:
        uncertain(error)
        raise


@dataclass(frozen=True)
class _ScannedNote:
    path: str
    raw: bytes
    identity: tuple[int, ...]

    @property
    def file_key(self):
        return self.identity[:2] if self.identity[1] else _lock_key(self.path)


def _identity(info: os.stat_result, generation: int) -> tuple[int, ...]:
    # On Windows stat can report creation time and fstat change time as ctime.
    stamp = info.st_ctime_ns
    if os.name == "nt":
        stamp = getattr(info, "st_birthtime_ns", stamp)
    return info.st_dev, info.st_ino, stamp, info.st_mtime_ns, info.st_size, generation


def _scan_note(vault_path: str, rel: str) -> _ScannedNote:
    path = resolve_vault_path(vault_path, rel, allow_file_symlink=False)
    generation = file_generation(path)
    with open(path, "rb") as stream:
        identity = _identity(os.fstat(stream.fileno()), generation)
        return _ScannedNote(path, stream.read(), identity)


async def move_note(
    vault_path: str,
    old_path: str,
    new_path: str,
    update_links: bool = True,
    *,
    privacy=None,
) -> dict:
    """Move/rename a note. Optionally rewrites all referencing wikilinks."""
    resolved_old = ensure_md_extension(old_path)
    resolved_new = ensure_md_extension(new_path)

    try:
        full_old = resolve_vault_path(vault_path, resolved_old, allow_file_symlink=False)
        full_new = resolve_vault_path(vault_path, resolved_new, allow_file_symlink=False)
    except VaultPathError as e:
        raise ValueError(str(e))

    if privacy is not None:
        source = Path(full_old).relative_to(Path(vault_path).resolve()).as_posix()
        privacy.require(source, "read", "move")

    requested = Path(vault_path) / resolved_new
    try:
        # Normalize the parent even when a missing/.. component hides a leaf link.
        leaf = (requested.parent.resolve() / requested.name).lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(leaf.st_mode) or redirected(leaf):
            raise FileExistsError("Move destination is a link or nonregular file. Choose another path.")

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
        # Alias precedence depends on the spelling returned by the vault walk.
        parent = root
        for part in Path(resolved_new).parent.parts:
            child = parent / part
            if not child.exists():
                break
            if part not in os.listdir(parent):
                raise ValueError("Use the exact spelling of the destination directory or disable link updates.")
            parent = child

    # Without inode identity, keep every scanned path locked until all rewrites finish.
    fallback = None
    if update_links and Path(full_old).exists() and not os.stat(full_old).st_ino:
        fallback = _move_paths(vault_path)
    guard = nullcontext() if fallback is None else file_locks(
        full_old, full_new, *(resolve_vault_path(vault_path, rel, allow_file_symlink=False) for rel in fallback)
    )
    async with guard:
        return await _move(vault_path, resolved_old, resolved_new, full_old, full_new, update_links, fallback, privacy)


def _move_paths(vault_path):
    # Path.rglob may silently omit unreadable subtrees. A move needs the complete list.
    from some_vault_some_mcp.core.indexer import _scan_vault_complete

    scan = _scan_vault_complete(vault_path, discoverable_only=True)
    if not scan.complete or scan.skipped:
        raise ValueError("Cannot scan all notes for wikilinks. Check access or disable link updates.")
    return sorted(scan.files)


def _check_yaml_links(view, rewritten, changes, target_name):
    raw = view.encode()
    boundary = body_offset(raw)
    if len(view[:changes[0][0]].encode()) >= boundary:
        return
    from some_vault_some_mcp.core.split_references import metadata

    # An unquoted [[a, b]] can be a nested YAML list, not a string link.
    metadata(raw)
    metadata(rewritten.encode())
    header = raw[:boundary].decode()
    spans = [(token.start_mark.index, token.end_mark.index) for token in yaml.scan(header)
             if isinstance(token, yaml.tokens.ScalarToken) and "[[" in token.value and "]]" in token.value]
    if (not re.fullmatch(r"[\w ./-]+", target_name)
            or any(not any(lo <= start and stop <= hi for lo, hi in spans)
                   for start, stop in changes if start < len(header))
            or extract_aliases(view.replace("\r\n", "\n")) != extract_aliases(rewritten.replace("\r\n", "\n"))):
        raise ValueError("Cannot safely rewrite a frontmatter link. Update this referrer manually.")


_HUB_LINK = re.compile(r"(?m)^(?:\A\ufeff)?(?P<bullet>- )\[Part [1-9][0-9]*\]\((?P<target>[^\s()]+)\)\r?$")


def _hub_links(text):
    matches = list(_HUB_LINK.finditer(text))
    if not matches:
        return
    raw = text.encode()
    start = len(raw[:body_offset(raw)].decode())
    body = text[start:]
    lines = [0, *(item.end() for item in re.finditer(r"\r\n?|\n", body))]
    live = {start + lines[token.map[0]] for token in _PARSER.parse(body)
            if token.type == "inline" and any(item.type == "link_open" for item in token.children or ())}
    for match in matches:
        if match.start("bullet") in live:
            yield match


def _plan_links(vault_path, scanned, old, new, failed, skipped):
    """Check the projected graph before committing any rename or link changes."""
    paths = sorted(scanned)
    if new != old and new in scanned:
        raise FileExistsError(f"Destination already exists: {new}")

    # Match the graph reader even when a note's body cannot safely be rewritten.
    contents = {rel: note.raw.decode(errors="replace").replace("\r\n", "\n").replace("\r", "\n")
                for rel, note in scanned.items()}
    aliases = build_alias_map(paths, contents)
    contents[new] = contents.pop(old)
    projected = sorted(contents)
    after_aliases = build_alias_map(projected, contents)
    markdown_before, markdown_after = _Candidates(), _Candidates()
    for rel in paths:
        markdown_before.add(rel)
    for rel in projected:
        markdown_after.add(rel)
    # Like the resolver, strip .md before lowercasing (Greek final sigma).
    target_name = new[:-3]
    if any(rel != old and rel[:-3] == old[:-3] for rel in paths):
        raise ValueError("Ambiguous move source. Disable link updates or resolve the filename collision.")
    if (any(rel != old and rel[:-3].lower() == target_name.lower() for rel in paths)
            or resolve_wikilink(target_name, new, projected, after_aliases) != new):
        raise ValueError("Destination would make wikilinks ambiguous. Choose another name or disable link updates.")
    counts = Counter(note.file_key for note in scanned.values())
    if counts[scanned[old].file_key] > 1:
        raise ValueError("Another note path points to the move source. Disable link updates.")
    rewrites = {}
    # The destination must retain its post-rename identity until all other writes finish.
    for rel in sorted(paths, key=lambda path: path == old):
        note = scanned[rel]
        dest = new if rel == old else rel
        try:
            text = note.raw.decode()
        except UnicodeDecodeError:
            failed.append({"path": dest, "error": "Invalid UTF-8"})
            text = None
        # Bare CR is a line break, but character offsets must still match the original.
        view = re.sub(r"\r(?!\n)", "\n", text) if text is not None else contents[dest]
        wiki_changes = []
        alias_only = False
        expected_links = []
        for start, link in iter_wikilinks(view):
            expected_links.append(link)
            base = re.split(r"[#^]", link["target"], maxsplit=1)[0].rstrip()
            target = resolve_wikilink(base, rel, paths, aliases)
            if target is None:
                continue
            if target == old and resolve_wikilink(base, rel, paths) == old:
                if base != target_name:
                    wiki_changes.append((start, start + len(base)))
                    link["target"] = target_name + link["target"][len(base):]
                continue
            expected = new if target == old else target
            if resolve_wikilink(base, dest, projected, after_aliases) != expected:
                raise ValueError(f"Move would redirect a wikilink in '{rel}'. Choose another destination.")
            alias_only |= target == old

        if text is None:
            continue
        changes = [(start, stop, target_name) for start, stop in wiki_changes]
        try:
            for match in _hub_links(view):
                target = match["target"]
                base = re.split(r"[?#]", target, maxsplit=1)[0]
                if not base or re.match(r"^(?:[\w+.-]+:|/)", base):
                    continue
                before, _ = markdown_before.resolve(rel, "link", target)
                if not before:
                    continue
                expected = {new if path == old else path for path in before}
                projected_target = markdown_after.resolve(dest, "link", target)[0]
                if expected == projected_target and old not in before:
                    continue
                if len(expected) != 1 or len(before) != 1:
                    raise ValueError(f"Move would redirect a split hub link in '{rel}'.")
                target_path, = expected
                replacement = hub_target(dest, target_path)
                if markdown_after.resolve(dest, "link", replacement + target[len(base):])[0] != expected:
                    raise ValueError(f"Cannot safely rewrite the split hub link in '{rel}'.")
                if replacement != base:
                    start = match.start("target")
                    changes.append((start, start + len(base), replacement))
        except EditError as exc:
            failed.append({"path": dest, "error": str(exc)})
            continue
        if not changes:
            if alias_only:
                skipped.append(dest)
            continue
        if counts[note.file_key] > 1 or (Path(vault_path) / rel).is_symlink():
            raise ValueError(f"Cannot safely rewrite a shared note path: {rel}")
        pieces = []
        cursor = 0
        for start, stop, replacement in sorted(changes):
            pieces.extend((text[cursor:start], replacement))
            cursor = stop
        pieces.append(text[cursor:])
        rewritten = "".join(pieces)
        after = re.sub(r"\r(?!\n)", "\n", rewritten)
        if [link for _, link in iter_wikilinks(after)] != expected_links:
            raise ValueError(f"Move would change wikilink syntax in '{rel}'. Choose another destination.")
        try:
            if wiki_changes:
                _check_yaml_links(view, after, wiki_changes, target_name)
        except (ValueError, EditError, yaml.YAMLError) as exc:
            failed.append({"path": dest, "error": str(exc)})
            continue
        rewrites[rel] = rewritten.encode()
    return rewrites


async def _move_guarded(config, source, destination, before, reviewed=None):
    from some_vault_some_mcp.core.split_storage import Storage

    root = Path(config.vault_path)
    old, new = (Path(path).relative_to(root).as_posix() for path in (source, destination))
    if old == new:
        return
    if (os.path.lexists(destination) and not _has_exact_leaf(Path(destination))
            and os.path.samefile(source, destination)
            and Path(source).parent == Path(destination).parent):
        from some_vault_some_mcp.shared_mutations import _start_move
        from some_vault_some_mcp.tools.split import durable_call

        def verify_case_source(raw):
            if (_identity(os.lstat(source), 0) != _identity(before, 0)
                    or reviewed is not None and raw != reviewed):
                raise ValueError("The move source changed.")

        await durable_call(config, _start_move, old, new, False, True, None, verify_case_source)
        return

    with Storage(root, config.active.identity) as store:
        ensure_parents(store, new)

        def verify(parent, leaf):
            found = store.stat_at(parent, leaf)
            if (found is None or not stat.S_ISREG(found.st_mode) or found.st_nlink != 1
                    or not found.st_ino or _identity(found, 0) != _identity(before, 0)):
                raise ValueError("The move source changed.")
            if reviewed is not None:
                info, raw = store.read_at(parent, leaf, len(reviewed), allow_resize=True)
                if raw != reviewed or not os.path.samestat(info, before):
                    raise ValueError("The move source changed.")

        try:
            store.move(old, new, verify_source=verify)
        except OSError:
            remaining = store.stat(old)
            if remaining is None or not os.path.samestat(remaining, before):
                raise EditError("MOVE_RECOVERY_REQUIRED", "Check the move outcome before retrying.") from None
            raise
        moved = store.stat(new)
        store.check_root()
        if moved is None or not os.path.samestat(moved, before) or store.stat(old) is not None:
            raise EditError("MOVE_RECOVERY_REQUIRED", "Check the move outcome before retrying.")


async def _move(vault_path, resolved_old, resolved_new, full_old, full_new, update_links, fallback, privacy):
    scanned = {}
    rewrites = {}
    failed_referrers = []
    skipped_alias_referrers = []
    destination = None
    protected = privacy.config.protected_tags if privacy is not None else frozenset()
    async with file_locks(full_old, full_new) if fallback is None else nullcontext():
        if not Path(full_old).exists():
            raise FileNotFoundError(f"Note not found: {resolved_old}")
        if not Path(full_old).is_file():
            raise ValueError("Only regular note files can be moved.")

        if privacy is not None:
            source_rel = Path(full_old).relative_to(Path(vault_path).resolve()).as_posix()
            source_note = _scan_note(vault_path, source_rel)
            privacy.check_visible(source_rel, source_note.raw)

        if update_links:
            import anyio

            all_notes = _move_paths(vault_path) if fallback is None else fallback
            if resolved_old not in all_notes:
                candidates = [rel for rel in all_notes if rel.casefold() == resolved_old.casefold()
                              and os.path.samefile(Path(vault_path) / rel, full_old)]
                # Equal file IDs alone cannot distinguish two hard-link entries.
                if len(candidates) != 1 or not os.stat(full_old).st_ino or _has_exact_leaf(Path(full_old)):
                    raise ValueError("Cannot identify the source in the vault. Disable link updates.")
                resolved_old = candidates[0]
                full_old = resolve_vault_path(vault_path, resolved_old, allow_file_symlink=False)

            def plan():
                try:
                    for rel in all_notes:
                        scanned[rel] = _scan_note(vault_path, rel)
                except VaultPathError as error:
                    raise ValueError("Cannot scan an unsafe or shared note path.") from error
                rewrites.update(_plan_links(vault_path, scanned, resolved_old, resolved_new,
                                            failed_referrers, skipped_alias_referrers))

            await anyio.to_thread.run_sync(plan)

        source = os.stat(full_old)
        stale = "Notes changed during link scan. Retry the move."
        if privacy is not None:
            current = scanned[resolved_old] if update_links else _scan_note(vault_path, source_rel)
            if current.identity != source_note.identity or current.raw != source_note.raw:
                raise ValueError(stale)
            require_unchanged(current.raw, rewrites.get(resolved_old, current.raw), protected)
            for rel, rewritten in rewrites.items():
                if rel != resolved_old:
                    require_unchanged(scanned[rel].raw, rewritten, protected)
        if update_links:
            if _move_paths(vault_path) != all_notes:
                raise ValueError(stale)
            for rel, note in scanned.items():
                path = resolve_vault_path(vault_path, rel, allow_file_symlink=False)
                if path != note.path or _identity(os.stat(path), file_generation(path)) != note.identity:
                    raise ValueError(stale)
        config = write_root.get()
        if config is None:
            Path(full_new).parent.mkdir(parents=True, exist_ok=True)
            if privacy is not None and _scan_note(vault_path, source_rel) != source_note:
                raise ValueError(stale)
            exclusive_move(full_old, full_new, vault_path)
        else:
            await _move_guarded(config, full_old, full_new, source,
                                source_note.raw if privacy is not None else None)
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
    for rel, rewritten in rewrites.items():
        note = scanned[rel]
        if rel == resolved_old:
            rel = resolved_new
            note = _ScannedNote(full_new, note.raw, destination)

        def verify():
            current = _identity(os.lstat(full_new), file_generation(full_new))
            if destination is None or current != destination:
                raise ValueError("Move destination changed before link rewrite")
            if (not note.identity[1] and fallback is None) or _scan_note(vault_path, rel) != note:
                raise ValueError("Referrer changed before link rewrite")

        try:
            async with file_locks(full_new, note.path) if fallback is None else nullcontext():
                if resolve_vault_path(vault_path, rel, allow_file_symlink=False) != note.path:
                    raise ValueError("Referrer path changed before link rewrite")
                await atomic_replace_bytes(note.path, rewritten, verify)
            updated_referrers.append(rel)
        except Exception as exc:
            logger.warning(f"Failed to rewrite links in {rel}: {exc}")
            failed_referrers.append({"path": rel, "error": str(exc)})

    if privacy is not None:
        def visible(rel):
            try:
                privacy.read(rel)
            except (OSError, ValueError, EditError):
                return False
            return True

        return {
            "maintenance_incomplete": bool(failed_referrers),
            "updated_referrers": [rel for rel in updated_referrers if visible(rel)],
            "failed_referrers": [{"path": entry["path"]} for entry in failed_referrers
                                 if visible(entry["path"])],
            "skipped_alias_referrers": [rel for rel in skipped_alias_referrers if visible(rel)],
        }
    return {
        "updated_referrers": updated_referrers,
        "failed_referrers": failed_referrers,
        "skipped_alias_referrers": skipped_alias_referrers,
    }
