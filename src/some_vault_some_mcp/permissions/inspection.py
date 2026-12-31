"""Explain a path decision without treating failed privacy inspection as denial."""

import json
import os
from pathlib import Path

from ..vault import storage
from ..vault.paths import path_parts
from .policy import Comparison, _effective, _matches, _matching


def rule_report(rule) -> dict:
    selector = {"folder": "/".join(rule.parts) + "/"} if rule.folder else {"note": "/".join(rule.parts)}
    return {"source": rule.source, **selector, "allow": sorted(rule.allow), "deny": sorted(rule.deny)}


def render_rule(rule: dict) -> str:
    selector = "folder" if "folder" in rule else "note"
    return (f"{rule['source']} {selector} {json.dumps(rule[selector])} "
            f"allow: {', '.join(rule['allow']) or '-'} deny: {', '.join(rule['deny']) or '-'}")


def explain(policy, identity_id: str, vault_id: str, rel_path: str, *, checked_config=None, prospective=False) -> dict:
    parts = path_parts(rel_path, root=True)
    rules = policy._rules(identity_id, vault_id)
    trace = []
    if checked_config is not None:
        # The operator already verified the canonical file. Require a definite match for every rule.
        comparisons = (Comparison(Path(checked_config.vault_path)),)
        canonical = parts
    else:
        comparisons = policy._comparisons(vault_id)
        try:
            canonical = comparisons[0].canonical(parts)
        except (OSError, ValueError):
            canonical = None
    for comparison in comparisons:
        matches = [_matches(canonical, rule, comparison) for rule in rules] if canonical is not None else []
        if checked_config is not None and None in matches:
            raise ValueError("Uncertain rule comparison")
        matching = _matching(rules, matches, optimistic=comparison.optimistic) if canonical is not None else ()
        actions = _effective(matching, root=not canonical)
        granted = frozenset().union(*(rule.allow for rule in matching))
        denied = frozenset().union(*(rule.deny for rule in matching))
        implications = []
        if "read" in actions:
            implications.append("Read implies discovery")
        if "discover" in denied:
            implications.append("Denying discovery removes read")
        trace.append({
            "comparison": {"root_available": comparison.root is not None,
                           "optimistic": comparison.optimistic},
            "matching": [rule_report(rule) for rule in matching],
            "granted": sorted(granted),
            "denied": sorted(denied),
            "implications": implications,
            "actions": sorted(actions),
        })
    actions = trace[0]["actions"]
    report = {"identity": identity_id, "vault": vault_id, "path": rel_path,
              "actions": actions, "trace": trace}
    excluded = policy.exclusions(identity_id, vault_id)
    if actions and excluded and rel_path.lower().endswith(".md"):
        if prospective:
            privacy = "prospective"
        elif checked_config is not None:
            privacy = _classify(policy, checked_config, rel_path, excluded)
        else:
            privacy = _explain_privacy(policy, vault_id, rel_path, excluded)
        report["privacy"] = privacy
        if privacy not in {"visible", "prospective"}:
            report["actions"] = []
    return report


def _explain_privacy(policy, vault_id: str, rel_path: str, excluded: frozenset[str]) -> str:
    from ..config import load_config
    from ..core.note_source import EditError
    from ..vault.storage import checked_path

    try:
        root = storage.physical_root(policy.vaults[vault_id].path)
        claim = root.stat()
    except (OSError, ValueError):
        return "unavailable"
    if not storage.verify_root(policy, vault_id):
        return "unavailable"

    config = load_config()
    config.vault_path = str(root)
    config.shared_vault = vault_id
    config.active.identity = claim
    try:
        path = checked_path(config, rel_path, prospective=True, managed=True)
        try:
            path.lstat()
        except FileNotFoundError:
            if not os.path.samestat(claim, os.stat(root, follow_symlinks=False)):
                return "unavailable"
            return "prospective"
        return _classify(policy, config, rel_path, excluded)
    except (OSError, ValueError, EditError):
        return "indeterminate"


def _classify(policy, config, rel_path, excluded):
    from ..core.note_source import EditError
    from ..core.privacy import classify, hidden
    from ..vault.storage import read_bytes

    try:
        tags = classify(read_bytes(config, rel_path), policy.protected(config.shared_vault))
    except (OSError, ValueError, EditError):
        return "indeterminate"
    if tags is None:
        return "indeterminate"
    return "excluded" if hidden(tags, excluded) else "visible"
