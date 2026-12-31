"""Evaluate path rules, effective actions and eligibility for a caller."""

from dataclasses import dataclass
from datetime import datetime
from itertools import chain
from pathlib import Path

from .. import shared_storage
from ..config import ToolOverride
from ..core.paths import EXCLUDED_DIRS, valid_component
from ..core.wikilinks import IMAGE_SUFFIXES
from ..mcp.rules import RULES

ADMIN_ACTIONS = frozenset({"operator", "diagnostics", "reindex"})
ACTIONS = ADMIN_ACTIONS | {
    "discover", "read", "create", "edit", "append", "move", "delete_soft", "delete_hard", "share",
}
FEATURES = frozenset({"canvas", "daily_notes", "graph", "editing", "splitting", "semantic_search", "images"})
FILE_SUFFIXES = {"markdown": (".md",), "canvas": (".canvas",), "image": IMAGE_SUFFIXES}
FILE_FEATURES = {"canvas": "canvas", "image": "images"}


@dataclass(frozen=True)
class Vault:
    path: str
    features: dict[str, bool]
    excluded_tags: frozenset[str] = frozenset()
    git_auto_commit_enabled: bool = False
    git_auto_commit_interval_seconds: int = 300


@dataclass(frozen=True)
class Rule:
    parts: tuple[str, ...]
    folder: bool
    allow: frozenset[str]
    deny: frozenset[str]
    source: str


@dataclass(frozen=True)
class Identity:
    token_env: str
    default_vault: str | None
    rules: dict[str, tuple[Rule, ...]]
    excluded_tags: frozenset[str] = frozenset()
    max_note_page_bytes: int | None = None


@dataclass(frozen=True)
class Comparison:
    root: Path | None
    optimistic: bool = False

    def compare(self, left: tuple[str, ...], right: tuple[str, ...]) -> bool | None:
        return shared_storage.compare_prefix(self.root, left, right)

    def canonical(self, parts: tuple[str, ...]) -> tuple[str, ...]:
        if not parts or self.root is None:
            return parts
        rel = shared_storage.canonical_relative(self.root, "/".join(parts), prospective=True, allow_hardlinks=True)
        return tuple(rel.split("/"))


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


def _matches(parts: tuple[str, ...], rule: Rule, comparison: Comparison) -> bool | None:
    size = len(rule.parts)
    if not size:
        return True
    if len(parts) == size and not rule.folder or len(parts) > size and rule.folder:
        return comparison.compare(parts[:size], rule.parts)
    return False


def _matching(rules, matches, *, optimistic: bool) -> tuple[Rule, ...]:
    matching = []
    for rule, match in zip(rules, matches, strict=True):
        if match is True:
            matching.append(rule)
        elif match is None:
            if optimistic and rule.allow:
                matching.append(Rule(rule.parts, rule.folder, rule.allow, frozenset(), rule.source))
            if not optimistic and rule.deny:
                matching.append(Rule(rule.parts, rule.folder, frozenset(), rule.deny, rule.source))
    return tuple(matching)


def _effective(rules: tuple[Rule, ...], *, root: bool = False) -> frozenset[str]:
    allowed = frozenset().union(*(rule.allow for rule in rules))
    denied = frozenset().union(*(rule.deny for rule in rules))
    if "*" in denied:
        return frozenset()
    effective = allowed - denied
    if "discover" in denied:
        effective -= {"read"}
    if "read" in effective:
        effective |= {"discover"}
    return effective if root else effective - ADMIN_ACTIONS


def _at_path(rules: tuple[Rule, ...], parts: tuple[str, ...], comparison: Comparison) -> frozenset[str]:
    matches = (_matches(parts, rule, comparison) for rule in rules)
    matching = _matching(rules, matches, optimistic=comparison.optimistic)
    return _effective(matching, root=not parts)


def _listed(parts: tuple[str, ...], excluded: list[str]) -> bool:
    return (not any(part.startswith(".") for part in parts[:-1])
            and not any(part.lower() in excluded for part in parts))


def _first_child(parts: tuple[str, ...]) -> tuple[str, ...]:
    return parts[:-1] + (f"{Path(parts[-1]).stem}-0001-part.md",)


def resolve_default(default: str | None, eligible: dict[str, bool | None]) -> str:
    if default is not None:
        if eligible[default] is None:
            raise ValueError("UNCERTAIN")
        if not eligible[default]:
            raise ValueError("VAULT_NOT_AVAILABLE")
        return default
    accessible = [key for key, status in eligible.items() if status]
    if len(accessible) > 1:
        raise ValueError("VAULT_REQUIRED")
    if None in eligible.values():
        raise ValueError("UNCERTAIN")
    if not accessible:
        raise ValueError("VAULT_NOT_AVAILABLE")
    return accessible[0]


@dataclass(frozen=True)
class Policy:
    vaults: dict[str, Vault]
    identities: dict[str, Identity]
    default_vault: str | None
    index_root: str
    tool_overrides: dict[str, ToolOverride]
    disabled_tools: frozenset[str]
    path_validation: dict
    blocked_suffixes: list[str]
    discovery_exclusions: list[str]
    private_files: tuple[str, ...]
    lock_path: str
    excluded_tags: frozenset[str] = frozenset()

    def exclusions(self, identity_id: str, vault_id: str) -> frozenset[str]:
        identity = self.identities.get(identity_id)
        vault = self.vaults.get(vault_id)
        return self.excluded_tags | vault.excluded_tags | identity.excluded_tags if vault and identity else frozenset()

    def protected(self, vault_id: str) -> frozenset[str]:
        vault = self.vaults.get(vault_id)
        if vault is None:
            return frozenset()
        return (self.excluded_tags | vault.excluded_tags).union(
            *(identity.excluded_tags for identity in self.identities.values())
        )

    def _rules(self, identity_id: str, vault_id: str) -> tuple[Rule, ...]:
        identity = self.identities.get(identity_id)
        return identity.rules.get(vault_id, ()) if identity and vault_id in self.vaults else ()

    def _comparisons(self, vault_id: str) -> tuple[Comparison, ...]:
        try:
            root = shared_storage.physical_root(self.vaults[vault_id].path)
        except (OSError, ValueError, KeyError, RuntimeError):
            root = None
        return Comparison(root), Comparison(root, optimistic=True)

    def actions(self, identity_id: str, vault_id: str, rel_path: str) -> frozenset[str]:
        return self._action_bounds(identity_id, vault_id, rel_path, possible=False)[0]

    def action_bounds(self, identity_id: str, vault_id: str, rel_path: str) -> tuple[frozenset[str], frozenset[str]]:
        guaranteed, possible = self._action_bounds(identity_id, vault_id, rel_path, possible=True)
        return guaranteed, possible

    def _action_bounds(self, identity_id: str, vault_id: str, rel_path: str, *, possible: bool):
        try:
            comparisons = self._comparisons(vault_id) if possible else self._comparisons(vault_id)[:1]
            parts = comparisons[0].canonical(path_parts(rel_path, root=True))
        except (OSError, ValueError):
            return (frozenset(),) * (2 if possible else 1)
        rules = self._rules(identity_id, vault_id)
        return tuple(_at_path(rules, parts, comparison) for comparison in comparisons)

    def _witnesses(self, rules: tuple[Rule, ...], comparison: Comparison,
                   extension: str, prefix: tuple[str, ...], *, count: int = 1) -> set[tuple[str, ...]]:
        # Each folder region has fresh leaf names outside its immediate child rules.
        occupied = {part.lower() for rule in rules for part in rule.parts}
        leaves = []
        i = 0
        while len(leaves) < count:
            leaf = (f"witness-{i}{extension}",)
            i += 1
            if (leaf[0] not in self.discovery_exclusions
                    and leaf[0] not in occupied
                    and _first_child(leaf)[0] not in occupied):
                leaves.append(leaf[0])
        candidates = {prefix + (leaf,) for leaf in leaves}
        if not prefix:
            candidates.add(())
        for rule in rules:
            if len(rule.parts) < len(prefix) or comparison.compare(rule.parts[:len(prefix)], prefix) is False:
                continue
            if rule.folder:
                candidates.update(rule.parts + (leaf,) for leaf in leaves)
            elif not extension or rule.parts[-1].lower().endswith(extension):
                candidates.add(rule.parts)
        return candidates

    def _has_scope(self, rules: tuple[Rule, ...], comparison: Comparison,
                   *, required: frozenset[str] = frozenset(), extension: str = "",
                   prefix: tuple[str, ...] = (), listed: bool = False, inspect: bool = False) -> bool | None:
        unknown = False
        for parts in self._witnesses(rules, comparison, extension, prefix):
            try:
                parts = comparison.canonical(parts)
            except (OSError, ValueError):
                unknown = True
                continue
            if not parts and extension:
                continue
            if listed and not _listed(parts, self.discovery_exclusions):
                continue
            if inspect:
                # Use the same lookups for both bounds. An uncertain match may be immaterial.
                matches = [_matches(parts, rule, comparison) for rule in rules]
                effective = _effective(_matching(rules, matches, optimistic=False), root=not parts)
                if not effective and None in matches:
                    unknown |= bool(_effective(_matching(rules, matches, optimistic=True), root=not parts))
            else:
                effective = _at_path(rules, parts, comparison)
            if (required and required <= effective) or (not required and effective):
                return True
        return None if inspect and unknown else False

    def inspect_eligibility(self, identity_id: str, vault_id: str, *, root: Path | None = None) -> bool | None:
        rules = self._rules(identity_id, vault_id)
        # If no grant survives the unconditional root denials, no path lookup can change the answer.
        matches = (None if rule.parts else True for rule in rules)
        if not _effective(_matching(rules, matches, optimistic=True), root=True):
            return False
        comparison = Comparison(root) if root is not None else self._comparisons(vault_id)[0]
        return self._has_scope(rules, comparison, inspect=True)

    def eligibility(self, identity_id: str, vault_id: str) -> bool | None:
        rules = self._rules(identity_id, vault_id)
        if not rules:
            return False
        possible = {self._has_scope(rules, comparison) for comparison in self._comparisons(vault_id)}
        return possible.pop() if len(possible) == 1 else None

    def accessible(self, identity_id: str, vault_id: str) -> bool:
        return self.eligibility(identity_id, vault_id) is True

    def may_read_prefix(self, identity_id: str, vault_id: str, rel_dir: str) -> bool:
        return self.read_eligibility(identity_id, vault_id, rel_dir) is True

    def read_eligibility(self, identity_id: str, vault_id: str, rel_dir: str = "") -> bool | None:
        try:
            prefix = path_parts(rel_dir, root=True)
        except ValueError:
            return False
        rules = self._rules(identity_id, vault_id)
        possible = {self._has_scope(rules, comparison, required=frozenset({"read"}),
                                    extension=".md", prefix=prefix, listed=True)
                    for comparison in self._comparisons(vault_id)}
        return possible.pop() if len(possible) == 1 else None

    def resolve(self, identity_id: str, vault: str | None) -> str:
        identity = self.identities.get(identity_id)
        if identity is None:
            raise ValueError("VAULT_NOT_AVAILABLE")
        if vault is None:
            vault = identity.default_vault or self.default_vault
        if vault is not None:
            if not self.accessible(identity_id, vault):
                raise ValueError("VAULT_NOT_AVAILABLE")
            return vault
        eligible = {key: self.eligibility(identity_id, key) for key in self.vaults}
        if None in eligible.values():
            raise ValueError("VAULT_REQUIRED")
        return resolve_default(None, eligible)

    def discovery_kinds(self, identity_id: str, vault_id: str) -> set[str]:
        if "list_files" in self.disabled_tools or not self.accessible(identity_id, vault_id):
            return set()
        rules = self._rules(identity_id, vault_id)
        comparison = self._comparisons(vault_id)[0]
        features = self.vaults[vault_id].features
        return {
            kind for kind, suffixes in FILE_SUFFIXES.items()
            if features.get(FILE_FEATURES.get(kind), True)
            and any(self._has_scope(rules, comparison, required=frozenset({"discover"}),
                                    extension=suffix, listed=True) for suffix in suffixes)
        }

    def permits_tool(self, identity_id: str, vault_id: str, canonical_name: str, *, trash_disabled=False) -> bool:
        if canonical_name in self.disabled_tools or identity_id not in self.identities:
            return False
        if canonical_name == "list_vaults":
            return True
        if canonical_name == "list_files":
            return bool(self.discovery_kinds(identity_id, vault_id))
        requirement = RULES.get(canonical_name)
        if not requirement or not self.accessible(identity_id, vault_id):
            return False
        feature, extension, required = requirement.feature, requirement.extension, requirement.actions
        if canonical_name == "delete_note" and trash_disabled:
            required |= {"delete_hard"}
        if feature and not self.vaults[vault_id].features[feature]:
            return False
        if canonical_name == "apply_note_split" and "get_note_split_status" in self.disabled_tools:
            return False
        if feature == "daily_notes":
            return self._permits_daily(identity_id, vault_id, required)
        if canonical_name == "move_note":
            return self._permits_mutation(identity_id, vault_id, required, move=True)
        if feature == "splitting" or canonical_name in {"undo_note_split", "finalize_note_split"}:
            if canonical_name == "undo_note_split":
                required |= {"delete_soft"}
            if feature == "splitting":
                required |= {"create"}
            return self._permits_mutation(identity_id, vault_id, required, move=False)
        rules = self._rules(identity_id, vault_id)
        if not extension:
            return required <= self.actions(identity_id, vault_id, "/")
        listed = canonical_name in {"search", "get_tags", "find_orphans", "find_broken_links"}
        suffixes = (extension,) if isinstance(extension, str) else extension
        comparison = self._comparisons(vault_id)[0]
        return any(self._has_scope(rules, comparison, required=required, extension=suffix,
                                   listed=listed) for suffix in suffixes)

    def _permits_mutation(self, identity_id: str, vault_id: str, required: frozenset[str], *, move: bool) -> bool:
        scopes = {key: self._rules(key, vault_id) for key in self.identities}
        combined = tuple(rule for rules in scopes.values() for rule in rules)
        blocked = tuple(suffix.lower() for suffix in self.blocked_suffixes)

        def valid(parts):
            path = "/".join(parts)
            return (parts and len(parts[-1].encode()) <= 255 and len(path) <= 4096
                    and not path.lower().endswith(blocked))

        comparison, optimistic = self._comparisons(vault_id)

        def permitted():
            paths = set()
            for parts in self._witnesses(combined, comparison, ".md", (), count=2):
                try:
                    parts = comparison.canonical(parts)
                except (OSError, ValueError):
                    continue
                if valid(parts):
                    paths.add(parts)
            if not move:
                return any(
                    valid(child) and required <= _at_path(scopes[identity_id], source, comparison)
                    and all(_at_path(rules, source, comparison) == _at_path(rules, child, comparison)
                            == _at_path(rules, source, optimistic) == _at_path(rules, child, optimistic)
                            for rules in scopes.values())
                    for source in paths for child in (_first_child(source),)
                )

            actions = {parts: {key: _at_path(rules, parts, comparison) for key, rules in scopes.items()}
                       for parts in paths}
            listed = {parts: _listed(parts, self.discovery_exclusions) for parts in paths}
            destinations = [parts for parts in paths if "create" in actions[parts][identity_id]]
            audiences = {parts: {key: _at_path(rules, parts, optimistic) for key, rules in scopes.items()}
                         for parts in destinations}
            for source in paths:
                before = actions[source]
                if not required <= before[identity_id]:
                    continue
                for destination in destinations:
                    common = min(len(source), len(destination))
                    if comparison.compare(source[:common], destination[:common]) is not False:
                        continue
                    if "share" in before[identity_id]:
                        return True
                    if not any(
                        {"read", "discover"} & (after - before[key])
                        or "discover" in after and listed[destination] and not listed[source]
                        for key, after in audiences[destination].items()
                    ):
                        return True
            return False

        return permitted()

    def _permits_daily(self, identity_id: str, vault_id: str, required: frozenset[str]) -> bool:
        from ..notes.daily import _daily_path, _daily_rule_dates, _shared_daily_settings

        if not shared_storage.verify_root(self, vault_id):
            return False
        try:
            config = _shared_daily_settings(str(shared_storage.physical_root(self.vaults[vault_id].path)))
        except (OSError, ValueError):
            return False
        rules = self._rules(identity_id, vault_id)
        comparison = self._comparisons(vault_id)[0]
        blocked = tuple(suffix.lower() for suffix in self.blocked_suffixes)
        witnesses = chain(
            (datetime.now(),),
            (datetime(2000, 1, day) for day in range(1, 32)),
            *(_daily_rule_dates(config, rule.parts, folder=rule.folder) for rule in rules if rule.allow),
        )
        for captured in witnesses:
            target, _ = _daily_path(config, captured)
            try:
                parts = comparison.canonical(path_parts(target))
            except (OSError, ValueError):
                continue
            if len(target) > 4096 or "create" in required and target.lower().endswith(blocked):
                continue
            if required <= _at_path(rules, parts, comparison):
                return True
        return False
