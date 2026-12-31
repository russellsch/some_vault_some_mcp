"""Shared fixtures for the whole test tree."""

import os

import pytest


@pytest.fixture(autouse=True)
def _reset_excluded_dirs():
    """Clear the configured extra excluded folders after every test so the
    module-level set in core.paths cannot leak between tests."""
    from some_vault_some_mcp.vault.paths import configure_excluded_dirs
    yield
    configure_excluded_dirs(())


@pytest.fixture
def operator_env(monkeypatch, tmp_path):
    for key in list(os.environ):
        if key.startswith("VAULT_") or key.upper() in {
            "LANCE_DB_PATH", "SOME_VAULT_SOME_MCP_OVERRIDES", "CLAUDE_VAULT_TOKEN", "CODEX_VAULT_TOKEN",
        }:
            monkeypatch.delenv(key)
    monkeypatch.setenv("VAULT_LOCK_DIR", str(tmp_path / "locks"))
