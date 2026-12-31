"""Daily note settings, path validation and calendar rules."""

import json
import logging
import re
from calendar import monthrange
from datetime import datetime, timedelta
from pathlib import Path

from some_vault_some_mcp.core.dates import format_moment_date, parse_date_str
from some_vault_some_mcp.core.paths import resolve_internal, resolve_vault_path, VaultPathError, ensure_md_extension

logger = logging.getLogger(__name__)

_DATE_FIELDS = {
    "YYYY": "%Y", "YY": "%y", "MMMM": "%B", "MMM": "%b", "MM": "%m", "M": "%m",
    "DDDD": "%j", "DDD": "%j", "DD": "%d", "D": "%d", "dddd": "%A", "ddd": "%a",
    "HH": "%H", "H": "%H", "hh": "%I", "h": "%I", "mm": "%M", "m": "%M", "ss": "%S", "s": "%S",
}
_DATE_FORMAT_PART = re.compile(
    r"\[[^\]]*\]|" + "|".join(sorted((*_DATE_FIELDS, "Do", "Mo", "dd", "Q"), key=len, reverse=True))
    + r"|[\s\S]"
)


def _daily_path_error() -> ValueError:
    """Return the intentionally content-free error used for bad config paths."""
    return ValueError("Invalid daily note path")


def _validated_daily_relpath(vault_path: str, rel_path: str) -> str:
    """Validate a computed daily path and return its canonical vault-relative form.

    Daily-note settings are configuration, rather than a direct tool argument, so
    they need their own lexical check before the normal vault resolver.  In
    particular, Windows absolute paths would otherwise be ordinary filenames on
    POSIX hosts.
    """
    if not isinstance(rel_path, str) or "\0" in rel_path:
        raise _daily_path_error()

    normalized = rel_path.replace("\\", "/")
    if (
        normalized.startswith("/")
        or re.match(r"^[A-Za-z]:", normalized)
        or any(part == ".." for part in normalized.split("/"))
        or any(part.lower() in {".obsidian", ".git", ".trash"} for part in normalized.split("/"))
    ):
        raise _daily_path_error()

    try:
        resolved = Path(resolve_vault_path(vault_path, normalized))
        return resolved.relative_to(Path(vault_path).resolve()).as_posix()
    except (VaultPathError, ValueError, OSError):
        raise _daily_path_error() from None


def _get_daily_note_config(vault_path: str) -> dict:
    """Read .obsidian/daily-notes.json. Falls back to defaults if not found."""
    defaults = {"folder": "", "format": "YYYY-MM-DD"}
    try:
        config_full_path = resolve_internal(vault_path, ".obsidian/daily-notes.json")
        config_path = Path(config_full_path)
    except VaultPathError as e:
        logger.warning(f"Could not resolve daily notes config path: {e}")
        return defaults
    if not config_path.exists():
        return defaults
    try:
        raw = config_path.read_text(encoding="utf-8")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return defaults
        folder = parsed.get("folder", "")
        date_format = parsed.get("format", "YYYY-MM-DD")
        if not isinstance(folder, str) or not isinstance(date_format, str) or not date_format:
            return defaults
        return {
            "folder": folder,
            "format": date_format,
            "template": str(parsed.get("template", "")) if parsed.get("template") else None,
        }
    except Exception as e:
        logger.warning(f"Failed to read daily notes config: {e}")
        return defaults


def _join_daily_path(config: dict, formatted: str) -> str:
    folder = config.get("folder", "").strip().replace("\\", "/")
    return (folder.rstrip("/") + "/" if folder else "") + ensure_md_extension(formatted.replace("\\", "/"))


def _daily_path(config: dict, captured: datetime) -> tuple[str, str]:
    formatted = format_moment_date(captured, config["format"])
    return _join_daily_path(config, formatted), formatted


def _shared_daily_settings(vault_path: str) -> dict:
    from some_vault_some_mcp.shared_storage import path_is_safe

    if not path_is_safe(vault_path, ".obsidian/daily-notes.json", prospective=True):
        raise _daily_path_error()
    return _get_daily_note_config(vault_path)


def _daily_rule_dates(config: dict, parts: tuple[str, ...], *, folder: bool):
    # shortcut: formats that cannot be inverted by strptime use live and generic
    # calendar witnesses, extend token inversion if historical-only grants need them.
    pattern = "".join(
        _DATE_FIELDS.get(token, token.removeprefix("[").removesuffix("]").replace("%", "%%"))
        for token in _DATE_FORMAT_PART.findall(config["format"])
    )
    settings = {"folder": config.get("folder", "").replace("%", "%%")}
    pattern_parts = _join_daily_path(settings, pattern).split("/")
    if folder:
        if len(parts) >= len(pattern_parts):
            return
        pattern_parts = pattern_parts[:len(parts)]
    elif len(parts) != len(pattern_parts):
        return
    if not parts:
        return
    source, pattern = "/".join(parts), "/".join(pattern_parts)
    if "%Y" not in pattern and "%y" not in pattern:
        source += "/2000"
        pattern += "/%Y"
    try:
        first = datetime.strptime(source, pattern)
    except (ValueError, re.error):
        return
    # Dates named explicitly use local midnight. The live clock is checked separately.
    first = datetime(first.year, first.month, first.day)
    if not folder:
        yield first
        return
    # A folder rule can select a month or year. Probe all its dates so individual
    # denied files cannot hide a daily tool for the remaining permitted days.
    if "%d" in pattern or "%j" in pattern:
        days = 1
    elif any(field in pattern for field in ("%m", "%b", "%B")):
        days = monthrange(first.year, first.month)[1] - first.day + 1
    else:
        days = (datetime(first.year, 12, 31) - first).days + 1
    for offset in range(days):
        yield first + timedelta(days=offset)
