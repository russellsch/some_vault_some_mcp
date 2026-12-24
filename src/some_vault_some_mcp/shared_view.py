"""A caller's view of a single vault. No request state lives on the runtime."""
from __future__ import annotations

import os
from pathlib import Path

from .core.note_source import NoteLimits, json_text, wire_size
from .core.paths import ensure_md_extension, is_index_excluded, resolve_note_path
from .shared_runtime import checked_path, logical_path, read_bytes


class View:
    def __init__(self, runtime, identity, names):
        self.runtime = runtime
        self.activation = runtime.activation
        self.policy, self.vault, self.identity = runtime.policy, runtime.vault, identity
        self.config, self.features = runtime.config, runtime.features
        self.root = self.config.vault_path
        self.state_dir, self.provider = runtime.state_dir, runtime.provider
        self.names = {k: v for k, v in names.items() if self.permits(k)}
        self.budget = self.config.max_read_response_bytes
        self.limits = NoteLimits(self.budget, self.config.max_source_bytes)
        self.overhead = wire_size(json_text({"vault": self.vault})) - wire_size("{}") + 1

    @property
    def gate(self):
        return self.runtime.gate

    @property
    def case_sensitive(self):
        return self.policy._comparisons(self.vault)[0].case_sensitive

    def permits(self, name):
        if name == "list_vaults":
            return True
        if name in {"get_daily_note", "create_daily_note"} and not self.runtime.ready:
            return False
        return self.policy.permits_tool(self.identity, self.vault, name)

    @property
    def available(self):
        return self.activation == self.runtime.activation and self.runtime.valid()

    def ensure_available(self):
        if not self.available:
            raise ValueError("VAULT_NOT_AVAILABLE")

    def path(self, rel, *, prospective=False, managed=False):
        return checked_path(self.config, rel, prospective=prospective, managed=managed)

    def actions(self, rel):
        return self.policy.actions(self.identity, self.vault, rel if rel == "/" else logical_path(rel))

    def require(self, rel, *actions):
        if not self.actions(rel).issuperset(actions):
            raise ValueError("NOT_FOUND")

    def visible(self, rel):
        return "read" in self.actions(rel)

    def may_read_prefix(self, rel):
        return self.policy.may_read_prefix(self.identity, self.vault, rel)

    def read(self, rel):
        self.require(rel, "read")
        return read_bytes(self.config, rel)

    def listed(self, rel):
        return not is_index_excluded(rel, self.config.excluded_dirs)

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
        candidate = ensure_md_extension(logical_path(path))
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
        logical_path(raw)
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
        from .core.note_source import read_snapshot
        self.require(rel, "read")
        self.path(rel, managed=True)
        return read_snapshot(self.root, rel, limits=self.limits)

    def read_for_write(self, rel):
        raw = read_bytes(self.config, rel)
        raw.decode()
        return raw

    def check_change(self, rel, before, after):
        self.ensure_available()
