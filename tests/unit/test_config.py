"""Unit tests for override file loader."""

import os
import tempfile
from pathlib import Path

import pytest
import yaml

from some_vault_some_mcp.config import ToolOverride, apply_override, load_overrides


def _write_override_file(data: dict) -> str:
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".yaml", delete=False, encoding="utf-8"
    ) as f:
        yaml.dump(data, f)
        return f.name


def test_empty_file_returns_empty():
    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        f.write("")
        path = f.name
    overrides, disabled, path_val = load_overrides(path)
    assert overrides == {}
    assert disabled == set()
    assert path_val == {"blocked_suffixes": [], "message": "", "excluded_dirs": []}


def test_missing_file_returns_empty():
    overrides, disabled, path_val = load_overrides("/tmp/does_not_exist_abc123.yaml")
    assert overrides == {}
    assert disabled == set()
    assert path_val == {}


def test_no_path_returns_empty(monkeypatch):
    monkeypatch.delenv("some_vault_some_mcp_OVERRIDES", raising=False)
    overrides, disabled, path_val = load_overrides(None)
    assert overrides == {}
    assert disabled == set()
    assert path_val == {}


def test_full_override():
    data = {
        "tools": {
            "get_note": {"name": "recall", "description": "Custom desc"},
            "list_notes": {"name": "scan"},
        },
        "disabled": ["vault_reindex"],
    }
    path = _write_override_file(data)
    overrides, disabled, _ = load_overrides(path)
    assert overrides["get_note"].name == "recall"
    assert overrides["get_note"].description == "Custom desc"
    assert overrides["list_notes"].name == "scan"
    assert overrides["list_notes"].description is None
    assert "vault_reindex" in disabled


def test_partial_override():
    data = {"tools": {"search": {"name": "find"}}}
    path = _write_override_file(data)
    overrides, disabled, _ = load_overrides(path)
    assert overrides["search"].name == "find"
    assert overrides["search"].description is None


def test_apply_override_full():
    overrides = {"get_note": ToolOverride(name="recall", description="Custom")}
    name, desc = apply_override("get_note", "Default desc", overrides)
    assert name == "recall"
    assert desc == "Custom"


def test_apply_override_name_only():
    overrides = {"get_note": ToolOverride(name="recall")}
    name, desc = apply_override("get_note", "Default desc", overrides)
    assert name == "recall"
    assert desc == "Default desc"


def test_apply_override_no_match():
    name, desc = apply_override("search", "Default", {})
    assert name == "search"
    assert desc == "Default"


def test_disabled_empty_list():
    data = {"tools": {}, "disabled": []}
    path = _write_override_file(data)
    _, disabled, _ = load_overrides(path)
    assert disabled == set()


def test_malformed_yaml_returns_empty():
    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        f.write("invalid: yaml: {unclosed")
        path = f.name
    overrides, disabled, path_val = load_overrides(path)
    assert overrides == {}
    assert disabled == set()
    assert path_val == {}


def test_path_validation_blocked_suffixes():
    data = {
        "path_validation": {
            "blocked_suffixes": [".old", ".bkp"],
            "message": "Don't use archive suffixes.",
        }
    }
    path = _write_override_file(data)
    _, _, path_val = load_overrides(path)
    assert path_val["blocked_suffixes"] == [".old", ".bkp"]
    assert path_val["message"] == "Don't use archive suffixes."


def test_path_validation_empty_section():
    data = {"path_validation": {}}
    path = _write_override_file(data)
    _, _, path_val = load_overrides(path)
    assert path_val["blocked_suffixes"] == []
    assert path_val["message"] == ""


def test_path_validation_missing_section():
    data = {"tools": {}}
    path = _write_override_file(data)
    _, _, path_val = load_overrides(path)
    assert path_val["blocked_suffixes"] == []
    assert path_val["message"] == ""


def test_invalid_mcp_port_falls_back(monkeypatch):
    from some_vault_some_mcp.config import load_config
    monkeypatch.setenv("MCP_PORT", "not-a-number")
    monkeypatch.delenv("some_vault_some_mcp_OVERRIDES", raising=False)
    monkeypatch.delenv("VAULT_MCP_OVERRIDES", raising=False)
    assert load_config().port == 3789


def test_vault_mcp_overrides_env_preferred(monkeypatch, tmp_path):
    from some_vault_some_mcp.config import load_overrides
    ov = tmp_path / "ov.yaml"
    ov.write_text("disabled:\n  - search\n", encoding="utf-8")
    monkeypatch.setenv("VAULT_MCP_OVERRIDES", str(ov))
    monkeypatch.delenv("some_vault_some_mcp_OVERRIDES", raising=False)
    _, disabled, _ = load_overrides()
    assert "search" in disabled


def test_excluded_dirs_from_env(monkeypatch):
    from some_vault_some_mcp.config import load_config
    monkeypatch.delenv("VAULT_MCP_OVERRIDES", raising=False)
    monkeypatch.delenv("some_vault_some_mcp_OVERRIDES", raising=False)
    monkeypatch.setenv("VAULT_EXCLUDED_DIRS", "external, Archive,,")
    assert load_config().excluded_dirs == ["external", "archive"]


def test_excluded_dirs_default_empty(monkeypatch):
    from some_vault_some_mcp.config import load_config
    monkeypatch.delenv("VAULT_MCP_OVERRIDES", raising=False)
    monkeypatch.delenv("some_vault_some_mcp_OVERRIDES", raising=False)
    monkeypatch.delenv("VAULT_EXCLUDED_DIRS", raising=False)
    assert load_config().excluded_dirs == []


def test_excluded_dirs_yaml_wins_over_env(monkeypatch):
    from some_vault_some_mcp.config import load_config
    path = _write_override_file({"excluded_dirs": ["Vendored", "  "]})
    monkeypatch.setenv("VAULT_MCP_OVERRIDES", path)
    monkeypatch.setenv("VAULT_EXCLUDED_DIRS", "external")
    assert load_config().excluded_dirs == ["vendored"]


def test_note_limit_defaults(monkeypatch):
    from some_vault_some_mcp.config import load_config

    monkeypatch.delenv("VAULT_MAX_READ_RESPONSE_BYTES", raising=False)
    monkeypatch.delenv("VAULT_MAX_SOURCE_BYTES", raising=False)
    config = load_config()
    assert config.max_read_response_bytes == 12288
    assert config.max_source_bytes == 8388608


@pytest.mark.parametrize("name,value", [
    ("VAULT_MAX_READ_RESPONSE_BYTES", "511"),
    ("VAULT_MAX_READ_RESPONSE_BYTES", "1.5"),
    ("VAULT_MAX_SOURCE_BYTES", "0"),
    ("VAULT_MAX_SOURCE_BYTES", "-1"),
    ("VAULT_MAX_SOURCE_BYTES", "8MiB"),
    ("VAULT_MAX_SOURCE_BYTES", str(2**63)),
])
def test_invalid_note_limits(monkeypatch, name, value):
    from some_vault_some_mcp.config import load_config

    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        load_config()
