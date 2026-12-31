"""Execution contracts that cannot be inferred from client-facing annotations."""

import subprocess
import sys

import pytest

from some_vault_some_mcp.config import ToolOverride, VaultMcpConfig
from some_vault_some_mcp.mcp.catalog import tool_catalog
from some_vault_some_mcp.mcp.dispatch import HANDLERS
from some_vault_some_mcp.mcp.rules import RULES


def test_static_requirements_do_not_load_server():
    subprocess.run([sys.executable, "-c",
                    "import sys; from some_vault_some_mcp.mcp.rules import RULES; assert 'fastmcp' not in sys.modules"],
                   check=True)


def test_complete_catalog(tmp_path):
    cfg = VaultMcpConfig(vault_path=str(tmp_path), db_path="", enable_note_editing=True,
                         enable_images=True, enable_note_split_apply=True, note_split_grammar="basic-v1")
    catalog = tool_catalog(cfg, False, shared=True)
    assert catalog.keys() == RULES.keys() == HANDLERS.keys()
    for name, spec in catalog.items():
        assert callable(spec.handler) and spec.signature.__name__ == name and spec.description
    cfg.tool_overrides = {"get_note": ToolOverride(name="list_vaults")}
    with pytest.raises(ValueError, match="Duplicate tool name"):
        tool_catalog(cfg, False, shared=True)


@pytest.mark.parametrize("names,worker,activation,write,transaction,preflight", [
    ("list_vaults", "gateway", False, False, False, False),
    ("search", "search", False, False, False, False),
    ("get_note get_tags list_files get_backlinks view_image read_canvas", "read", False, False, False, False),
    ("edit_note patch_note append_to_note create_image", "change", True, True, False, False),
    ("plan_note_split get_note_split_status", "change", False, False, False, True),
    ("apply_note_split undo_note_split finalize_note_split move_note", "change", True, True, True, True),
    ("vault_reindex", "index", True, False, False, False),
    ("vault_index_status", "change", False, False, False, False),
])
def test_execution_rules(names, worker, activation, write, transaction, preflight):
    for name in names.split():
        rule = RULES[name].execution
        assert (rule.worker, rule.check_activation, rule.write_lock, rule.transaction, rule.preflight) == (
            worker, activation, write, transaction, preflight), name
