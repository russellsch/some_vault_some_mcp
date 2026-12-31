"""Local permission checks. Never turn a failed lookup into a successful denial."""

import json
import os
import sys

from .. import shared_storage
from ..config import VaultMcpConfig, note_limits
from ..core.note_source import EditError
from . import inspection
from .config import OverrideError, _mapping, _read_yaml, _strings, load_shared
from .policy import ACTIONS, path_parts
from ..shared_runtime import checked_path, logical_path


def _suite(filename, policy):
    data = _mapping(_read_yaml(filename, "suite"), "suite", {"tests"})
    cases = data.get("tests")
    if not isinstance(cases, list) or not cases:
        raise ValueError("Expected a nonempty test list")
    names = set()
    for case in cases:
        _mapping(case, "case", {"name", "identity", "vault", "path", "expect"})
        name = case.get("name")
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError("Invalid or duplicate case name")
        names.add(name)
        if case.get("identity") not in policy.identities or case.get("vault") not in policy.vaults:
            raise ValueError("Unknown identity or vault")
        if "path" not in case:
            expect = _mapping(case.get("expect"), "expect", {"accessible"})
            if type(expect.get("accessible")) is not bool:
                raise ValueError("Expected boolean accessibility")
            continue
        path = logical_path(case["path"])
        if "?" in path or "[" in path:
            raise ValueError("Wildcard selectors are unsupported")
        expect = _mapping(case.get("expect"), "expect", {"actions", "privacy"})
        actions = _strings(expect.get("actions"), "actions")
        if set(actions) - ACTIONS:
            raise ValueError("Unknown action")
        expect["actions"] = sorted(actions)
        if "privacy" in expect:
            if (not path.lower().endswith(".md") or expect["privacy"] not in ("visible", "excluded")
                    or expect["privacy"] == "excluded" and actions):
                raise ValueError("Invalid privacy expectation")
    return cases


def _decision(policy, identity, vault, path, limit, *, explain=False):
    try:
        configured = policy.vaults[vault].path
        root = shared_storage.physical_root(configured)
        claim = root.lstat()
        if not shared_storage.verify_root(policy, vault, expected=claim):
            return {}, "Storage unavailable"

        def unchanged():
            return shared_storage.physical_root(configured) == root and os.path.samestat(claim, root.lstat())

        eligible = policy.inspect_eligibility(identity, vault, root=root)
        if eligible is None:
            return {}, "Vault eligibility uncertain"
        if path is None:
            if not unchanged():
                return {}, "Vault root changed"
            return {"accessible": eligible}, None
        config = VaultMcpConfig(vault_path=str(root), shared_vault=vault, root_identity=claim,
                                max_source_bytes=limit)
        before = None
        prospective = False
        if path in ("", "/"):
            canonical = "/"
        else:
            target = checked_path(config, path, managed=True, prospective=explain)
            canonical = target.relative_to(root).as_posix()
            try:
                before = target.lstat()
            except FileNotFoundError:
                if not explain:
                    raise
                prospective = True
        report = inspection.explain(policy, identity, vault, canonical, checked_config=config, prospective=prospective)
        if not eligible and report["actions"]:
            return {}, "Vault and path decisions disagree"
        if prospective:
            report["prospective"] = True
        if report.get("privacy") in ("indeterminate", "unavailable"):
            return report, "Privacy classification uncertain"
        if before is not None:
            after = checked_path(config, path, managed=True).lstat()
            if not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns:
                return {}, "File changed during check"
        if not unchanged():
            return {}, "Vault root changed"
        return report, None
    except (OSError, ValueError, EditError):
        return {}, "Cannot verify exact path or compare rules"


def _trace(report):
    trace = report["trace"][0]
    for rule in trace["matching"]:
        print("    Source   ", inspection.render_rule(rule))
    for reason in trace["implications"]:
        print("    Reason   ", reason)
    if not trace["actions"]:
        print("    Reason    Path denied" if trace["denied"] else "    Reason    No matching grant")
    print("    Privacy  ", report.get("privacy", "not evaluated"))


def explain_human(policy, identity, vault, path):
    path_parts(path, root=True)
    report, reason = _decision(policy, identity, vault, path, note_limits().source, explain=True)
    print(f"{identity} | {vault} | {json.dumps(path)}")
    if report.get("prospective"):
        print("    Prospective path")
    if report:
        _trace(report)
    if reason:
        print("    INCONCLUSIVE", reason)
    else:
        print("    Actions  ", json.dumps(report["actions"]))


def run_suite(filename):
    source = "policy"
    try:
        policy = load_shared(os.environ.get("VAULT_CONFIG", ""))
        limit = note_limits().source
        source = "suite"
        cases = _suite(filename, policy)
    except Exception as exc:
        # YAML constructors and validators can include operator input in exception text.
        if isinstance(exc, OverrideError):
            source = "overrides"
        print(f"Invalid or unreadable {source}", file=sys.stderr)
        return 2

    passed = failed = uncertain = 0
    for case in cases:
        name = json.dumps(case["name"])[1:-1]
        identity, vault, path = case["identity"], case["vault"], case.get("path")
        expect = case["expect"]
        try:
            report, reason = _decision(policy, identity, vault, path, limit)
        except Exception:
            report, reason = {}, "Evaluation error"
        if reason:
            uncertain += 1
            print("INCONCLUSIVE ", name)
            print("    Reason   ", reason)
            continue
        actual = {key: report.get(key) for key in expect}
        if actual == expect:
            passed += 1
            print("PASS ", name)
            continue
        failed += 1
        print("FAIL ", name)
        print(f"    {identity} | {vault}" + (f" | {json.dumps(path)}" if path else ""))
        print("    Expected ", json.dumps(expect, sort_keys=True))
        print("    Actual   ", json.dumps(actual, sort_keys=True))
        if path:
            _trace(report)
    print(f"\n{passed} passed | {failed} failed | {uncertain} inconclusive")
    return 2 if uncertain else int(bool(failed))
