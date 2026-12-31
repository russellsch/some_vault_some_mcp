import argparse
import json
from pathlib import Path

import pytest
import yaml

from some_vault_some_mcp.vault import storage as shared_storage
from some_vault_some_mcp.config import VaultMcpConfig, load_config
from some_vault_some_mcp.permissions.commands import configure_operator_commands
from some_vault_some_mcp.permissions.config import load_shared


@pytest.fixture
def shared_file(tmp_path, monkeypatch):
    for name in (
        "VAULT_PATH", "LANCE_DB_PATH", "VAULT_API_KEY", "VAULT_ALLOW_UNAUTH_SSE",
        "VAULT_ENABLE_NOTE_EDITING", "VAULT_ENABLE_NOTE_SPLIT_APPLY", "VAULT_NOTE_SPLIT_GRAMMAR",
        "VAULT_MCP_OVERRIDES", "some_vault_some_mcp_OVERRIDES", "VAULT_EXCLUDED_TAGS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VAULT_LOCK_DIR", str(tmp_path / "locks"))
    data = {
        "index_root": str(tmp_path / "service"),
        "vaults": {
            "personal": {"path": str(tmp_path / "personal")},
            "work": {"path": str(tmp_path / "work")},
        },
        "profiles": {
            "standard": {"personal": [{"folder": "/", "allow": ["read", "edit"]}]},
        },
        "identities": {
            "assistant": {
                "token_env": "ASSISTANT_TOKEN",
                "profiles": ["standard"],
                "access": {"work": [{"folder": "/", "allow": ["read", "edit"]}]},
            },
            "local": {
                "token_env": "LOCAL_TOKEN",
                "access": {"personal": [{"folder": "/", "allow": ["read", "edit"]}]},
            },
        },
    }
    return data, tmp_path / "shared.yaml"


def load(shared_file):
    data, path = shared_file
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return load_shared(str(path))


def test_shared_policy_defaults_and_global_example(shared_file):
    settings, _ = shared_file
    policy = load(shared_file)
    assert policy.exclusions("assistant", "personal") == frozenset()
    assert policy.protected("personal") == frozenset()

    settings["privacy"] = {"excluded_tags": ["private", "medical"]}
    policy = load(shared_file)
    for identity in ("assistant", "local"):
        assert policy.exclusions(identity, "personal") == {"private", "medical"}
    assert policy.protected("personal") == {"private", "medical"}


def test_shared_privacy_combines_scopes_across_grants(shared_file):
    settings, _ = shared_file
    settings["privacy"] = {"excluded_tags": ["Secret"], "profiles": {"standard": {"excluded_tags": ["Private"]}}}
    settings["vaults"]["personal"]["privacy"] = {"excluded_tags": ["medical"]}
    settings["identities"]["assistant"]["privacy"] = {"excluded_tags": ["finance", "Cafe\u0301"]}
    settings["identities"]["local"]["privacy"] = {"excluded_tags": []}
    policy = load(shared_file)
    assert policy.exclusions("assistant", "personal") == {"secret", "medical", "private", "finance", "café"}
    assert policy.exclusions("assistant", "work") == {"secret", "private", "finance", "café"}
    assert policy.exclusions("local", "personal") == {"secret", "medical"}
    assert policy.protected("personal") == {"secret", "medical", "private", "finance", "café"}
    assert policy.protected("work") == {"secret", "private", "finance", "café"}
    assert "edit" in policy.actions("local", "personal", "Inbox.md")


def test_access_explain_checks_live_privacy(shared_file, monkeypatch, capsys):
    settings, config_path = shared_file
    settings["identities"]["assistant"]["privacy"] = {"excluded_tags": ["private"]}
    root = Path(settings["vaults"]["personal"]["path"])
    root.mkdir()
    note = root / "Inbox.md"
    load(shared_file)
    monkeypatch.setenv("VAULT_CONFIG", str(config_path))
    monkeypatch.setattr(shared_storage, "verify_root", lambda policy, vault: False)
    parser = argparse.ArgumentParser()
    configure_operator_commands(parser.add_subparsers(dest="command"))

    def explain(identity="assistant"):
        args = parser.parse_args(["access", "explain", "--identity", identity,
                                  "--vault", "personal", "--path", "Inbox.md"])
        args.func(args)
        output = capsys.readouterr().out
        assert "private/medical" not in output
        assert "private body" not in output
        return json.loads(output)

    grants = ["discover", "edit", "read"]
    report = explain()
    assert (report["actions"], report["privacy"]) == ([], "unavailable")
    monkeypatch.setattr(shared_storage, "verify_root", lambda policy, vault: True)
    report = explain()
    assert (report["actions"], report["privacy"]) == (grants, "prospective")
    note.write_text("Public body", encoding="utf-8")
    report = explain()
    assert (report["actions"], report["privacy"]) == (grants, "visible")
    note.write_text("private body #private/medical", encoding="utf-8")
    report = explain()
    assert (report["actions"], report["privacy"]) == ([], "excluded")
    assert report["trace"][0]["actions"] == grants
    report = explain("local")
    assert report["actions"] == grants
    assert "privacy" not in report
    note.write_bytes(b"\xff")
    report = explain()
    assert (report["actions"], report["privacy"]) == ([], "indeterminate")


@pytest.mark.parametrize("privacy", [
    {"excluded_tags": "private"},
    {"excluded_tags": ["#private"]},
    {"excluded_tags": ["private/"]},
    {"excluded_tags": ["a//b"]},
    {"excluded_tags": [42]},
    {"excluded_tags": ["private info"]},
    {"excluded_tags": None},
    {"profiles": {"unknown": {"excluded_tags": ["private"]}}},
])
def test_invalid_shared_privacy_is_rejected(shared_file, privacy):
    settings, _ = shared_file
    settings["privacy"] = privacy
    with pytest.raises(ValueError):
        load(shared_file)


def test_shared_policy_rejects_duplicate_keys_and_single_vault_env(shared_file, monkeypatch):
    settings, path = shared_file
    path.write_text(yaml.safe_dump(settings) + "privacy:\n  excluded_tags: []\n  excluded_tags: [private]\n",
                    encoding="utf-8")
    with pytest.raises(ValueError, match="parse VAULT_CONFIG"):
        load_shared(str(path))
    monkeypatch.setenv("VAULT_EXCLUDED_TAGS", "")
    with pytest.raises(ValueError, match="VAULT_EXCLUDED_TAGS"):
        load(shared_file)


def test_single_vault_tag_config(monkeypatch):
    monkeypatch.delenv("VAULT_EXCLUDED_TAGS", raising=False)
    assert load_config().excluded_tags == VaultMcpConfig().protected_tags == frozenset()
    monkeypatch.setenv("VAULT_EXCLUDED_TAGS", " Private ,Medical, Cafe\u0301 ")
    config = load_config()
    assert config.excluded_tags == config.protected_tags == {"private", "medical", "café"}
    monkeypatch.setenv("VAULT_EXCLUDED_TAGS", "private,,medical")
    with pytest.raises(ValueError, match="VAULT_EXCLUDED_TAGS"):
        load_config()
