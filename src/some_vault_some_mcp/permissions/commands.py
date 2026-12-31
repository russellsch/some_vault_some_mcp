"""Local operator commands for configuration and access checks."""

import argparse
import json
import os
import sys

from .. import shared_storage
from .config import load_shared
from .inspection import explain, rule_report


def _run_operator(args) -> None:
    if args.operation == "test":
        from .checks import run_suite
        raise SystemExit(run_suite(args.file))
    try:
        policy = load_shared(os.environ.get("VAULT_CONFIG", ""))
        if args.command == "config":
            output = {"configuration": "valid", "storage": {
                vault_id: "available" if shared_storage.verify_root(policy, vault_id) else "unavailable"
                for vault_id in sorted(policy.vaults)
            }}
        elif args.operation == "list" and args.all:
            from .overview import print_overview
            return print_overview(policy, args.human)
        elif args.operation == "list" and args.human:
            raise ValueError("Use --human with --all")
        else:
            identity = policy.identities.get(args.identity)
            if identity is None:
                raise ValueError("Unknown identity")
            if args.operation == "explain":
                if args.vault not in policy.vaults:
                    raise ValueError("Unknown vault")
                if args.human:
                    from .checks import explain_human
                    return explain_human(policy, args.identity, args.vault, args.path)
                output = explain(policy, args.identity, args.vault, args.path)
            else:
                default = identity.default_vault or policy.default_vault
                vaults = [
                    {"vault": vault_id, "accessible": policy.eligibility(args.identity, vault_id),
                     "rules": [rule_report(rule) for rule in identity.rules[vault_id]]}
                    for vault_id in sorted(policy.vaults)
                ]
                output = {"identity": args.identity, "configured_default": default,
                          "default_accessible": policy.accessible(args.identity, default) if default else None,
                          "vaults": vaults}
                try:
                    output["resolved_default"] = policy.resolve(args.identity, None)
                except ValueError as exc:
                    output["default_error"] = str(exc)
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    print(json.dumps(output, ensure_ascii=True, sort_keys=True))


def configure_operator_commands(subparsers: argparse._SubParsersAction) -> None:
    config = subparsers.add_parser("config", help="Validate shared configuration")
    validate = config.add_subparsers(dest="operation", required=True).add_parser("validate")
    validate.set_defaults(func=_run_operator)
    access = subparsers.add_parser("access", help="Inspect effective shared access")
    operations = access.add_subparsers(dest="operation", required=True)
    listing = operations.add_parser("list")
    target = listing.add_mutually_exclusive_group(required=True)
    target.add_argument("--identity")
    target.add_argument("--all", action="store_true")
    listing.add_argument("--human", action="store_true", help="Render the all-identity overview")
    listing.set_defaults(func=_run_operator)
    explain = operations.add_parser("explain")
    explain.add_argument("--identity", required=True)
    explain.add_argument("--vault", required=True)
    explain.add_argument("--path", required=True)
    explain.add_argument("--human", action="store_true")
    explain.set_defaults(func=_run_operator)
    test = operations.add_parser("test", help="Check a YAML suite of permission expectations")
    test.add_argument("file")
    test.set_defaults(func=_run_operator)
