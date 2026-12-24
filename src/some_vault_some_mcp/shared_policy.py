"""Strict shared configuration and path-based authorization."""

import argparse
import json
import os
import re
import sys
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import yaml

from . import shared_storage
from .config import ToolOverride
from .core.paths import EXCLUDED_DIRS

ADMIN_ACTIONS = frozenset({"operator", "diagnostics", "reindex"})
ACTIONS = ADMIN_ACTIONS | {"discover", "read", "create", "edit", "append", "move", "delete", "share"}
FEATURES = frozenset({"canvas", "daily_notes", "graph", "editing", "splitting", "semantic_search"})
_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\Z")
_ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_TOOL_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")

# Names here are canonical, regardless of an operator's public aliases.
_TOOL_GROUPS = (
    ("", ".md", "read", "search get_note get_note_outline get_note_section find_in_note get_tags"),
    ("", ".md", "discover", "list_notes"),
    ("", ".md", "create", "create_note"),
    ("", ".md", "append", "append_to_note"),
    ("", ".md", "read edit", "prepend_to_note update_frontmatter"),
    ("", ".md", "read move", "move_note"),
    ("", ".md", "read delete", "delete_note"),
    ("editing", ".md", "read edit", "edit_note patch_note"),
    ("splitting", ".md", "read edit", "plan_note_split apply_note_split"),
    ("", ".md", "read", "get_note_split_status"),
    ("", ".md", "read edit", "undo_note_split finalize_note_split"),
    ("daily_notes", ".md", "read", "get_daily_note"),
    ("daily_notes", ".md", "create", "create_daily_note"),
    ("graph", ".md", "read", "get_backlinks get_outlinks get_graph_neighbors find_orphans find_broken_links"),
    ("canvas", ".canvas", "discover", "list_canvases"),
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
TOOLS = frozenset(_REQUIREMENTS) | {"list_vaults"}


@dataclass(frozen=True)
class Vault:
    path: str
    features: dict[str, bool]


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


@dataclass(frozen=True)
class Comparison:
    case_sensitive: bool
    unicode_normalized: bool

    def key(self, parts: tuple[str, ...]) -> tuple[str, ...]:
        if self.unicode_normalized:
            parts = tuple(unicodedata.normalize("NFC", part) for part in parts)
        if not self.case_sensitive:
            parts = tuple(part.casefold() for part in parts)
        return parts


_POSSIBLE_COMPARISONS = tuple(Comparison(case, normalization) for case in (True, False) for normalization in (False, True))


def path_parts(path: str, *, root: bool = False) -> tuple[str, ...]:
    if root and path in ("", "/"):
        return ()
    if not isinstance(path, str) or not path:
        raise ValueError("Invalid vault-relative path")
    parts = tuple(path.split("/"))
    if any(part in {"", ".", ".."} or part.casefold() in EXCLUDED_DIRS
           or any(ord(c) < 32 or ord(c) == 127 or c in '\\:*' or 0xD800 <= ord(c) <= 0xDFFF for c in part)
           for part in parts):
        raise ValueError("Invalid vault-relative path")
    return parts


def _matches(parts: tuple[str, ...], rule: Rule, comparison: Comparison) -> bool:
    key = comparison.key(parts)
    selector = comparison.key(rule.parts)
    if not rule.folder:
        return key == selector
    return not selector or (len(key) > len(selector) and key[:len(selector)] == selector)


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
    return _effective(tuple(rule for rule in rules if _matches(parts, rule, comparison)), root=not parts)


def _listed(parts: tuple[str, ...], excluded: list[str]) -> bool:
    return (not any(part.startswith(".") for part in parts[:-1])
            and not any(part.lower() in excluded for part in parts))


def _first_child(parts: tuple[str, ...]) -> tuple[str, ...]:
    return parts[:-1] + (f"{Path(parts[-1]).stem}-0001-part.md",)


@dataclass(frozen=True)
class Policy:
    vaults: dict[str, Vault]
    identities: dict[str, Identity]
    default_vault: str | None
    index_root: str
    tool_overrides: dict[str, ToolOverride]
    disabled_tools: frozenset[str]
    path_validation: dict
    discovery_exclusions: list[str]
    private_files: tuple[str, ...]

    def _rules(self, identity_id: str, vault_id: str) -> tuple[Rule, ...]:
        identity = self.identities.get(identity_id)
        return identity.rules.get(vault_id, ()) if identity and vault_id in self.vaults else ()

    def _comparisons(self, vault_id: str) -> tuple[Comparison, ...]:
        record = shared_storage.read_record(self, vault_id)
        if record:
            return (Comparison(record["case_sensitive"], record["unicode_normalized"]),)
        return _POSSIBLE_COMPARISONS

    def actions(self, identity_id: str, vault_id: str, rel_path: str) -> frozenset[str]:
        try:
            parts = path_parts(rel_path, root=True)
        except ValueError:
            return frozenset()
        rules = self._rules(identity_id, vault_id)
        alternatives = [_at_path(rules, parts, comparison) for comparison in self._comparisons(vault_id)]
        return frozenset.intersection(*alternatives)

    def _witnesses(self, rules: tuple[Rule, ...], comparison: Comparison,
                   extension: str, prefix: tuple[str, ...], *, count: int = 1) -> set[tuple[str, ...]]:
        prefix_key = comparison.key(prefix)
        # Each folder region has fresh leaf names outside its immediate child rules.
        occupied = {part for rule in rules for part in comparison.key(rule.parts)}
        leaves = []
        i = 0
        while len(leaves) < count:
            leaf = (f"witness-{i}{extension}",)
            i += 1
            if (leaf[0] not in self.discovery_exclusions
                    and comparison.key(leaf)[0] not in occupied
                    and comparison.key(_first_child(leaf))[0] not in occupied):
                leaves.append(leaf[0])
        candidates = {prefix + (leaf,) for leaf in leaves}
        if not prefix:
            candidates.add(())
        for rule in rules:
            if comparison.key(rule.parts)[:len(prefix)] != prefix_key:
                continue
            if rule.folder:
                candidates.update(rule.parts + (leaf,) for leaf in leaves)
            elif not extension or rule.parts[-1].lower().endswith(extension):
                candidates.add(rule.parts)
        return candidates

    def _has_scope(self, rules: tuple[Rule, ...], comparison: Comparison,
                   *, required: frozenset[str] = frozenset(), extension: str = "",
                   prefix: tuple[str, ...] = (), listed: bool = False) -> bool:
        for parts in self._witnesses(rules, comparison, extension, prefix):
            if not parts and extension:
                continue
            if listed and not _listed(parts, self.discovery_exclusions):
                continue
            effective = _at_path(rules, parts, comparison)
            if (required and required <= effective) or (not required and effective):
                return True
        return False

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
        accessible = [key for key, status in eligible.items() if status]
        if len(accessible) > 1 or None in eligible.values():
            raise ValueError("VAULT_REQUIRED")
        if not accessible:
            raise ValueError("VAULT_NOT_AVAILABLE")
        return accessible[0]

    def permits_tool(self, identity_id: str, vault_id: str, canonical_name: str) -> bool:
        if canonical_name in self.disabled_tools or identity_id not in self.identities:
            return False
        if canonical_name == "list_vaults":
            return True
        requirement = _REQUIREMENTS.get(canonical_name)
        if not requirement or not self.accessible(identity_id, vault_id):
            return False
        feature, extension, required = requirement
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
                required |= {"delete"}
            if feature == "splitting":
                required |= {"create"}
            return self._permits_mutation(identity_id, vault_id, required, move=False)
        rules = self._rules(identity_id, vault_id)
        if not extension:
            return required <= self.actions(identity_id, vault_id, "/")
        listed = canonical_name in {"search", "list_notes", "list_canvases", "get_tags", "find_orphans", "find_broken_links"}
        return all(self._has_scope(rules, comparison, required=required, extension=extension, listed=listed)
                   for comparison in self._comparisons(vault_id))

    def _permits_mutation(self, identity_id: str, vault_id: str, required: frozenset[str], *, move: bool) -> bool:
        scopes = {key: self._rules(key, vault_id) for key in self.identities}
        combined = tuple(rule for rules in scopes.values() for rule in rules)
        blocked = tuple(suffix.lower() for suffix in self.path_validation.get("blocked_suffixes") or [
            suffix.strip() for suffix in os.getenv("VAULT_BLOCKED_PATH_SUFFIXES", "").split(",") if suffix.strip()
        ])

        def valid(parts):
            return (parts and len(parts[-1].encode()) <= 255 and len("/".join(parts)) <= 4096
                    and not parts[-1].lower().endswith(blocked))

        def permitted(comparison):
            paths = {parts for parts in self._witnesses(combined, comparison, ".md", (), count=2) if valid(parts)}
            if not move:
                return any(
                    valid(child) and required <= _at_path(scopes[identity_id], source, comparison)
                    and all(_at_path(rules, source, comparison) == _at_path(rules, child, comparison)
                            for rules in scopes.values())
                    for source in paths for child in (_first_child(source),)
                )

            actions = {parts: {key: _at_path(rules, parts, comparison) for key, rules in scopes.items()}
                       for parts in paths}
            listed = {parts: _listed(parts, self.discovery_exclusions) for parts in paths}
            destinations = [parts for parts in paths if "create" in actions[parts][identity_id]]
            for source in paths:
                before = actions[source]
                if not required <= before[identity_id]:
                    continue
                source_key = comparison.key(source)
                for destination in destinations:
                    destination_key = comparison.key(destination)
                    common = min(len(source_key), len(destination_key))
                    if source_key[:common] == destination_key[:common]:
                        continue
                    if "share" in before[identity_id]:
                        return True
                    if not any(
                        {"read", "discover"} & (after - before[key])
                        or "discover" in after and listed[destination] and not listed[source]
                        for key, after in actions[destination].items()
                    ):
                        return True
            return False

        return all(permitted(comparison) for comparison in self._comparisons(vault_id))

    def _permits_daily(self, identity_id: str, vault_id: str, required: frozenset[str]) -> bool:
        from .core.dates import parse_date_str
        from .tools.daily import _get_daily_note_config, _resolve_daily_note_path

        if not shared_storage.verify_root(self, vault_id):
            return False
        vault = self.vaults[vault_id]
        if not shared_storage.path_is_safe(vault.path, ".obsidian/daily-notes.json", prospective=True):
            return False
        config = _get_daily_note_config(vault.path)
        dates: set[str | None] = {None}
        if config["format"] == "YYYY-MM-DD":
            # A standard daily filename determines its own supported date.
            for rule in self._rules(identity_id, vault_id):
                if not rule.folder and rule.parts[-1][-3:].lower() == ".md":
                    try:
                        dates.add(parse_date_str(rule.parts[-1][:-3]).strftime("%Y-%m-%d"))
                    except ValueError:
                        pass
            dates.update(f"2000-01-{day:02d}" for day in range(1, 32))
        # shortcut: unusual daily formats use a current target witness, expand if
        # callers need discovery based only on grants for historical custom dates.
        for date in dates:
            try:
                target, _ = _resolve_daily_note_path(vault.path, date, captured=datetime.now())
            except ValueError:
                continue
            if required <= self.actions(identity_id, vault_id, target):
                return True
        return False

    def explain(self, identity_id: str, vault_id: str, rel_path: str) -> dict:
        parts = path_parts(rel_path, root=True)
        rules = self._rules(identity_id, vault_id)
        trace = []
        for comparison in self._comparisons(vault_id):
            matching = tuple(rule for rule in rules if _matches(parts, rule, comparison))
            actions = _effective(matching, root=not parts)
            granted = frozenset().union(*(rule.allow for rule in matching))
            denied = frozenset().union(*(rule.deny for rule in matching))
            implications = []
            if "read" in actions:
                implications.append("Read implies discovery")
            if "discover" in denied:
                implications.append("Denying discovery removes read")
            trace.append({
                "comparison": vars(comparison),
                "matching": [rule.report() for rule in matching],
                "granted": sorted(granted),
                "denied": sorted(denied),
                "implications": implications,
                "actions": sorted(actions),
            })
        return {"identity": identity_id, "vault": vault_id, "path": rel_path,
                "actions": sorted(self.actions(identity_id, vault_id, rel_path)), "trace": trace}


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
    except (OSError, UnicodeError, ValueError, yaml.YAMLError, RecursionError):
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


def _absolute(value, label: str) -> str:
    if not isinstance(value, str) or not value or "\0" in value or not os.path.isabs(value):
        raise ValueError(f"{label} must be an absolute path")
    if value.startswith("//") or any(part in {".", ".."} for part in value.split(os.sep)):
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
    overrides = {}
    for name, raw in _mapping(data.get("tools", {}), "tools").items():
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
    disabled = frozenset(_strings(data.get("disabled", []), "disabled"))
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
    if not path:
        raise ValueError("Set VAULT_CONFIG to the shared policy file")
    conflicting = {"VAULT_PATH", "LANCE_DB_PATH", "VAULT_API_KEY", "VAULT_ALLOW_UNAUTH_SSE",
                   "VAULT_ENABLE_NOTE_EDITING", "VAULT_ENABLE_NOTE_SPLIT_APPLY", "VAULT_NOTE_SPLIT_GRAMMAR"}
    conflicts = conflicting & os.environ.keys()
    if conflicts:
        raise ValueError(f"Unset legacy settings in shared mode: {', '.join(sorted(conflicts))}. "
                         "Use index_root and shared editing and splitting features in VAULT_CONFIG.")
    settings = _read_yaml(path, "VAULT_CONFIG")
    _mapping(settings, "VAULT_CONFIG", {"index_root", "default_vault", "features", "vaults", "profiles", "identities"})
    index_root = _absolute(settings.get("index_root"), "index_root")
    feature_defaults = dict.fromkeys(FEATURES, True) | _features(settings.get("features", {}))
    vaults: dict[str, Vault] = {}
    for vault_id, spec in _mapping(settings.get("vaults"), "vaults").items():
        _id(vault_id, "Vault ID")
        if vault_id.lower() in {key.lower() for key in vaults}:
            raise ValueError("Vault IDs must have distinct storage names")
        raw = _mapping(spec, "Vault", {"path", "features"})
        vaults[vault_id] = Vault(_absolute(raw.get("path"), "Vault path"),
                                 feature_defaults | _features(raw.get("features", {})))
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
    identities: dict[str, Identity] = {}
    credential_names: set[str] = set()
    for identity_id, raw in _mapping(settings.get("identities"), "identities").items():
        _id(identity_id, "Identity ID")
        spec = _mapping(raw, "Identity", {"token_env", "default_vault", "profiles", "access"})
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
        identities[identity_id] = Identity(token_env, default_for(spec), rules)
    if not identities:
        raise ValueError("Configure at least one identity")

    overrides, disabled, validation, override_file = _load_shared_overrides()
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
    private_files.append(lock_path)
    exclusions = validation.get("excluded_dirs", [
        name.strip().lower() for name in os.getenv("VAULT_EXCLUDED_DIRS", "").split(",") if name.strip()
    ])
    policy = Policy(vaults, identities, default_for(settings), index_root, overrides, disabled, validation,
                    exclusions, tuple(private_files))
    if require_tokens:
        token_values(policy)
    return policy


def _run_operator(args) -> None:
    try:
        policy = load_shared(os.environ.get("VAULT_CONFIG", ""))
        if args.command == "config":
            output = {"configuration": "valid", "storage": {
                vault_id: "available" if shared_storage.verify_root(policy, vault_id) else "unavailable"
                for vault_id in sorted(policy.vaults)
            }}
        elif args.command == "vault":
            shared_storage.enroll_root(policy, args.vault_id)
            output = {"vault": args.vault_id, "enrolled": True}
        else:
            identity = policy.identities.get(args.identity)
            if identity is None:
                raise ValueError("Unknown identity")
            if args.operation == "explain":
                if args.vault not in policy.vaults:
                    raise ValueError("Unknown vault")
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
    vault = subparsers.add_parser("vault", help="Enroll verified vault storage")
    enroll = vault.add_subparsers(dest="operation", required=True).add_parser("enroll")
    enroll.add_argument("vault_id")
    enroll.set_defaults(func=_run_operator)
    access = subparsers.add_parser("access", help="Inspect effective shared access")
    operations = access.add_subparsers(dest="operation", required=True)
    for name in ("list", "explain"):
        parser = operations.add_parser(name)
        parser.add_argument("--identity", required=True)
        parser.set_defaults(func=_run_operator)
        if name == "explain":
            parser.add_argument("--vault", required=True)
            parser.add_argument("--path", required=True)
