"""Visible source inventory and final revision and locator checks."""

import asyncio
import hashlib
from dataclasses import dataclass

from ..core.frontmatter import extract_all_tags
from ..core.indexer import _scan_vault_complete
from ..core.note_source import EditError, NoteLimits, Snapshot, body_offset
from ..notes.pages import first_page_end, jump_for
from ..vault.view import can_edit_path


class _Unavailable(Exception):
    pass


class _Changed(Exception):
    pass


def _check_cancelled(cancelled):
    if cancelled.is_set():
        raise asyncio.CancelledError


@dataclass(frozen=True)
class _Filters:
    folder: str
    tags: frozenset[str]

    def _inside(self, path, folder):
        return not folder or path.startswith(folder + "/")

    def file(self, ctx, path):
        if not self._inside(path, self.folder):
            return False
        try:
            return ctx.visible(path)
        except ValueError:
            return False

    def prefix(self, ctx, prefix):
        if self._inside(self.folder, prefix) or prefix == self.folder:
            return ctx.may_read_prefix(self.folder)
        return self._inside(prefix, self.folder) and ctx.may_read_prefix(prefix)

    def inventory(self, ctx, cancelled):
        if getattr(ctx, "unfiltered_local", False):
            from ..vault.paths import walk_vault
            # The local walker also admits safe file aliases and literal POSIX backslashes.
            paths = [path for path in walk_vault(ctx.root) if ctx.listed(path) and self.file(ctx, path)]
            return paths, set(), set()
        try:
            scan = _scan_vault_complete(
                ctx.config.vault_path, excluded_dirs=ctx.config.excluded_dirs,
                may_visit=lambda prefix: self.prefix(ctx, prefix),
                may_read=lambda path: self.file(ctx, path),
                check_cancelled=lambda: _check_cancelled(cancelled),
            )
        except OSError as exc:
            raise _Unavailable("unreadable") from exc
        if "" in scan.uncertain_prefixes:
            raise _Unavailable("unreadable")
        uncertain = {prefix for prefix in scan.uncertain_prefixes if self.prefix(ctx, prefix)}
        skipped = {path for path in scan.skipped if path.lower().endswith(".md") and self.file(ctx, path)}
        if getattr(ctx, "excluded_tags", None):
            skipped = {path for path in skipped if ctx.read_sibling(path) is not None}
        return sorted(scan.files), uncertain, skipped

    def live(self, ctx, path):
        try:
            raw = ctx.snapshot(path).raw if getattr(ctx, "unfiltered_local", False) else ctx.read(path)
        except ValueError:
            return None
        text = raw.decode()
        if not self.tags or self.tags.intersection(extract_all_tags(text.replace("\r\n", "\n").replace("\r", "\n"))):
            return raw, text
        return None


def _status(ctx, cancelled, ranked):
    if not ctx.available:
        return "offline"
    if ranked:
        if not ctx.features["semantic_search"]:
            return "disabled"
        if ctx.provider is None or not ctx.config.db_path:
            return "index_unavailable"
        if ctx.gate is not None and not ctx.gate.is_ready:
            return "index_unavailable" if ctx.gate.error else "indexing"
    return None


def _prepare(ctx, cancelled, ranked, folder, tags):
    reason = _status(ctx, cancelled, ranked)
    if not reason and folder:
        from ..vault.storage import canonical_relative
        try:
            folder = canonical_relative(ctx.config.vault_path, folder, prospective=True,
                                        literal_backslash=getattr(ctx, "unfiltered_local", False))
        except (OSError, ValueError):
            return "unreadable", None
    return reason, None if reason else _Filters(folder, tags)


def _snapshot(ctx, path, raw, digest):
    try:
        start, editable = body_offset(raw), True
    except EditError:
        start, editable = len(raw), False
    limits = NoteLimits(ctx.budget, ctx.config.max_source_bytes)
    return Snapshot(path, raw, "sha256:" + digest, start, editable, (0, 0, 0), limits)


def _qualify_hits(ctx, cancelled, hits, exact):
    if not ctx.available:
        raise _Changed
    # Process winners for the same note together without retaining every snapshot.
    snapshot = None
    first_end = None
    first_checked = False
    for hit in sorted(hits, key=lambda candidate: candidate["path"]):
        _check_cancelled(cancelled)
        path, digest = hit["path"], hit.pop("_digest")
        if snapshot is None or path != snapshot.path:
            try:
                if getattr(ctx, "unfiltered_local", False):
                    snapshot = ctx.snapshot(path)
                else:
                    raw = ctx.read(path)
                    snapshot = _snapshot(ctx, path, raw, hashlib.sha256(raw).hexdigest())
            except (OSError, ValueError, EditError) as exc:
                raise _Changed from exc
            first_end = None
            first_checked = False
        if snapshot.revision != "sha256:" + digest:
            raise _Changed
        targets = hit["matches"] if exact else [hit]
        kind = "match" if exact else "source"
        note_rev = None
        for target in targets:
            start, end = target.pop(f"_{kind}_start_byte"), target.pop(f"_{kind}_end_byte")
            if ("get_note" in ctx.names and isinstance(start, int) and isinstance(end, int)
                    and not isinstance(start, bool) and not isinstance(end, bool)):
                if not first_checked:
                    first_end = first_page_end(snapshot, can_edit=can_edit_path(ctx, path))
                    first_checked = True
                jump = jump_for(snapshot, path, start, end, first_end)
                if jump is not None:
                    target["start_byte"], note_rev = jump
        if note_rev is not None:
            if exact:
                reordered = {k: hit[k] for k in ("vault", "path") if k in hit}
                reordered["revision"] = note_rev
                for k, v in hit.items():
                    if k not in reordered:
                        reordered[k] = v
                hit.clear()
                hit.update(reordered)
            else:
                hit["revision"] = note_rev
    if not ctx.available:
        raise _Changed
