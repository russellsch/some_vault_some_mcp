"""Read-only overview of configured scopes for shared-vault operators."""

import json

from ..vault import storage as vault_storage
from .inspection import render_rule, rule_report
from .policy import Policy, resolve_default


def print_overview(policy: Policy, human: bool) -> None:
    storage = {
        key: "available" if vault_storage.verify_root(policy, key) else "unavailable"
        for key in sorted(policy.vaults)
    }
    reports = []
    for name, identity in sorted(policy.identities.items()):
        default = identity.default_vault or policy.default_vault
        eligible = {key: policy.inspect_eligibility(name, key) for key in storage}
        vaults = [
            {"vault": key, "accessible": eligible[key], "storage": status,
             "excluded_tags": sorted(policy.exclusions(name, key)),
             "rules": [rule_report(rule) for rule in identity.rules[key]]}
            for key, status in storage.items()
        ]
        report = {"identity": name, "configured_default": default, "vaults": vaults}
        try:
            report["resolved_default"] = resolve_default(default, eligible)
        except ValueError as exc:
            report["default_error"] = str(exc)
        reports.append(report)

    if not human:
        print(json.dumps(reports, sort_keys=True))
        return

    print("Eligibility means some granted scope. Tool and feature availability may differ.")
    labels = {True: "yes", False: "no", None: "?"}
    width = max(len("Vault"), *map(len, storage))
    for report in reports:
        result = report.get("resolved_default") or report["default_error"]
        print(f"\n{report['identity']}  configured default: {report['configured_default'] or '-'}  "
              f"resolved default: {result}")
        print(f"{'Vault':{width}}  Eligible  Storage")
        for vault in report["vaults"]:
            print(f"{vault['vault']:{width}}  {labels[vault['accessible']]:8}  {vault['storage']}")
        for vault in report["vaults"]:
            if vault["excluded_tags"]:
                print(f"  {vault['vault']} excluded tags: {json.dumps(vault['excluded_tags'])}")
            for rule in vault["rules"]:
                print(f"  {vault['vault']} {render_rule(rule)}")
