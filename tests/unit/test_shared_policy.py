import argparse
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from some_vault_some_mcp.vault import storage as shared_storage
from some_vault_some_mcp.permissions.commands import configure_operator_commands
from some_vault_some_mcp.permissions.config import load_shared


@pytest.fixture
def settings(tmp_path, monkeypatch):
    work, personal = tmp_path / "work", tmp_path / "personal"
    work.mkdir()
    personal.mkdir()
    for name in (
        "VAULT_PATH", "LANCE_DB_PATH", "VAULT_API_KEY", "VAULT_ALLOW_UNAUTH_SSE",
        "VAULT_ENABLE_NOTE_EDITING", "VAULT_ENABLE_NOTE_SPLIT_APPLY", "VAULT_NOTE_SPLIT_GRAMMAR",
        "VAULT_MCP_OVERRIDES", "some_vault_some_mcp_OVERRIDES", "VAULT_EXCLUDED_DIRS",
    ):
        monkeypatch.delenv(name, raising=False)
    data = {
        "index_root": str(tmp_path / "service"),
        "default_vault": "work",
        "features": {"canvas": False},
        "vaults": {
            "work": {"path": str(work), "features": {"daily_notes": False}},
            "personal": {"path": str(personal), "features": {"canvas": True}},
        },
        "profiles": {
            "researcher": {"work": [
                {"folder": "/", "allow": ["discover"]},
                {"folder": "Research/", "allow": ["read", "edit", "append"]},
                {"folder": "Research/Private/", "deny": ["*"]},
            ]},
        },
        "identities": {
            "researcher": {"token_env": "MV_TOKEN_ONE", "profiles": ["researcher"], "access": {
                "work": [{"note": "Research/Budget.md", "deny": ["read", "edit"]}],
            }},
            "bot": {"token_env": "MV_TOKEN_TWO", "default_vault": "personal", "access": {
                "personal": [{"note": "Inbox.md", "allow": ["append"]}],
            }},
        },
    }
    return data, tmp_path / "shared.yaml"


def configured(settings):
    data, path = settings
    path.write_text(yaml.safe_dump(data))
    return load_shared(str(path))


def test_systemd_example_permissions(settings):
    data, path = settings
    example = Path(shared_storage.__file__).parents[1] / "systemd" / "vaults.example.yaml"
    policy_data = yaml.safe_load(example.read_text(encoding="utf-8"))
    policy_data["index_root"] = data["index_root"]
    for name, vault in policy_data["vaults"].items():
        vault["path"] = data["vaults"][name]["path"]
    policy = configured((policy_data, path))
    for identity in ("codex", "claude"):
        assert policy.resolve(identity, None) == "work"
        assert policy.actions(identity, "work", "Private/Plan.md") == set()
    assert policy.actions("codex", "work", "Projects/Plan.md") == {"discover", "read", "create", "edit"}
    assert policy.actions("claude", "work", "Projects/Plan.md") == {"discover", "read"}
    assert policy.actions("codex", "personal", "Inbox.md") == set()
    assert policy.actions("claude", "personal", "Inbox.md") == {"append"}


def test_policy_and_operator_explain_agree(settings, monkeypatch, capsys):
    policy = configured(settings)
    assert policy.actions("researcher", "work", "Research/Plan.md") == {"discover", "read", "edit", "append"}
    assert policy.actions("researcher", "work", "Research/Budget.md") == {"discover", "append"}
    assert policy.actions("researcher", "work", "Research/Private/Ideas.md") == set()
    assert policy.actions("researcher", "work", "Researching/Outside.md") == {"discover"}
    assert policy.actions("researcher", "work", "Research/.obsidian/Secret.md") == set()
    assert policy.actions("bot", "personal", "Inbox.md") == {"append"}
    assert policy.resolve("bot", None) == "personal"
    assert policy.resolve("researcher", None) == "work"
    with pytest.raises(ValueError, match="VAULT_NOT_AVAILABLE"):
        policy.resolve("bot", "work")

    parser = argparse.ArgumentParser()
    configure_operator_commands(parser.add_subparsers(dest="command"))
    monkeypatch.setenv("VAULT_CONFIG", str(settings[1]))
    args = parser.parse_args(["access", "explain", "--identity", "researcher", "--vault", "work",
                              "--path", "Research/Private/Ideas.md"])
    args.func(args)
    report = json.loads(capsys.readouterr().out)
    assert report["actions"] == []
    assert any(rule["deny"] == ["*"] for rule in report["trace"][0]["matching"])

    args = parser.parse_args(["config", "validate"])
    args.func(args)
    assert json.loads(capsys.readouterr().out) == {
        "configuration": "valid", "storage": {"personal": "available", "work": "available"},
    }
    assert not Path(policy.index_root).exists()


@pytest.mark.parametrize("key", ["allow", "deny"])
@pytest.mark.parametrize("name", ["delete", "permanent_delete"])
def test_obsolete_delete_actions_fail_validation(settings, key, name):
    data, _ = settings
    data["profiles"]["researcher"]["work"].append({"folder": "/", key: [name]})
    with pytest.raises(ValueError, match="Unknown or invalid access action"):
        configured(settings)


def test_tool_scope_requires_matching_actions_on_the_same_file(settings):
    data, _ = settings
    data["identities"]["bot"]["access"] = {"personal": [
        {"note": "Inbox.md", "allow": ["read", "create"]},
        {"note": "Report.md", "allow": ["edit"]},
        {"note": "Meeting.canvas", "allow": ["read", "edit"]},
    ]}
    policy = configured(settings)
    assert {feature for feature, enabled in policy.vaults["personal"].features.items() if not enabled} == {"images"}
    assert not policy.vaults["work"].features["canvas"]
    assert not policy.vaults["work"].features["daily_notes"]
    assert policy.permits_tool("bot", "personal", "search")
    assert not policy.permits_tool("bot", "personal", "edit_note")
    assert policy.permits_tool("bot", "personal", "update_canvas_node")
    assert not policy.permits_tool("bot", "personal", "unclassified")
    assert policy.may_read_prefix("bot", "personal", "")
    assert not policy.may_read_prefix("bot", "personal", "Unreadable")
    assert not policy.may_read_prefix("researcher", "work", "Research/Private")


def test_offline_eligibility_recomputes_for_live_directory(settings):
    data, _ = settings
    data.pop("default_vault")
    bot = data["identities"]["bot"]
    bot.pop("default_vault")
    bot["access"]["work"] = [
        {"note": "A.md", "allow": ["read"]},
        {"note": "a.md", "deny": ["discover"]},
    ]
    root = Path(data["vaults"]["work"]["path"])
    root.rmdir()
    policy = configured(settings)
    assert not root.exists()
    assert policy.eligibility("bot", "work") is None
    assert policy.read_eligibility("bot", "work") is None
    with pytest.raises(ValueError, match="VAULT_REQUIRED"):
        policy.resolve("bot", None)
    with pytest.raises(ValueError, match="VAULT_NOT_AVAILABLE"):
        policy.resolve("bot", "work")

    root.mkdir()
    (root / "A.md").write_text("note")
    case_sensitive = not (root / "a.md").exists()
    assert policy.accessible("bot", "work") is case_sensitive
    assert bool(policy.actions("bot", "work", "A.md")) is case_sensitive


@pytest.mark.parametrize("invalid", ["overlap", "unknown-profile", "unknown-action", "empty-grant", "invalid-feature",
                                    "same-credential", "unknown-default", "duplicate-key", "reserved-path"])
def test_invalid_policy_fails_closed(settings, invalid):
    data, path = settings
    if invalid == "duplicate-key":
        path.write_text(yaml.safe_dump(data) + "default_vault: personal\n")
        with pytest.raises(ValueError, match="parse VAULT_CONFIG"):
            load_shared(str(path))
        return
    if invalid == "overlap":
        data["vaults"]["personal"]["path"] = data["vaults"]["work"]["path"] + "/missing"
    elif invalid == "unknown-profile":
        data["identities"]["researcher"]["profiles"] = ["unknown"]
    elif invalid == "unknown-action":
        data["profiles"]["researcher"]["work"][0]["allow"] = ["edit:all"]
    elif invalid == "empty-grant":
        data["profiles"]["researcher"]["work"][0]["allow"] = []
    elif invalid == "invalid-feature":
        data["vaults"]["personal"]["features"]["canvas"] = "true"
    elif invalid == "same-credential":
        data["identities"]["bot"]["token_env"] = data["identities"]["researcher"]["token_env"]
    elif invalid == "unknown-default":
        data["identities"]["bot"]["default_vault"] = "unknown"
    elif invalid == "reserved-path":
        data["profiles"]["researcher"]["work"][0]["folder"] = ".git/"
    with pytest.raises(ValueError):
        configured(settings)


def test_network_credentials_and_strict_overrides(settings, monkeypatch):
    _, path = settings
    configured(settings)
    monkeypatch.setenv("MV_TOKEN_ONE", "local-fixture-token-" + "1" * 32)
    monkeypatch.setenv("MV_TOKEN_TWO", "local-fixture-token-" + "1" * 32)
    with pytest.raises(ValueError, match="must be distinct"):
        load_shared(str(path), require_tokens=True)
    monkeypatch.setenv("MV_TOKEN_TWO", "local-fixture-token-" + "2" * 32)
    load_shared(str(path), require_tokens=True)

    override = path.with_name("overrides.yaml")
    monkeypatch.setenv("VAULT_MCP_OVERRIDES", str(override))
    with pytest.raises(ValueError, match="shared overrides"):
        configured(settings)
    override.write_text("tools: {get_note: {name: read_canvas}}")
    with pytest.raises(ValueError, match="collides"):
        configured(settings)
    override.write_text("disabled: [get_note]\npath_validation: {blocked_suffixes: [.bak]}\nexcluded_dirs: Private")
    policy = configured(settings)
    assert policy.disabled_tools == {"get_note"}
    assert policy.path_validation["blocked_suffixes"] == [".bak"]
    assert policy.blocked_suffixes == [".bak"]
    assert policy.discovery_exclusions == ["private"]


def test_path_policy_uses_observed_semantics_for_each_parent(settings, monkeypatch):
    data, _ = settings
    root = Path(data["vaults"]["personal"]["path"])
    insensitive, sensitive = root / "Insensitive", root / "Sensitive"
    insensitive.mkdir()
    sensitive.mkdir()
    default = shared_storage._case_rules

    def case_rules(path):
        if path in (sensitive, insensitive):
            return path == sensitive, False
        return default(path)

    monkeypatch.setattr(shared_storage, "_case_rules", case_rules)
    data["identities"]["bot"]["access"]["personal"] = [
        {"folder": "/", "allow": ["create"]},
        {"note": "Insensitive/A.md", "deny": ["create"]},
        {"note": "Sensitive/A.md", "deny": ["create"]},
    ]
    policy = configured(settings)
    assert policy.actions("bot", "personal", "Insensitive/a.md") == set()
    assert policy.actions("bot", "personal", "Sensitive/a.md") == {"create"}


def test_existing_unicode_rule_uses_native_entry(settings):
    data, _ = settings
    root = Path(data["vaults"]["personal"]["path"])
    composed, decomposed = "Café.md", "Cafe\N{COMBINING ACUTE ACCENT}.md"
    (root / composed).write_text("private")
    aliases = (root / decomposed).exists()
    if not aliases:
        (root / decomposed).write_text("public")
    data["identities"]["bot"]["access"]["personal"] = [
        {"folder": "/", "allow": ["read"]},
        {"note": composed, "deny": ["*"]},
    ]
    policy = configured(settings)
    assert policy.actions("bot", "personal", composed) == set()
    assert policy.actions("bot", "personal", decomposed) == (set() if aliases else {"read", "discover"})


def test_daily_discovery_respects_configured_folder(settings):
    policy = configured(settings)
    root = Path(policy.vaults["personal"].path)
    data, _ = settings
    data["identities"]["bot"]["access"]["personal"] = [{"note": "Inbox.md", "allow": ["read", "create"]}]
    config = root / ".obsidian" / "daily-notes.json"
    config.parent.mkdir()
    config.write_text('{"folder":"Daily/"}')
    policy = configured(settings)
    assert not policy.permits_tool("bot", "personal", "get_daily_note")
    assert not policy.permits_tool("bot", "personal", "create_daily_note")
    data["identities"]["bot"]["access"]["personal"].append({"folder": "Daily/", "allow": ["read", "create"]})
    policy = configured(settings)
    assert policy.permits_tool("bot", "personal", "get_daily_note")
    assert policy.permits_tool("bot", "personal", "create_daily_note")
    from some_vault_some_mcp.notes.handlers import daily_target

    assert daily_target(SimpleNamespace(root=str(root)), "1984-02-29")[:2] == (
        "Daily/1984-02-29.md", "1984-02-29",
    )


def test_move_scope_needs_distinct_destination_and_authorized_audience(settings):
    data, _ = settings
    source = {"note": "Source.md", "allow": ["read", "move", "create"]}
    destination = {"note": "Destination.md", "allow": ["create"]}
    data["identities"]["researcher"]["profiles"] = []
    data["identities"]["researcher"]["access"]["work"] = [source]
    assert not configured(settings).permits_tool("researcher", "work", "move_note")

    data["identities"]["researcher"]["access"]["work"].append(destination)
    assert configured(settings).permits_tool("researcher", "work", "move_note")

    data["identities"]["bot"]["access"]["work"] = [{"note": "Destination.md", "allow": ["discover"]}]
    assert not configured(settings).permits_tool("researcher", "work", "move_note")
    source["allow"].append("share")
    assert configured(settings).permits_tool("researcher", "work", "move_note")


def test_move_scope_requires_sharing_when_listing_visibility_increases(settings, monkeypatch):
    data, _ = settings
    monkeypatch.setenv("VAULT_EXCLUDED_DIRS", "Source")
    source = {"folder": "Source/", "allow": ["read", "move"]}
    data["identities"]["researcher"]["profiles"] = []
    data["identities"]["researcher"]["access"]["work"] = [
        source, {"note": "Destination.md", "allow": ["create"]},
    ]
    data["identities"]["bot"]["access"]["work"] = [{"folder": "/", "allow": ["discover"]}]
    assert not configured(settings).permits_tool("researcher", "work", "move_note")
    source["allow"].append("share")
    assert configured(settings).permits_tool("researcher", "work", "move_note")


def test_split_scope_checks_generated_sibling_permissions_and_undo(settings):
    data, _ = settings
    source = {"note": "Plan.md", "allow": ["read", "edit"]}
    child = {"note": "Plan-0001-part.md", "allow": ["read", "edit"]}
    data["identities"]["researcher"]["profiles"] = []
    data["identities"]["researcher"]["access"]["work"] = [source, child]
    assert not configured(settings).permits_tool("researcher", "work", "plan_note_split")
    assert configured(settings).permits_tool("researcher", "work", "finalize_note_split")

    source["allow"].append("create")
    child["allow"].append("create")
    data["identities"]["bot"]["access"]["work"] = [{"note": child["note"], "allow": ["discover"]}]
    assert not configured(settings).permits_tool("researcher", "work", "plan_note_split")

    data["identities"]["bot"]["access"]["work"].append({"note": source["note"], "allow": ["discover"]})
    policy = configured(settings)
    assert policy.permits_tool("researcher", "work", "plan_note_split")
    assert policy.permits_tool("researcher", "work", "apply_note_split")
    assert not policy.permits_tool("researcher", "work", "undo_note_split")

    source["allow"].append("delete_soft")
    child["allow"].append("delete_soft")
    data["vaults"]["work"]["features"]["splitting"] = False
    policy = configured(settings)
    assert not policy.permits_tool("researcher", "work", "plan_note_split")
    assert not policy.permits_tool("researcher", "work", "apply_note_split")
    assert policy.permits_tool("researcher", "work", "get_note_split_status")
    assert policy.permits_tool("researcher", "work", "undo_note_split")
    assert policy.permits_tool("researcher", "work", "finalize_note_split")


def test_shared_lock_path_cannot_overlap_any_vault_or_index(settings, monkeypatch):
    data, path = settings
    vault = Path(data["vaults"]["personal"]["path"])
    alias = path.with_name("alias")
    alias.symlink_to(vault, target_is_directory=True)
    for lock_path in (vault / "locks", alias / "locks"):
        monkeypatch.setenv("VAULT_LOCK_DIR", str(lock_path))
        with pytest.raises(ValueError, match="VAULT_LOCK_DIR must stay outside all vaults"):
            configured(settings)

    monkeypatch.setenv("VAULT_LOCK_DIR", str(Path(data["index_root"]) / "locks"))
    with pytest.raises(ValueError, match="separate storage"):
        configured(settings)

    separate = path.with_name("locks")
    monkeypatch.setenv("VAULT_LOCK_DIR", str(separate))
    configured(settings)
    assert not separate.exists()


def test_strict_blocked_suffixes_take_precedence_and_env_is_loaded_once(settings, monkeypatch):
    _, path = settings
    monkeypatch.setenv("VAULT_BLOCKED_PATH_SUFFIXES", " .backup , .tmp ")
    env_policy = configured(settings)
    assert env_policy.blocked_suffixes == [".backup", ".tmp"]

    override = path.with_name("overrides.yaml")
    override.write_text("path_validation: {blocked_suffixes: [off]}")
    monkeypatch.setenv("VAULT_MCP_OVERRIDES", str(override))
    yaml_policy = configured(settings)
    assert yaml_policy.path_validation["blocked_suffixes"] == ["off"]
    assert yaml_policy.blocked_suffixes == ["off"]
    monkeypatch.setenv("VAULT_BLOCKED_PATH_SUFFIXES", ".new")
    assert env_policy.blocked_suffixes == [".backup", ".tmp"]
    assert yaml_policy.blocked_suffixes == ["off"]


@pytest.mark.parametrize("selector, allowed", [
    ({"note": "Daily/1984/02/29.md"}, True),
    ({"note": "Daily/1983/02/29.md"}, False),
    ({"folder": "Daily/1984/02/"}, True),
])
def test_daily_custom_historical_grants_match_reachable_dates(settings, selector, allowed):
    from some_vault_some_mcp.notes.handlers import daily_target

    data, _ = settings
    data["identities"]["bot"]["access"]["personal"] = [
        {**selector, "allow": ["read", "create"]},
        {"note": "Daily/1984/02/01.md", "deny": ["*"]},
    ]
    policy = configured(settings)
    root = Path(policy.vaults["personal"].path)
    config = root / ".obsidian" / "daily-notes.json"
    config.parent.mkdir()
    config.write_text('{"folder":"Daily/","format":"YYYY/MM/DD"}')
    assert policy.permits_tool("bot", "personal", "get_daily_note") is allowed
    assert policy.permits_tool("bot", "personal", "create_daily_note") is allowed
    if allowed:
        assert daily_target(SimpleNamespace(root=str(root)), "1984-02-29")[:2] == (
            "Daily/1984/02/29.md", "1984/02/29",
        )
    else:
        with pytest.raises(ValueError, match="Invalid date"):
            daily_target(SimpleNamespace(root=str(root)), "1983-02-29")


def test_daily_blocked_suffix_disables_create_only(settings, monkeypatch):
    data, _ = settings
    data["identities"]["bot"]["access"]["personal"] = [{"folder": "/", "allow": ["read", "create"]}]
    monkeypatch.setenv("VAULT_BLOCKED_PATH_SUFFIXES", ".md")
    policy = configured(settings)

    assert policy.permits_tool("bot", "personal", "get_daily_note")
    assert not policy.permits_tool("bot", "personal", "create_daily_note")


def test_unknown_prospective_unicode_does_not_widen_access(settings, monkeypatch):
    data, _ = settings
    monkeypatch.setattr(shared_storage, "_case_rules", lambda path: (False, True))
    data["identities"]["bot"]["access"]["personal"] = [
        {"folder": "/", "allow": ["create"]},
        {"note": "Café.md", "allow": ["read"], "deny": ["create"]},
    ]
    policy = configured(settings)
    granted, possible = policy.action_bounds("bot", "personal", "Cafe\N{COMBINING ACUTE ACCENT}.md")
    assert granted == set()
    assert possible == {"create", "read", "discover"}
