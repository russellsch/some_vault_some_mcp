"""Exercise the documented operator suite against disposable shared storage."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from some_vault_some_mcp import cli
from some_vault_some_mcp.vault import storage as shared_storage

README = (Path(__file__).parents[2] / "README.md").read_text(encoding="utf-8")


@pytest.fixture
def walkthrough(tmp_path, monkeypatch, operator_env):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VAULT_CONFIG", str(tmp_path / "vaults.yaml"))
    monkeypatch.setenv("VAULT_MCP_OVERRIDES", str(tmp_path / "overrides.yaml"))
    Path("overrides.yaml").write_text("{}")
    example = Path(cli.__file__).parent / "systemd/vaults.example.yaml"
    policy = yaml.safe_load(example.read_text())
    policy["index_root"] = str(tmp_path / "indexes")
    policy["privacy"] = {"excluded_tags": ["private"]}
    for vault, spec in policy["vaults"].items():
        (tmp_path / vault).mkdir()
        spec["path"] = str(tmp_path / vault)
    Path("work/Projects").mkdir()
    Path("work/Private").mkdir()
    Path("work/Projects/Open.md").write_bytes(b"Public sample")
    Path("work/Projects/Restricted.md").write_bytes(b"Sample #private")
    Path("work/Private/Plan.md").write_bytes(b"Public sample")
    suite = re.search(r"[`~]{3}yaml\n(tests:\n.*?)\n[`~]{3}", README, re.S)
    return policy, yaml.safe_load(suite[1])["tests"]


def write_inputs(policy, cases):
    Path("vaults.yaml").write_text(yaml.safe_dump(policy))
    Path("permissions.test.yaml").write_text(yaml.safe_dump({"tests": cases}))


@pytest.fixture
def run(monkeypatch, capsys, caplog):
    monkeypatch.setattr(sys, "argv", ["some-vault-some-mcp", "access", "test", "permissions.test.yaml"])

    def check(status, cases=(), *, failed=(), uncertain=(), source="suite"):
        with pytest.raises(SystemExit) as exit_info:
            cli.main()
        out, err = capsys.readouterr()
        assert exit_info.value.code == status, (out, err)
        for secret in ("SENTINEL", "Public sample", "#private", "Traceback", "!!bool"):
            assert secret not in out + err + caplog.text
        if not cases:
            assert not out and len(err.splitlines()) == 1 and source in err
            return
        assert not err
        results = re.findall(r"^(PASS|FAIL|INCONCLUSIVE)\s+(.+)$", out, re.M)
        assert results == [
            ("FAIL" if i in failed else "INCONCLUSIVE" if i in uncertain else "PASS", case["name"])
            for i, case in enumerate(cases, 1)
        ]
        passed = len(cases) - len(failed) - len(uncertain)
        assert f"{passed} passed | {len(failed)} failed | {len(uncertain)} inconclusive" in out
        if failed:
            assert "expected" in out.lower() and "actual" in out.lower()
        return out

    return check


@pytest.mark.parametrize(("change", "failed"), [
    ("original", ()), ("remove-deny", (3,)), ("add-edit", (1,)), ("deny-all", (1, 2, 5)),
    ("remove-profile", (5,)), ("remove-direct", (5,)), ("inbox", (4,)), ("expect-inbox", ()),
    ("ignore-privacy", (2,)), ("wrong-privacy", (2,)), ("public-as-excluded", (1,)),
])
def test_walkthrough(walkthrough, run, change, failed):
    policy, cases = walkthrough
    assert len(cases) == 5
    rules = policy["profiles"]["work_reader"]["work"]
    writer = policy["identities"]["codex"]
    if change == "remove-deny":
        rules.pop()
    elif change == "add-edit":
        rules[0]["allow"].append("edit")
    elif change == "deny-all":
        rules[0] = {"folder": "/", "deny": ["*"]}
    elif change == "remove-profile":
        del writer["profiles"]
    elif change == "remove-direct":
        del writer["access"]
    elif change in ("inbox", "expect-inbox"):
        writer["access"]["personal"] = [{"note": "Inbox.md", "allow": ["append"]}]
        cases[3]["expect"]["accessible"] = change == "expect-inbox"
    elif change == "ignore-privacy":
        cases[1]["expect"] = {"actions": ["discover", "read"]}
    elif change == "wrong-privacy":
        cases[1]["expect"]["privacy"] = "visible"
    elif change == "public-as-excluded":
        cases[0]["expect"] = {"actions": [], "privacy": "excluded"}
    write_inputs(policy, cases)
    run(int(bool(failed)), cases, failed=failed)


@pytest.mark.parametrize("fault", ["basename", "offline", "utf8", "conflict", "mixed"])
def test_uncertain(walkthrough, run, monkeypatch, fault):
    policy, cases = walkthrough
    cases = cases[:2]
    if fault in ("basename", "mixed"):
        cases[0]["path"] = "Open.md"
        if fault == "mixed":
            cases[1]["expect"]["privacy"] = "visible"
    elif fault == "offline":
        Path("work").rename("offline")
    elif fault == "utf8":
        Path("work/Projects/Open.md").write_bytes(b"SENTINEL\xff")
    elif fault == "conflict":
        compare = shared_storage.compare_prefix

        def uncertain(root, left, right):
            if left == ("Projects",) and right == ("Private",):
                return None
            return compare(root, left, right)

        monkeypatch.setattr(shared_storage, "compare_prefix", uncertain)
    write_inputs(policy, cases)
    run(2, cases, failed=(2,) if fault == "mixed" else (),
        uncertain=(1, 2) if fault in ("offline", "conflict") else (1,))


@pytest.mark.parametrize("invalid", [
    {"name": " "}, {"identity": "SENTINEL"}, {"vault": "SENTINEL"}, {"typo": True},
    {"path": "a" * 4097}, {"path": "../secret.md"}, {"path": "Projects/*.md"},
    {"path": "Open?.md"}, {"path": "Open[12].md"}, {"path": "image.png"}, {"expect": {"actions": ["read", "read"]}},
    {"expect": {"actions": ["SENTINEL"]}}, {"expect": {"actions": [], "typo": True}},
    {"expect": {"actions": ["read"], "privacy": "excluded"}}, {"expect": {"accessible": True}},
    {"expect": {"actions": [], "privacy": "unknown"}}, {"expect": {"actions": "read"}},
])
def test_preflight_rejects_late_invalid_case(walkthrough, run, invalid):
    policy, cases = walkthrough
    cases[-1].update(invalid)
    write_inputs(policy, cases)
    run(2)


@pytest.mark.parametrize("invalid", [
    "tests: []", "duplicate-key", "tests: [!!bool SENTINEL]",
    "overrides.yaml", "vaults.yaml", "override-timestamp", "duplicate-name", "alias", "extra-field", "non-boolean",
])
def test_invalid_inputs(walkthrough, run, invalid):
    policy, cases = walkthrough
    if invalid == "duplicate-name":
        cases[1]["name"] = cases[0]["name"]
    elif invalid == "alias":
        cases[1]["expect"] = cases[0]["expect"]
    elif invalid == "non-boolean":
        cases[3]["expect"]["accessible"] = 0
    write_inputs(policy, cases)
    if invalid.endswith(".yaml"):
        Path(invalid).write_text("disabled: !!bool SENTINEL")
    elif invalid == "override-timestamp":
        Path("overrides.yaml").write_text("disabled: !!timestamp SENTINEL")
        invalid = "overrides.yaml"
    elif invalid.startswith("tests:"):
        Path("permissions.test.yaml").write_text(invalid)
    elif invalid == "duplicate-key":
        path = Path("permissions.test.yaml")
        path.write_text("tests: []\n" + path.read_text())
    elif invalid == "extra-field":
        with Path("permissions.test.yaml").open("a") as stream:
            stream.write("SENTINEL: true\n")
    run(2, source={"overrides.yaml": "overrides", "vaults.yaml": "policy"}.get(invalid, "suite"))


def test_inputs_read_once_and_no_writes(walkthrough, run, monkeypatch, tmp_path):
    policy, cases = walkthrough
    write_inputs(policy, cases)
    monkeypatch.setenv("CODEX_VAULT_TOKEN", "SENTINEL")
    reads = {"vaults.yaml": 0, "permissions.test.yaml": 0, "overrides.yaml": 0}
    read = Path.read_text

    def changing_input(path, *args, **kwargs):
        data = read(path, *args, **kwargs)
        if path.name in reads:
            reads[path.name] += 1
            if path.name == "overrides.yaml":
                path.write_text("disabled: !!bool SENTINEL")
        return data

    def snapshot():
        return {p: p.read_bytes() if p.is_file() else None for p in tmp_path.rglob("*")}

    before = snapshot()
    before[tmp_path / "overrides.yaml"] = b"disabled: !!bool SENTINEL"
    monkeypatch.setattr(Path, "read_text", changing_input)
    run(0, cases)
    assert set(reads.values()) == {1}
    assert snapshot() == before


@pytest.mark.parametrize("size", [13, 14])
def test_source_limit(walkthrough, run, monkeypatch, size):
    policy, cases = walkthrough
    monkeypatch.setenv("VAULT_MAX_SOURCE_BYTES", "13")
    Path("work/Projects/Open.md").write_bytes(b"x" * size)
    write_inputs(policy, cases[:1])
    run(0 if size == 13 else 2, cases[:1], uncertain=() if size == 13 else (1,))


@pytest.mark.parametrize("status", [0, 1, 2])
def test_deployment_shell(walkthrough, monkeypatch, status):
    policy, cases = walkthrough
    if status == 1:
        policy["profiles"]["work_reader"]["work"].pop()
    monkeypatch.delenv("VAULT_CONFIG")
    monkeypatch.setenv("PYTHONIOENCODING", "ascii")
    monkeypatch.setenv("PATH", f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}")
    blocks = re.findall(r"[`~]{3}(?:sh|bash)\n(.*?)\n[`~]{3}", README, re.S)
    command, = [block for block in blocks if "access test permissions.test.yaml" in block]
    if os.name == "nt":
        monkeypatch.setenv("VAULT_CONFIG", str(Path("vaults.yaml").resolve()))
        argv = command.splitlines()[-1].split()
    else:
        setup, = [block for block in blocks if "systemd/vaults.example.yaml" in block]
        # Run the documented setup under a typical umask, including the index directory.
        monkeypatch.setenv("TMPDIR", str(Path.cwd()))
        repo = Path(__file__).resolve().parents[2]
        result = subprocess.run(["sh", "-c", "umask 022; " + setup + " && pwd"], cwd=repo,
                                capture_output=True, text=True, check=True)
        example = Path(result.stdout.strip())
        policy["index_root"] = str(example / "indexes")
        for key, spec in policy["vaults"].items():
            spec["path"] = str(example / key)
        monkeypatch.chdir(example)
        argv = ["sh", "-c", command]
    if status == 2:
        Path("work/Projects/Open.md").unlink()
    write_inputs(policy, cases)
    result = subprocess.run(argv, capture_output=True, text=True)
    assert result.returncode == status, result
    assert "inconclusive" in result.stdout


def test_eligibility_lookup_failure(walkthrough, run, monkeypatch):
    policy, cases = walkthrough
    cases = [cases[3]]
    access = policy["identities"]["codex"]["access"]
    canonical = shared_storage.canonical_relative

    def broken(root, relative, **kwargs):
        if relative == "Inbox.md":
            raise PermissionError("SENTINEL")
        return canonical(root, relative, **kwargs)

    monkeypatch.setattr(shared_storage, "canonical_relative", broken)
    write_inputs(policy, cases)
    run(0, cases)
    access["personal"] = [{"note": "Inbox.md", "allow": ["append"]}]
    write_inputs(policy, cases)
    run(2, cases, uncertain=(1,))
    access["personal"].append({"note": "Other.md", "allow": ["read"]})
    write_inputs(policy, cases)
    run(1, cases, failed=(1,))


def test_failed_rule_comparison_is_never_a_denial(walkthrough, run, monkeypatch):
    policy, cases = walkthrough
    policy["profiles"]["work_reader"]["work"] = [{"note": "Projects/Open.md", "allow": ["read"]}]
    case = cases[1]
    case["expect"] = {"actions": []}
    write_inputs(policy, [case])
    run(0, [case])
    compare = shared_storage.compare_prefix
    calls = 0

    def fail_once(root, left, right):
        nonlocal calls
        if left == ("Projects", "Restricted.md") and right == ("Projects", "Open.md"):
            calls += 1
            if calls == 1:
                return None
        return compare(root, left, right)

    monkeypatch.setattr(shared_storage, "compare_prefix", fail_once)
    run(2, [case], uncertain=(1,))
    assert calls == 1


def test_read_grant_compared_once(walkthrough, run, monkeypatch):
    policy, cases = walkthrough
    cases[0]["expect"] = {"actions": []}
    write_inputs(policy, cases[:1])
    compare = shared_storage.compare_prefix
    calls = 0

    def count(root, left, right):
        nonlocal calls
        if left == ("Projects",) and right == ("Private",):
            calls += 1
            if calls > 1:
                raise PermissionError("SENTINEL")
        return compare(root, left, right)

    monkeypatch.setattr(shared_storage, "compare_prefix", count)
    run(1, cases[:1], failed=(1,))
    assert calls == 1


def test_unverified_targets(walkthrough, run):
    policy, cases = walkthrough
    target = Path("work/Projects/Open.md")
    Path("work/Other.md").hardlink_to(target)
    paths = ["Projects", "Other.md"]
    if os.name != "nt":
        Path("work/Alias.md").symlink_to(target.resolve())
        paths.append("Alias.md")
    cases = [dict(name=p, identity="claude", vault="work", path=p, expect={"actions": []}) for p in paths]
    write_inputs(policy, cases)
    run(2, cases, uncertain=range(1, len(cases) + 1))


def test_human_explanation(walkthrough, monkeypatch, capsys):
    policy, cases = walkthrough
    write_inputs(policy, cases)
    Path("work/Privateer").mkdir()
    Path("work/Privateer/Plan.md").write_text("Public sample")

    def explain(path):
        monkeypatch.setattr(sys, "argv", ["cli", "access", "explain", "--identity", "claude",
                                          "--vault", "work", "--path", path, "--human"])
        cli.main()
        out = capsys.readouterr().out
        assert "claude" in out and "work" in out and path in out
        assert "#private" not in out and "Public sample" not in out
        return out

    assert "Path denied" in explain("Private/Plan.md")
    sibling = explain("Privateer/Plan.md")
    assert "profile:work_reader" in sibling and "Read implies discovery" in sibling
    assert '["discover", "read"]' in sibling and "visible" in sibling
    assert "Prospective" in explain("Future.md")
    excluded = explain("Projects/Restricted.md")
    assert "excluded" in excluded and "[]" in excluded
    Path("work/Projects/Restricted.md").write_bytes(b"\xff")
    assert "INCONCLUSIVE" in explain("Projects/Restricted.md")


def test_uncertain_extra_allow_cannot_hide_proven_eligibility(walkthrough, run):
    policy, cases = walkthrough
    policy["identities"]["codex"]["access"]["personal"] = [
        {"note": f"Future/{name}.md", "allow": ["read"]} for name in ("Café", "Résumé")
    ]
    cases[3]["expect"]["accessible"] = True
    write_inputs(policy, [cases[3]])
    run(0, [cases[3]])


@pytest.mark.parametrize("deny", ["*", "read", "discover"])
def test_uncertain_extra_allow_cannot_override_denial(walkthrough, run, deny):
    policy, cases = walkthrough
    policy["identities"]["codex"]["access"]["personal"] = [
        {"folder": "/", "deny": [deny]},
        {"note": "Future/Café.md", "allow": ["read"]},
        {"note": "Future/Résumé.md", "allow": ["read"]},
    ]
    write_inputs(policy, [cases[3]])
    run(0, [cases[3]])


def test_failed_lookup_cannot_override_blanket_denial(walkthrough, run):
    policy, cases = walkthrough
    Path("personal/Blocked").touch()
    rules = [{"note": "Blocked/Note.md", "allow": ["read"]}]
    policy["identities"]["codex"]["access"]["personal"] = rules
    write_inputs(policy, [cases[3]])
    run(2, [cases[3]], uncertain=(1,))
    rules.append({"folder": "/", "deny": ["*"]})
    write_inputs(policy, [cases[3]])
    run(0, [cases[3]])


@pytest.mark.parametrize("change", ["root", "remove", "replace"])
def test_storage_change_during_check(walkthrough, run, monkeypatch, change):
    from some_vault_some_mcp.permissions import inspection

    policy, cases = walkthrough
    case = cases[2]  # A path denial needs no privacy read to detect replacement.
    write_inputs(policy, [case])
    if change == "root":
        verify = shared_storage.verify_root

        def swap(*args, **kwargs):
            result = verify(*args, **kwargs)
            Path("work").rename("old")
            Path("work/Private").mkdir(parents=True)
            Path("work/Private/Plan.md").touch()
            return result

        monkeypatch.setattr(shared_storage, "verify_root", swap)
    else:
        explain = inspection.explain

        def change_file(*args, **kwargs):
            path = Path("work/Private/Plan.md")
            path.rename(path.with_suffix(".old"))
            if change == "replace":
                path.touch()
            return explain(*args, **kwargs)

        monkeypatch.setattr(inspection, "explain", change_file)
    run(2, [case], uncertain=(1,))
