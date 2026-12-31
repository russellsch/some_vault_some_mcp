"""Load shared configuration with strict YAML and override validation."""

import os
import re
from pathlib import Path

import yaml

from .. import shared_storage
from ..config import ToolOverride, validate_auto_commit, validate_listing_overrides
from ..core.paths import valid_component
from ..core.privacy import normalize_tag
from ..mcp.rules import RULES
from .policy import ACTIONS, ADMIN_ACTIONS, FEATURES, Identity, Policy, Rule, Vault, path_parts

_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\Z")
_ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_TOOL_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")

TOOLS = frozenset(RULES)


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
    from ..mcp.responses import MAX_RESPONSE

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
