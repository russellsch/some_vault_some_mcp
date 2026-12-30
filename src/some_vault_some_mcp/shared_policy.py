"""Strict shared configuration and path-based authorization."""

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from itertools import chain
from pathlib import Path

import yaml

from . import shared_storage
from .config import ToolOverride, validate_auto_commit
from .core.paths import EXCLUDED_DIRS, valid_component
from .core.privacy import normalize_tag
from .core.wikilinks import IMAGE_SUFFIXES

ADMIN_ACTIONS = frozenset({"operator", "diagnostics", "reindex"})
ACTIONS = ADMIN_ACTIONS | {
    "discover", "read", "create", "edit", "append", "move", "delete_soft", "delete_hard", "share",
}
FEATURES = frozenset({"canvas", "daily_notes", "graph", "editing", "splitting", "semantic_search", "images"})
FILE_SUFFIXES = {"markdown": (".md",), "canvas": (".canvas",), "image": IMAGE_SUFFIXES}
FILE_FEATURES = {"canvas": "canvas", "image": "images"}
_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\Z")
_ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_TOOL_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")

# Names here are canonical, regardless of an operator's public aliases.
_TOOL_GROUPS = (
    ("", ".md", "read", "search get_note get_note_outline get_note_section find_in_note get_tags"),
    ("", ".md", "create", "create_note"),
    ("", ".md", "append", "append_to_note"),
    ("", ".md", "read edit", "prepend_to_note update_frontmatter"),
    ("", ".md", "read move", "move_note"),
    ("", ".md", "read delete_soft", "delete_note"),
    ("editing", ".md", "read edit", "edit_note patch_note"),
    ("splitting", ".md", "read edit", "plan_note_split apply_note_split"),
    ("", ".md", "read", "get_note_split_status"),
    ("", ".md", "read edit", "undo_note_split finalize_note_split"),
    ("daily_notes", ".md", "read", "get_daily_note"),
    ("daily_notes", ".md", "create", "create_daily_note"),
    ("graph", ".md", "read", "get_backlinks get_outlinks get_graph_neighbors find_orphans find_broken_links"),
    ("images", FILE_SUFFIXES["image"], "read", "view_image"),
    ("images", FILE_SUFFIXES["image"], "create", "create_image"),
    ("canvas", ".canvas", "read", "read_canvas"),
    ("canvas", ".canvas", "create", "create_canvas"),
    ("canvas", ".canvas", "read edit",
     "add_canvas_node update_canvas_node remove_canvas_nodes add_canvas_edge update_canvas_edge remove_canvas_edges"),
    ("", "", "diagnostics", "vault_index_status"),
    ("semantic_search", "", "reindex", "vault_reindex"),
)
_REQUIREMENTS = {
    name: (feature, extension, frozenset(actions.split()))
    for feature, extension, actions, tools in _TOOL_GROUPS
    for name in tools.split()
}
TOOLS = frozenset(_REQUIREMENTS) | {"list_vaults", "list_files"}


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

    def report(self) -> dict:
        selector = {"folder": "/".join(self.parts) + "/"} if self.folder else {"note": "/".join(self.parts)}
        return {"source": self.source, **selector, "allow": sorted(self.allow), "deny": sorted(self.deny)}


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


def render_rule(rule: dict) -> str:
    selector = "folder" if "folder" in rule else "note"
    return (f"{rule['source']} {selector} {json.dumps(rule[selector])} "
            f"allow: {', '.join(rule['allow']) or '-'} deny: {', '.join(rule['deny']) or '-'}")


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
        requirement = _REQUIREMENTS.get(canonical_name)
        if not requirement or not self.accessible(identity_id, vault_id):
            return False
        feature, extension, required = requirement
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
        from .tools.daily import _daily_path, _daily_rule_dates, _shared_daily_settings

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

    def explain(self, identity_id: str, vault_id: str, rel_path: str, *, checked_config=None, prospective=False) -> dict:
        parts = path_parts(rel_path, root=True)
        rules = self._rules(identity_id, vault_id)
        trace = []
        if checked_config is not None:
            # The operator already verified the canonical file. Require a definite match for every rule.
            comparisons = (Comparison(Path(checked_config.vault_path)),)
            canonical = parts
        else:
            comparisons = self._comparisons(vault_id)
            try:
                canonical = comparisons[0].canonical(parts)
            except (OSError, ValueError):
                canonical = None
        for comparison in comparisons:
            matches = [_matches(canonical, rule, comparison) for rule in rules] if canonical is not None else []
            if checked_config is not None and None in matches:
                raise ValueError("Uncertain rule comparison")
            matching = _matching(rules, matches, optimistic=comparison.optimistic) if canonical is not None else ()
            actions = _effective(matching, root=not canonical)
            granted = frozenset().union(*(rule.allow for rule in matching))
            denied = frozenset().union(*(rule.deny for rule in matching))
            implications = []
            if "read" in actions:
                implications.append("Read implies discovery")
            if "discover" in denied:
                implications.append("Denying discovery removes read")
            trace.append({
                "comparison": {"root_available": comparison.root is not None,
                               "optimistic": comparison.optimistic},
                "matching": [rule.report() for rule in matching],
                "granted": sorted(granted),
                "denied": sorted(denied),
                "implications": implications,
                "actions": sorted(actions),
            })
        actions = trace[0]["actions"]
        report = {"identity": identity_id, "vault": vault_id, "path": rel_path,
                  "actions": actions, "trace": trace}
        excluded = self.exclusions(identity_id, vault_id)
        if actions and excluded and rel_path.lower().endswith(".md"):
            if prospective:
                privacy = "prospective"
            elif checked_config is not None:
                privacy = self._classify(checked_config, rel_path, excluded)
            else:
                privacy = self._explain_privacy(vault_id, rel_path, excluded)
            report["privacy"] = privacy
            if privacy not in {"visible", "prospective"}:
                report["actions"] = []
        return report

    def _explain_privacy(self, vault_id: str, rel_path: str, excluded: frozenset[str]) -> str:
        from .config import load_config
        from .core.note_source import EditError
        from .shared_runtime import checked_path

        try:
            root = shared_storage.physical_root(self.vaults[vault_id].path)
            claim = root.stat()
        except (OSError, ValueError):
            return "unavailable"
        if not shared_storage.verify_root(self, vault_id):
            return "unavailable"

        config = load_config()
        config.vault_path = str(root)
        config.shared_vault = vault_id
        config.root_identity = claim
        try:
            path = checked_path(config, rel_path, prospective=True, managed=True)
            try:
                path.lstat()
            except FileNotFoundError:
                if not os.path.samestat(claim, os.stat(root, follow_symlinks=False)):
                    return "unavailable"
                return "prospective"
            return self._classify(config, rel_path, excluded)
        except (OSError, ValueError, EditError):
            return "indeterminate"

    def _classify(self, config, rel_path, excluded):
        from .core.note_source import EditError
        from .core.privacy import classify, hidden
        from .shared_runtime import read_bytes

        try:
            tags = classify(read_bytes(config, rel_path), self.protected(config.shared_vault))
        except (OSError, ValueError, EditError):
            return "indeterminate"
        if tags is None:
            return "indeterminate"
        return "excluded" if hidden(tags, excluded) else "visible"


class _StrictLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(yaml.events.AliasEvent):
            raise ValueError("YAML aliases are unsupported")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise ValueError("YAML keys must be unique strings")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


_StrictLoader.yaml_implicit_resolvers = {
    ch: [item for item in resolvers if item[0] != "tag:yaml.org,2002:bool"]
    for ch, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_StrictLoader.add_implicit_resolver("tag:yaml.org,2002:bool", re.compile(r"^(true|false)$", re.I), "tTfF")


def _read_yaml(path: str, label: str) -> dict:
    try:
        data = yaml.load(Path(path).read_text(encoding="utf-8"), Loader=_StrictLoader)
    except (OSError, ValueError, TypeError, LookupError, AttributeError, ArithmeticError, yaml.YAMLError, RecursionError):
        raise ValueError(f"Cannot read or parse {label}") from None
    return _mapping(data, label)


def _mapping(data, label: str, allowed: set[str] | frozenset[str] | None = None) -> dict:
    if not isinstance(data, dict):
        raise ValueError(f"{label} must be a mapping")
    if allowed is not None and data.keys() - allowed:
        raise ValueError(f"{label} contains unknown settings")
    return data


def _strings(data, label: str) -> list[str]:
    if not isinstance(data, list) or any(not isinstance(value, str) or not value.strip() for value in data):
        raise ValueError(f"{label} must be a list of nonempty strings")
    if len(data) != len(set(data)):
        raise ValueError(f"{label} contains duplicate values")
    return data


def _excluded_tags(settings: dict) -> frozenset[str]:
    names = _strings(settings.get("excluded_tags", []), "excluded_tags")
    return frozenset(map(normalize_tag, names))


def _privacy(settings: dict) -> frozenset[str]:
    return _excluded_tags(_mapping(settings.get("privacy", {}), "privacy", {"excluded_tags"}))


def _absolute(value, label: str) -> str:
    if not isinstance(value, str) or not value or "\0" in value or not Path(value).is_absolute():
        raise ValueError(f"{label} must be an absolute path")
    spelling = value.replace(os.altsep, os.sep) if os.altsep else value
    anchor = Path(spelling).anchor
    if (spelling.startswith(os.sep * 2)
            or any(part and not valid_component(part) for part in spelling[len(anchor):].split(os.sep))):
        raise ValueError(f"{label} must use an unambiguous path")
    return os.path.normpath(value)


def _id(value, label: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value) or value.endswith("."):
        raise ValueError(f"{label} must be a URI-safe ID")
    return value


def _features(data) -> dict[str, bool]:
    features = _mapping(data, "features", FEATURES)
    if any(type(value) is not bool for value in features.values()):
        raise ValueError("Feature settings must be boolean")
    return features


def _rules(raw, vaults: dict[str, Vault], source: str) -> dict[str, tuple[Rule, ...]]:
    scopes = _mapping(raw, "Access")
    parsed = {}
    for vault_id, entries in scopes.items():
        if vault_id not in vaults:
            raise ValueError("Access references an unknown vault")
        if not isinstance(entries, list) or not entries:
            raise ValueError("Vault access must be a nonempty list of rules")
        rules = []
        for entry in entries:
            spec = _mapping(entry, "Access rule", {"folder", "note", "allow", "deny"})
            selectors = spec.keys() & {"folder", "note"}
            if len(selectors) != 1:
                raise ValueError("Access rule needs exactly one selector")
            selector = selectors.pop()
            value = spec[selector]
            if not isinstance(value, str):
                raise ValueError("Access selector must be a string")
            folder = selector == "folder"
            if folder:
                if not value.endswith("/"):
                    raise ValueError("A folder selector must end in a slash")
                parts = () if value == "/" else path_parts(value[:-1])
            else:
                parts = path_parts(value)
                if not Path(parts[-1]).suffix:
                    raise ValueError("An exact file selector must include the extension")
            allow = frozenset(_strings(spec.get("allow", []), "allow"))
            deny = frozenset(_strings(spec.get("deny", []), "deny"))
            if (not allow and not deny or any(not spec[key] for key in spec.keys() & {"allow", "deny"})):
                raise ValueError("Access rule requires nonempty actions")
            if allow - ACTIONS or deny - (ACTIONS | {"*"}) or ("*" in deny and len(deny) != 1):
                raise ValueError("Unknown or invalid access action")
            if parts and (allow | deny) & ADMIN_ACTIONS:
                raise ValueError("Administrative actions require a root selector")
            rules.append(Rule(parts, folder, allow, deny, source))
        parsed[vault_id] = tuple(rules)
    return parsed


class OverrideError(ValueError):
    """Identify override errors without printing input values in batch diagnostics."""


def _load_shared_overrides() -> tuple[dict[str, ToolOverride], frozenset[str], dict, str | None]:
    settings = [os.environ[name] for name in ("VAULT_MCP_OVERRIDES", "some_vault_some_mcp_OVERRIDES")
                if name in os.environ]
    if not settings:
        return {}, frozenset(), {}, None
    if len(set(settings)) > 1 or not settings[0]:
        raise ValueError("Specify one nonempty shared override path")
    path = os.path.abspath(settings[0])
    data = _read_yaml(path, "shared overrides")
    _mapping(data, "Shared overrides", {"tools", "disabled", "path_validation", "excluded_dirs"})
    from .config import validate_listing_overrides

    overrides = {}
    tools = _mapping(data.get("tools", {}), "tools")
    disabled = frozenset(_strings(data.get("disabled", []), "disabled"))
    validate_listing_overrides(tools, disabled)
    for name, raw in tools.items():
        if name not in TOOLS:
            raise ValueError("Override references an unknown tool")
        spec = _mapping(raw, "Tool override", {"name", "description"})
        alias = spec.get("name", name)
        if not isinstance(alias, str) or not _TOOL_NAME.fullmatch(alias):
            raise ValueError("Invalid tool alias")
        if alias in TOOLS and alias != name:
            raise ValueError("Tool alias collides with a canonical tool name")
        description = spec.get("description", "")
        if not isinstance(description, str) or ("description" in spec and not description.strip()):
            raise ValueError("Tool descriptions must be nonempty strings")
        overrides[name] = ToolOverride(spec.get("name"), spec.get("description"))
    aliases = [override.name or name for name, override in overrides.items()]
    if len(set(aliases)) != len(aliases):
        raise ValueError("Tool aliases collide")
    if disabled - TOOLS:
        raise ValueError("Disabled list references an unknown tool")
    validation = _mapping(data.get("path_validation", {}), "path_validation", {"blocked_suffixes", "message"})
    result = {}
    if "blocked_suffixes" in validation:
        result["blocked_suffixes"] = _strings(validation["blocked_suffixes"], "blocked_suffixes")
    if "message" in validation:
        if not isinstance(validation["message"], str):
            raise ValueError("Blocked suffix message must be a string")
        result["message"] = validation["message"]
    if "excluded_dirs" in data:
        raw = data["excluded_dirs"]
        names = raw.split(",") if isinstance(raw, str) else raw
        names = [name.strip().lower() for name in _strings(names, "excluded_dirs")]
        if any("/" in name or "\\" in name or name in {".", ".."} for name in names):
            raise ValueError("Exclusions must be folder names")
        result["excluded_dirs"] = names
    return overrides, disabled, result, path


def token_values(policy: Policy) -> dict[str, str]:
    tokens = {}
    for identity_id, identity in policy.identities.items():
        token = os.environ.get(identity.token_env, "")
        if len(token) < 32 or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
            raise ValueError("Each shared network identity requires a bearer token of at least 32 characters")
        if token in tokens.values():
            raise ValueError("Shared bearer tokens must be distinct")
        tokens[identity_id] = token
    return tokens


def load_shared(path: str, *, require_tokens: bool = False) -> Policy:
    from .core.note_source import MAX_RESPONSE

    if not path:
        raise ValueError("Set VAULT_CONFIG to the shared policy file")
    conflicting = {"VAULT_PATH", "LANCE_DB_PATH", "VAULT_API_KEY", "VAULT_ALLOW_UNAUTH_SSE", "VAULT_EXCLUDED_TAGS",
                   "VAULT_GIT_AUTO_COMMIT", "VAULT_GIT_AUTO_COMMIT_INTERVAL_SECONDS",
                   "VAULT_ENABLE_IMAGES", "VAULT_ENABLE_NOTE_EDITING", "VAULT_ENABLE_NOTE_SPLIT_APPLY",
                   "VAULT_NOTE_SPLIT_GRAMMAR"}
    conflicts = conflicting & os.environ.keys()
    if conflicts:
        raise ValueError(f"Unset single-vault settings in shared mode: {', '.join(sorted(conflicts))}. "
                         "Use index_root and shared editing and splitting features in VAULT_CONFIG.")
    settings = _read_yaml(path, "VAULT_CONFIG")
    _mapping(settings, "VAULT_CONFIG", {"index_root", "default_vault", "features", "vaults", "profiles", "identities",
                                       "privacy"})
    index_root = _absolute(settings.get("index_root"), "index_root")
    feature_defaults = dict.fromkeys(FEATURES, True) | {"images": False} | _features(settings.get("features", {}))
    vaults: dict[str, Vault] = {}
    for vault_id, spec in _mapping(settings.get("vaults"), "vaults").items():
        _id(vault_id, "Vault ID")
        if not valid_component(vault_id) or vault_id.lower() in {key.lower() for key in vaults}:
            raise ValueError("Vault IDs must have distinct storage names")
        raw = _mapping(spec, "Vault", {"path", "features", "privacy", "git_auto_commit"})
        auto_commit = _mapping(raw.get("git_auto_commit", {}), "git_auto_commit", {"enabled", "interval_seconds"})
        enabled, interval = auto_commit.get("enabled", False), auto_commit.get("interval_seconds", 300)
        validate_auto_commit(enabled, interval)
        vaults[vault_id] = Vault(_absolute(raw.get("path"), "Vault path"),
                                 feature_defaults | _features(raw.get("features", {})), _privacy(raw), enabled, interval)
    if not vaults:
        raise ValueError("Configure at least one vault")

    def default_for(spec: dict) -> str | None:
        if "default_vault" not in spec:
            return None
        default = _id(spec["default_vault"], "Default vault")
        if default not in vaults:
            raise ValueError("Default references an unknown vault")
        return default

    profiles = {_id(profile, "Profile ID"): _rules(raw, vaults, f"profile:{profile}")
                for profile, raw in _mapping(settings.get("profiles", {}), "profiles").items()}
    privacy = _mapping(settings.get("privacy", {}), "privacy", {"excluded_tags", "profiles"})
    excluded_tags = _excluded_tags(privacy)
    profile_privacy = {}
    for name, raw in _mapping(privacy.get("profiles", {}), "privacy.profiles").items():
        if name not in profiles:
            raise ValueError("Privacy references an unknown profile")
        profile_privacy[name] = _excluded_tags(_mapping(raw, "Profile privacy", {"excluded_tags"}))

    identities: dict[str, Identity] = {}
    credential_names: set[str] = set()
    for identity_id, raw in _mapping(settings.get("identities"), "identities").items():
        _id(identity_id, "Identity ID")
        spec = _mapping(raw, "Identity", {"token_env", "default_vault", "profiles", "access", "privacy",
                                          "max_note_page_bytes"})
        limit = spec.get("max_note_page_bytes")
        if "max_note_page_bytes" in spec and (type(limit) is not int or not MAX_RESPONSE <= limit <= 1024**2):
            raise ValueError(f"max_note_page_bytes must be an integer from {MAX_RESPONSE} to 1048576")
        token_env = spec.get("token_env")
        if not isinstance(token_env, str) or not _ENV.fullmatch(token_env) or token_env in credential_names:
            raise ValueError("Each identity needs a distinct token_env name")
        credential_names.add(token_env)
        direct = _rules(spec.get("access", {}), vaults, "direct")
        memberships = _strings(spec.get("profiles", []), "profiles")
        if set(memberships) - profiles.keys():
            raise ValueError("Identity references an unknown profile")
        rules = {
            key: direct.get(key, ()) + tuple(rule for profile in memberships for rule in profiles[profile].get(key, ()))
            for key in vaults
        }
        exclusions = _privacy(spec).union(*(profile_privacy.get(profile, ()) for profile in memberships))
        identities[identity_id] = Identity(token_env, default_for(spec), rules, exclusions, limit)
    if not identities:
        raise ValueError("Configure at least one identity")

    try:
        overrides, disabled, validation, override_file = _load_shared_overrides()
    except ValueError as exc:
        raise OverrideError(str(exc)) from None
    private_files = [os.path.abspath(path)]
    if override_file:
        private_files.append(override_file)
    vault_paths = [vault.path for vault in vaults.values()]
    shared_storage.validate_layout(index_root, vault_paths, private_files)
    lock_path = _absolute(os.getenv("VAULT_LOCK_DIR", str(Path.home() / ".local/state/some-vault-mcp/locks")),
                          "VAULT_LOCK_DIR")
    try:
        shared_storage.validate_layout(index_root, [lock_path])
    except ValueError:
        raise ValueError("VAULT_LOCK_DIR and index_root must use separate storage paths") from None
    try:
        shared_storage.validate_layout(lock_path, vault_paths)
    except ValueError:
        raise ValueError("VAULT_LOCK_DIR must stay outside all vaults") from None
    index_root = str(shared_storage.resolved_storage_path(index_root))
    exclusions = validation.get("excluded_dirs", [
        name.strip().lower() for name in os.getenv("VAULT_EXCLUDED_DIRS", "").split(",") if name.strip()
    ])
    blocked_suffixes = validation.get("blocked_suffixes") or [
        suffix.strip() for suffix in os.getenv("VAULT_BLOCKED_PATH_SUFFIXES", "").split(",") if suffix.strip()
    ]
    policy = Policy(vaults, identities, default_for(settings), index_root, overrides, disabled, validation,
                    blocked_suffixes, exclusions, tuple(private_files), lock_path, excluded_tags)
    if require_tokens:
        token_values(policy)
    return policy


def _run_operator(args) -> None:
    if args.operation == "test":
        from .access_check import run_suite
        raise SystemExit(run_suite(args.file))
    try:
        policy = load_shared(os.environ.get("VAULT_CONFIG", ""))
        if args.command == "config":
            output = {"configuration": "valid", "storage": {
                vault_id: "available" if shared_storage.verify_root(policy, vault_id) else "unavailable"
                for vault_id in sorted(policy.vaults)
            }}
        elif args.operation == "list" and args.all:
            from .access_overview import print_overview
            return print_overview(policy, args.human)
        elif args.operation == "list" and args.human:
            raise ValueError("Use --human with --all")
        else:
            identity = policy.identities.get(args.identity)
            if identity is None:
                raise ValueError("Unknown identity")
            if args.operation == "explain":
                if args.vault not in policy.vaults:
                    raise ValueError("Unknown vault")
                if args.human:
                    from .access_check import explain_human
                    return explain_human(policy, args.identity, args.vault, args.path)
                output = policy.explain(args.identity, args.vault, args.path)
            else:
                default = identity.default_vault or policy.default_vault
                vaults = [
                    {"vault": vault_id, "accessible": policy.eligibility(args.identity, vault_id),
                     "rules": [rule.report() for rule in identity.rules[vault_id]]}
                    for vault_id in sorted(policy.vaults)
                ]
                output = {"identity": args.identity, "configured_default": default,
                          "default_accessible": policy.accessible(args.identity, default) if default else None,
                          "vaults": vaults}
                try:
                    output["resolved_default"] = policy.resolve(args.identity, None)
                except ValueError as exc:
                    output["default_error"] = str(exc)
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    print(json.dumps(output, ensure_ascii=True, sort_keys=True))


def configure_operator_commands(subparsers: argparse._SubParsersAction) -> None:
    config = subparsers.add_parser("config", help="Validate shared configuration")
    validate = config.add_subparsers(dest="operation", required=True).add_parser("validate")
    validate.set_defaults(func=_run_operator)
    access = subparsers.add_parser("access", help="Inspect effective shared access")
    operations = access.add_subparsers(dest="operation", required=True)
    listing = operations.add_parser("list")
    target = listing.add_mutually_exclusive_group(required=True)
    target.add_argument("--identity")
    target.add_argument("--all", action="store_true")
    listing.add_argument("--human", action="store_true", help="Render the all-identity overview")
    listing.set_defaults(func=_run_operator)
    explain = operations.add_parser("explain")
    explain.add_argument("--identity", required=True)
    explain.add_argument("--vault", required=True)
    explain.add_argument("--path", required=True)
    explain.add_argument("--human", action="store_true")
    explain.set_defaults(func=_run_operator)
    test = operations.add_parser("test", help="Check a YAML suite of permission expectations")
    test.add_argument("file")
    test.set_defaults(func=_run_operator)
