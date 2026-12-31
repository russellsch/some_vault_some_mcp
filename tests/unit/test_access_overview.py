import argparse
import json

import pytest

from some_vault_some_mcp.vault import storage as shared_storage
from some_vault_some_mcp.permissions.commands import configure_operator_commands


@pytest.fixture
def parser():
    parser = argparse.ArgumentParser()
    configure_operator_commands(parser.add_subparsers(dest="command"))
    return parser


def test_overview_requires_a_single_selection(parser):
    for selection in ([], ["--identity", "reader", "--all"]):
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(["access", "list", *selection])
        assert exc.value.code == 2


def test_overview_preserves_uncertain_scope_and_defaults(parser, tmp_path, monkeypatch, capsys, operator_env):
    for vault in ("work", "other"):
        (tmp_path / vault).mkdir()
    config = tmp_path / "policy.yaml"
    config.write_text(f"""
index_root: {tmp_path}/index
features: {{images: false}}
vaults:
  work: {{path: {tmp_path}/work, privacy: {{excluded_tags: [private]}}}}
  other: {{path: {tmp_path}/other}}
profiles:
  split:
    work:
      - {{note: Open.md, allow: [read]}}
      - {{note: Draft.md, allow: [edit]}}
      - {{folder: Hidden/, deny: ['*']}}
    other:
      - {{note: Image.png, allow: [read]}}
identities:
  inferred: {{token_env: FIRST, profiles: [split]}}
  explicit: {{token_env: SECOND, profiles: [split], default_vault: work}}
  blocked: {{token_env: THIRD}}
  ambiguous: {{token_env: FOURTH, profiles: [split], default_vault: other}}
""")
    monkeypatch.setenv("VAULT_CONFIG", str(config))
    canonical = shared_storage.canonical_relative

    def fail_image(root, relative, **kwargs):
        if relative == "Image.png":
            raise OSError("SENTINEL")
        return canonical(root, relative, **kwargs)

    monkeypatch.setattr(shared_storage, "canonical_relative", fail_image)

    def run(*flags):
        args = parser.parse_args(["access", "list", "--all", *flags])
        args.func(args)
        captured = capsys.readouterr()
        assert not captured.err
        assert all(word not in captured.out for word in ("SENTINEL", "RW", "view_image", "edit_note", "FIRST"))
        return captured.out

    reports = json.loads(run())
    assert [row["identity"] for row in reports] == ["ambiguous", "blocked", "explicit", "inferred"]
    ambiguous, blocked, explicit, inferred = reports
    assert ambiguous["default_error"] == inferred["default_error"] == "UNCERTAIN"
    assert blocked["default_error"] == "VAULT_NOT_AVAILABLE"
    assert explicit["resolved_default"] == "work"
    other, work = inferred["vaults"]
    assert other["vault"] == "other" and other["accessible"] is None and other["storage"] == "available"
    assert work["vault"] == "work" and work["accessible"] is True and work["excluded_tags"] == ["private"]
    assert [rule["allow"] for rule in work["rules"]] == [["read"], ["edit"], []]

    args = parser.parse_args(["access", "list", "--identity", "explicit"])
    args.func(args)
    single = json.loads(capsys.readouterr().out)
    assert single["identity"] == "explicit"
    assert single["configured_default"] == single["resolved_default"] == "work"
    assert single["default_accessible"] is True
    assert single["vaults"][1]["rules"] == work["rules"]

    human = run("--human")
    assert human.count("resolved default: UNCERTAIN") == 2
    assert "resolved default: work" in human and "VAULT_NOT_AVAILABLE" in human
    rows = [line.split() for line in human.splitlines()]
    assert ["other", "?", "available"] in rows and ["work", "yes", "available"] in rows
    assert ["other", "no", "available"] in rows
    assert 'work excluded tags: ["private"]' in human
    assert 'profile:split note "Open.md" allow: read' in human
    assert 'profile:split note "Draft.md" allow: edit' in human
    assert 'profile:split folder "Hidden/" allow: - deny: *' in human
