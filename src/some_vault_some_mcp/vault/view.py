"""A caller's view of a single vault. No request state lives on the runtime."""
from __future__ import annotations

import os
from contextlib import nullcontext
from copy import copy
from functools import lru_cache
from pathlib import Path

from ..core.note_source import EditError, NoteLimits
from ..mcp.responses import json_text, wire_size
from ..core.paths import ensure_md_extension, is_index_excluded, resolve_note_path
from .runtime import checked_path, logical_path, read_bytes


def can_edit_path(ctx, path: str) -> bool:
    """Policy/tools-only editability check shared by get_note and search."""
    if not ({"edit_note", "patch_note"} & ctx.names.keys()):
        return False
    policy = getattr(ctx, "policy", None)
    if policy is None:
        return True
    return "edit" in policy.actions(ctx.identity, ctx.vault, path)


class VaultView:
    def __init__(self, runtime, identity, names):
        self.runtime = runtime
        self.activation = runtime.activation
        self.policy, self.vault, self.identity = runtime.policy, runtime.vault, identity
        self.config, self.features = runtime.config, runtime.features
        self.root = self.config.vault_path
        self.state_dir, self.provider = runtime.state_dir, runtime.provider
        self.single_vault = self.policy is None
        self.excluded_tags = (self.config.excluded_tags if self.single_vault else
                              self.policy.exclusions(self.identity, self.vault))
        self.unfiltered_local = self.single_vault and not self.excluded_tags
        if self.unfiltered_local:
            from ..core.storage_identity import root_witness
            self.binding = root_witness(self.root) or self.activation
        self.names = {k: v for k, v in names.items() if self.permits(k)}
        self.budget = self.config.max_read_response_bytes
        self.limits = NoteLimits(self.budget, self.config.max_source_bytes)
        self.overhead = 0 if self.single_vault else wire_size(json_text({"vault": self.vault})) - wire_size("{}") + 1

    @property
    def gate(self):
        return self.runtime.gate

    def permits(self, name):
        if self.single_vault or name == "list_vaults":
            return True
        if name in {"get_daily_note", "create_daily_note"} and not self.runtime.ready:
            return False
        return self.policy.permits_tool(self.identity, self.vault, name,
                                        trash_disabled=self.config.soft_delete_is_permanent)

    @property
    def available(self):
        return self.activation == self.runtime.activation and self.runtime.valid()

    def ensure_available(self):
        if not self.available:
            raise ValueError("VAULT_NOT_AVAILABLE")

    def guard(self, *, write=False, transaction=False):
        if self.single_vault and self.config.active.lock:
            return self.config.active.lock.single_vault(self.config, write=write, transaction=transaction)
        return nullcontext()

    def path(self, rel, *, prospective=False, managed=False):
        return checked_path(self.config, rel, prospective=prospective, managed=managed)

    def actions(self, rel, *, strict_read=False):
        from ..permissions.policy import ACTIONS
        if rel != "/":
            logical_path(rel, local=self.unfiltered_local)
        grants = ACTIONS if self.single_vault else self.policy.actions(self.identity, self.vault, rel)
        if grants and self.excluded_tags and rel.lower().endswith(".md"):
            try:
                info = self.path(rel, prospective=True, managed=True).lstat()
                if info.st_size > self.config.max_source_bytes:
                    return frozenset()
                raw = read_bytes(self.config, rel)
            except FileNotFoundError:
                return grants  # A prospective leaf is governed by create and the proposed bytes.
            except (OSError, ValueError, EditError):
                if strict_read:
                    raise
                return frozenset()
            try:
                self.check_visible(rel, raw)
            except ValueError:
                return frozenset()
        return grants

    def for_note_read(self):
        if not self.excluded_tags:
            return self
        from ..core.privacy import classify
        # Gateway views outlive requests. Keep only this read's last classification.
        view = copy(self)
        view._classify = lru_cache(maxsize=1)(classify)
        return view

    def check_visible(self, rel, raw):
        if self.excluded_tags and rel.lower().endswith(".md"):
            from ..core.privacy import classify, hidden
            classify_tags = getattr(self, "_classify", classify)
            if hidden(classify_tags(raw, self.config.protected_tags), self.excluded_tags):
                raise ValueError("NOT_FOUND")

    def require(self, rel, *actions):
        if not self.actions(rel).issuperset(actions):
            raise ValueError("NOT_FOUND")

    def visible(self, rel):
        return "read" in self.actions(rel)

    def may_read_prefix(self, rel):
        return self.single_vault or self.policy.may_read_prefix(self.identity, self.vault, rel)

    def read(self, rel):
        self.require(rel, "read")
        try:
            raw = read_bytes(self.config, rel)
        except OSError:
            if self.excluded_tags and rel.lower().endswith(".md"):
                raise ValueError("NOT_FOUND") from None
            raise
        self.check_visible(rel, raw)
        return raw

    def read_sibling(self, rel):
        """Omit a note that became hidden between enumeration and the final read."""
        try:
            return self.read(rel)
        except ValueError as exc:
            if self.excluded_tags and str(exc) == "NOT_FOUND":
                return None
            raise

    def listed(self, rel):
        return not is_index_excluded(rel, self.config.excluded_dirs)

    def discovery_kinds(self):
        from ..permissions.policy import FILE_FEATURES, FILE_SUFFIXES

        if "list_files" not in self.names:
            return {}
        kinds = self.policy.discovery_kinds(self.identity, self.vault) if not self.single_vault else {
            kind for kind in FILE_SUFFIXES if self.features.get(FILE_FEATURES.get(kind), True)
        }
        return {kind: FILE_SUFFIXES[kind] for kind in kinds}

    def paths(self, suffix=".md", *, action="read"):
        """Never traverse an alias, even if its target happens to be in the vault."""
        root = Path(self.root)

        def walk_error(exc):
            raise exc

        for folder, dirs, files in os.walk(root, onerror=walk_error):
            parent = Path(folder)
            dirs[:] = sorted(d for d in dirs if not (parent / d).is_symlink()
                             and not os.path.ismount(parent / d)
                             and self.listed((parent / d / "x").relative_to(root).as_posix()))
            for filename in sorted(files):
                if not filename.lower().endswith(suffix):
                    continue
                rel = (parent / filename).relative_to(root).as_posix()
                if not self.listed(rel):
                    continue
                try:
                    if action not in self.actions(rel):
                        continue
                    self.path(rel, managed=True)
                except (OSError, ValueError):
                    continue
                yield rel

    def resolve(self, path, *, fallback=True):
        if self.unfiltered_local and fallback:
            from ..core.note_source import resolve_read_path
            return resolve_read_path(self.root, path)
        candidate = ensure_md_extension(logical_path(path, local=self.unfiltered_local))
        if self.visible(candidate):
            try:
                return self.path(candidate, managed=True).relative_to(self.root).as_posix()
            except (OSError, ValueError):
                pass
        if fallback:
            resolved = resolve_note_path(candidate, list(self.paths()))
            if resolved:
                return resolved
        raise ValueError("NOT_FOUND")

    def attachment(self, raw):
        logical_path(raw, local=self.unfiltered_local)
        if "discover" in self.actions(raw):
            try:
                return self.path(raw, managed=True).relative_to(self.root).as_posix()
            except (ValueError, OSError):
                pass
        candidate = resolve_note_path(raw, list(self.paths(action="discover")))
        if candidate is None:
            raise ValueError("NOT_FOUND")
        return candidate

    def snapshot(self, rel):
        from ..core.note_source import read_snapshot
        self.require(rel, "read")
        checked_path(self.config, rel, managed=True, read_alias=True)
        try:
            note = read_snapshot(self.root, rel, limits=self.limits)
        except EditError:
            if self.excluded_tags:
                raise ValueError("NOT_FOUND") from None
            raise
        self.check_visible(rel, note.raw)
        return note

    def read_for_write(self, rel):
        if self.unfiltered_local and self.path(rel, managed=True).stat().st_size > self.config.max_source_bytes:
            raise EditError("LIMIT_EXCEEDED", "Note exceeds the source limit.")
        raw = read_bytes(self.config, rel)
        self.check_visible(rel, raw)
        try:
            raw.decode()
        except UnicodeDecodeError:
            raise EditError("INVALID_UTF8", "Note contains invalid UTF-8.") from None
        return raw

    def check_change(self, rel, before, after):
        self.ensure_available()
        if self.config.protected_tags and rel.lower().endswith(".md"):
            from ..core.privacy import require_unchanged
            require_unchanged(before, after, self.config.protected_tags)
