"""Config loader for tool overrides and server settings.

Reads some_vault_some_mcp_OVERRIDES env var for the path to the per-agent YAML
override file. Override file structure:

    tools:
      <default_tool_name>:
        name: <custom_name>
        description: <custom_desc>
    disabled:
      - <tool_name>

Override application happens at registration time (not per-call).
"""

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .core.note_source import MAX_SOURCE, NoteLimits
from .mcp.responses import MAX_RESPONSE
from .core.privacy import normalize_tag

logger = logging.getLogger(__name__)


@dataclass
class ToolOverride:
    name: str | None = None
    description: str | None = None


@dataclass
class VaultMcpConfig:
    vault_path: str = ""
    db_path: str = ""
    transport: str = "sse"
    host: str = "127.0.0.1"
    port: int = 3789
    api_key: str = ""
    allow_unauth_sse: bool = False
    soft_delete_is_permanent: bool = False
    tool_overrides: dict[str, ToolOverride] = field(default_factory=dict)
    disabled_tools: set[str] = field(default_factory=set)
    blocked_path_suffixes: list[str] = field(default_factory=list)
    blocked_suffix_message: str = ""
    # Folder names (any depth) hidden from the index and from listings.
    excluded_dirs: list[str] = field(default_factory=list)
    enable_images: bool = False
    enable_note_editing: bool = False
    git_auto_commit_enabled: bool = False
    git_auto_commit_interval_seconds: int = 300
    max_read_response_bytes: int = MAX_RESPONSE
    max_source_bytes: int = MAX_SOURCE
    enable_note_split_apply: bool = False
    note_split_grammar: str = ""
    split_scan_max_file_bytes: int = 16 * 1024**2
    split_scan_max_total_bytes: int = 512 * 1024**2
    split_scan_max_files: int = 50_000
    # Server-owned activation state, never supplied by a client.
    shared_vault: str | None = None
    activation: str = field(default='', repr=False, compare=False)
    root_lock: object | None = field(default=None, repr=False, compare=False)
    root_identity: os.stat_result | None = field(default=None, repr=False, compare=False)
    excluded_tags: frozenset[str] = frozenset()
    protected_tags: frozenset[str] = frozenset()

    def private_index_path(self) -> str:
        from urllib.parse import urlsplit
        from .shared_storage import validate_layout

        # LanceDB accepts URIs, but generation manifests use local filesystem paths.
        raw = Path(self.db_path)
        if not self.db_path or (not raw.drive and urlsplit(str(self.db_path)).scheme):
            raise ValueError("Set LANCE_DB_PATH to a local filesystem path outside the vault")
        path = raw.expanduser().resolve()
        root = Path(self.vault_path).resolve(strict=True)
        # Resolve mount aliases as well as filesystem-specific case and Unicode aliases.
        try:
            validate_layout(str(path), [str(root)])
            for parent in (path, *path.parents):
                try:
                    if parent.samefile(root):
                        raise ValueError("Overlapping directories")
                except FileNotFoundError:
                    continue
        except ValueError as exc:
            raise ValueError("Set LANCE_DB_PATH outside the vault when VAULT_EXCLUDED_TAGS is enabled") from exc
        return str(path)

    def __post_init__(self):
        validate_listing_overrides(self.tool_overrides, self.disabled_tools)
        validate_auto_commit(self.git_auto_commit_enabled, self.git_auto_commit_interval_seconds)
        for name, ceiling in (("split_scan_max_file_bytes", 64 * 1024**2),
                              ("split_scan_max_total_bytes", 4 * 1024**3),
                              ("split_scan_max_files", 1_000_000)):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= ceiling:
                raise ValueError(f"VAULT_{name.upper()} must be between 1 and {ceiling}.")
        if self.split_scan_max_file_bytes > self.split_scan_max_total_bytes:
            raise ValueError("VAULT_SPLIT_SCAN_MAX_FILE_BYTES exceeds VAULT_SPLIT_SCAN_MAX_TOTAL_BYTES.")


def validate_listing_overrides(overrides, disabled):
    if {"list_notes", "list_canvases"} & (set(overrides) | set(disabled)):
        raise ValueError("Migrate retired list_notes/list_canvases overrides to list_files. "
                         "Review disabled kinds before enabling list_files.")


def validate_auto_commit(enabled, interval):
    import threading

    if type(enabled) is not bool:
        raise ValueError("git_auto_commit.enabled must be a boolean.")
    if type(interval) is not int or not 1 <= interval <= threading.TIMEOUT_MAX:
        raise ValueError("git_auto_commit.interval_seconds must be a positive integer within the platform timer range.")


def load_overrides(
    override_path: str | None = None,
) -> tuple[dict[str, ToolOverride], set[str], dict]:
    """Load tool overrides from YAML file.

    Returns (overrides_dict, disabled_set, path_validation_dict).
    All empty on missing/empty file.

    path_validation_dict keys:
      blocked_suffixes: list[str]
      message: str
      excluded_dirs: list[str]
    """
    path = (
        override_path
        or os.getenv("VAULT_MCP_OVERRIDES")
        or os.getenv("some_vault_some_mcp_OVERRIDES", "")  # legacy name, kept for compat
    )
    if not path:
        return {}, set(), {}

    p = Path(path)
    if not p.exists():
        logger.info(f"Override file not found at {path} — using defaults")
        return {}, set(), {}

    try:
        raw = p.read_text(encoding="utf-8")
        data = yaml.safe_load(raw) or {}
    except Exception as e:
        logger.warning(f"Failed to parse override file {path}: {e} — using defaults")
        return {}, set(), {}

    overrides: dict[str, ToolOverride] = {}
    tools_data = data.get("tools") or {}
    for default_name, spec in tools_data.items():
        if not isinstance(spec, dict):
            continue
        overrides[str(default_name)] = ToolOverride(
            name=spec.get("name"),
            description=spec.get("description"),
        )

    disabled_raw = data.get("disabled") or []
    disabled = {str(t) for t in disabled_raw if t}

    pv = data.get("path_validation") or {}
    path_validation = {
        "blocked_suffixes": [str(s) for s in (pv.get("blocked_suffixes") or []) if s],
        "message": str(pv.get("message") or ""),
        "excluded_dirs": _normalize_dir_names(data.get("excluded_dirs") or []),
    }

    return overrides, disabled, path_validation


def _normalize_dir_names(raw) -> list[str]:
    """Strip, lowercase and drop empty folder names. Accepts a list or a
    comma-separated string."""
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    return [str(s).strip().lower() for s in items if s and str(s).strip()]


def _byte_setting(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None:
        return default
    value = value.strip()
    if not value.isascii() or not value.isdecimal():
        raise ValueError(f"{name} must be a decimal integer.")
    try:
        return int(value)
    except ValueError:
        raise ValueError(f"{name} is too large.") from None


def note_limits() -> NoteLimits:
    return NoteLimits(
        _byte_setting("VAULT_MAX_READ_RESPONSE_BYTES", MAX_RESPONSE),
        _byte_setting("VAULT_MAX_SOURCE_BYTES", MAX_SOURCE),
    )


def load_config() -> VaultMcpConfig:
    """Build VaultMcpConfig from environment variables."""
    overrides, disabled, path_validation = load_overrides()
    raw = os.getenv("VAULT_SOFT_DELETE_IS_PERMANENT", "").strip().lower()
    auto_commit = os.getenv("VAULT_GIT_AUTO_COMMIT", "false").strip().lower()
    if auto_commit not in {"true", "false"}:
        raise ValueError("VAULT_GIT_AUTO_COMMIT must be true or false.")

    port_raw = os.getenv("MCP_PORT", "3789")
    try:
        port = int(port_raw)
    except ValueError:
        logger.warning(f"Invalid MCP_PORT={port_raw!r} — falling back to 3789")
        port = 3789

    # YAML path_validation takes precedence; env vars are the fallback.
    blocked = path_validation.get("blocked_suffixes") or [
        s.strip()
        for s in os.getenv("VAULT_BLOCKED_PATH_SUFFIXES", "").split(",")
        if s.strip()
    ]
    blocked_message = path_validation.get("message") or os.getenv(
        "VAULT_BLOCKED_SUFFIX_MESSAGE", ""
    )
    excluded_dirs = path_validation.get("excluded_dirs") or _normalize_dir_names(
        os.getenv("VAULT_EXCLUDED_DIRS", "")
    )
    raw_tags = os.getenv("VAULT_EXCLUDED_TAGS", "").strip()
    try:
        excluded_tags = frozenset(normalize_tag(tag.strip()) for tag in raw_tags.split(",")) if raw_tags else frozenset()
    except ValueError:
        raise ValueError("VAULT_EXCLUDED_TAGS must contain comma-separated bare tag names.") from None

    limits = note_limits()
    return VaultMcpConfig(
        enable_images=os.getenv("VAULT_ENABLE_IMAGES", "").strip().lower() == "true",
        git_auto_commit_enabled=auto_commit == "true",
        git_auto_commit_interval_seconds=_byte_setting("VAULT_GIT_AUTO_COMMIT_INTERVAL_SECONDS", 300),
        enable_note_split_apply=os.getenv("VAULT_ENABLE_NOTE_SPLIT_APPLY", "").strip().lower() == "true",
        note_split_grammar=os.getenv("VAULT_NOTE_SPLIT_GRAMMAR", "").strip(),
        split_scan_max_file_bytes=_byte_setting("VAULT_SPLIT_SCAN_MAX_FILE_BYTES", VaultMcpConfig.split_scan_max_file_bytes),
        split_scan_max_total_bytes=_byte_setting("VAULT_SPLIT_SCAN_MAX_TOTAL_BYTES", VaultMcpConfig.split_scan_max_total_bytes),
        split_scan_max_files=_byte_setting("VAULT_SPLIT_SCAN_MAX_FILES", VaultMcpConfig.split_scan_max_files),
        max_read_response_bytes=limits.response,
        max_source_bytes=limits.source,
        vault_path=os.getenv("VAULT_PATH", ""),
        db_path=os.getenv("LANCE_DB_PATH", "./data/vault.lance"),
        transport=os.getenv("MCP_TRANSPORT", "sse"),
        host=os.getenv("MCP_HOST", "127.0.0.1"),
        port=port,
        api_key=os.getenv("VAULT_API_KEY", ""),
        allow_unauth_sse=os.getenv("VAULT_ALLOW_UNAUTH_SSE", "").strip().lower()
        in ("1", "true", "yes"),
        soft_delete_is_permanent=raw in ("1", "true", "yes"),
        tool_overrides=overrides,
        disabled_tools=disabled,
        blocked_path_suffixes=blocked,
        blocked_suffix_message=blocked_message,
        excluded_dirs=excluded_dirs,
        excluded_tags=excluded_tags,
        protected_tags=excluded_tags,
        enable_note_editing=os.getenv("VAULT_ENABLE_NOTE_EDITING", "").strip().lower() == "true",
    )


def apply_override(
    default_name: str,
    default_desc: str,
    overrides: dict[str, ToolOverride],
) -> tuple[str, str]:
    """Return (name, description) with any override applied."""
    override = overrides.get(default_name)
    if override is None:
        return default_name, default_desc
    name = override.name if override.name else default_name
    desc = override.description if override.description else default_desc
    return name, desc
