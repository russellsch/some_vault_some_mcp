"""Authorize and redact move, delete and split operations for one caller."""

import hmac
import os
import secrets
from dataclasses import replace
from pathlib import Path

from anyio import to_thread

from ..core.atomic_write import write_root
from ..core.exclusive_move import _has_exact_leaf
from ..core.note_source import EditError, verify_revision
from ..core.note_split import build_plan, plan_page
from ..vault.paths import EXCLUDED_DIRS, check_blocked_suffixes, ensure_md_extension
from ..core.privacy import classify, hidden
from ..core.split_storage import require
from ..core.split_transaction import ID, apply, change, inspect_journals
from ..mcp.responses import fits, json_text
from ..tools.split import _run, durable_call, preflight_status, split_status
from ..tools.write import _delete_entry
from .move import check_move_path, move_pending, move_recovery_required, start_move

_HANDLE_KEY = secrets.token_bytes(32)


def _handle(ctx, value):
    scope = [ctx.config.vault_path, ctx.vault, ctx.identity, getattr(ctx, "activation", None),
             sorted(ctx.config.protected_tags), sorted(getattr(ctx, "excluded_tags", ())), value]
    return hmac.digest(_HANDLE_KEY, json_text(scope).encode(), "sha256").hex()[:40]


def _split_boundary(ctx, paths):
    if ctx.config.shared_vault is None:
        return
    for identity_id in ctx.policy.identities:
        source = ctx.policy.actions(identity_id, ctx.vault, paths[0])
        if any(ctx.policy.action_bounds(identity_id, ctx.vault, path) != (source, source) for path in paths):
            raise EditError("SPLIT_REFUSED", "The split cannot preserve path permissions.")


def _split_children(ctx, plan):
    for child in plan.children:
        ctx.path(child, prospective=True)
        ctx.require(child, "create")
    _split_boundary(ctx, [plan.path, *plan.children])


def _review(ctx, plan):
    findings = []
    private_blocker = "SCAN_INCOMPLETE" in plan.blockers

    def visible(path):
        return (path and path not in plan.hidden_paths
                and not any(part.lower() in EXCLUDED_DIRS for part in path.split("/")) and ctx.visible(path))

    for finding in plan.findings:
        if visible(finding.get("path")) and all(visible(path) for path in finding.get("_candidates", ())):
            findings.append({key: value for key, value in finding.items() if key != "_candidates"})
        elif finding["code"]:
            private_blocker = True
    blockers = ["SPLIT_REFUSED"] if private_blocker else plan.blockers
    return replace(plan, findings=findings, blockers=blockers), private_blocker


def _plan_handle(ctx, plan):
    manifest = {key: value for key, value in plan.manifest.items() if key not in {"scan_digest", "blockers"}}
    return _handle(ctx, ["plan", manifest, plan.blockers, plan.findings])


def _source(ctx, path):
    rel = ensure_md_extension(path)
    source = ctx.path(rel, managed=True)
    resolved = source.relative_to(ctx.config.vault_path).as_posix()
    ctx.require(resolved, "read", "edit")
    return resolved


def _journal_visible(ctx, owner, data, tx):
    if data.get("owner") != owner:
        return False
    excluded = getattr(ctx, "excluded_tags", frozenset())
    if excluded and (tx is None or any(
            record["size"] > ctx.config.max_source_bytes for record in tx.files.values())):
        return False
    if any("read" not in ctx.actions(path, strict_read=True) for path in data["paths"]):
        return False
    if not excluded:
        return True
    protected = ctx.config.protected_tags
    for index, path in enumerate(data["paths"]):
        if tx.s.stat(path) is None and data["state"] == "UNDONE" and index:
            continue
        ctx.path(path, managed=True)
        _, raw = tx.s.read(path, ctx.config.max_source_bytes)
        if hidden(classify(raw, protected), excluded):
            return False
    for key in tx.files:
        # A resized output returns None only when it is still the live
        # file checked above. Detached and quarantined copies stand alone.
        raw = tx.read(key, allow_live_edit=True)
        if raw is not None and hidden(classify(raw, protected), excluded):
            return False
    return True


def _owned_journals(ctx, owner):
    return inspect_journals(ctx.config, visible=lambda data, tx: _journal_visible(ctx, owner, data, tx))


async def _split(ctx, name, args):
    single_vault = ctx.config.shared_vault is None
    owner = None if single_vault else [ctx.vault, ctx.identity]
    excluded = getattr(ctx, "excluded_tags", frozenset())
    if name in {"plan_note_split", "apply_note_split"}:
        source = _source(ctx, args["path"])
        target = args.get("max_bytes")
        if name == "plan_note_split":
            plan = await to_thread.run_sync(
                lambda: build_plan(ctx.config, source, target, shared=not single_vault, excluded=excluded))
            _split_children(ctx, plan)
            undo = ("undo_note_split" in ctx.names and
                    all("delete_soft" in ctx.actions(child) for child in plan.children))
            public, _ = _review(ctx, plan)
            return plan_page(public, args.get("cursor"), ctx.budget, handle=_plan_handle(ctx, public),
                             undo_available=undo, shared=True)
        if single_vault and (not ctx.config.enable_note_split_apply or ctx.config.note_split_grammar != "basic-v1"):
            raise EditError("DISABLED", "Split apply is disabled.")
        if "get_note_split_status" not in ctx.names:
            raise EditError("DISABLED", "Split status must be enabled before applying a split.")

        def authorize(plan, split_id):
            _split_children(ctx, plan)
            public, private_blocker = _review(ctx, plan)
            if excluded and private_blocker:
                public.require_safe()
            verify_revision(args["expected_revision"], plan.revision, stale_code="STALE_PLAN")
            handle = _plan_handle(ctx, public)
            if handle == args["plan_id"]:
                public.require_safe()
                inspection = _owned_journals(ctx, owner)
                preflight_status(plan, split_id, ctx.budget, inspection, shared=True)
            return handle

        return await _run(ctx.config, [source], apply, source, args["plan_id"],
                          args["expected_revision"], target, owner, authorize, excluded)

    split_id = args.get("split_id")
    if split_id is not None and not ID.fullmatch(split_id):
        raise EditError("NOT_FOUND", "Split journal not found.")
    journals, warning = await to_thread.run_sync(_owned_journals, ctx, owner)
    if name == "get_note_split_status":
        return split_status(journals, split_id, ctx.budget, shared=True, warning=warning)
    if split_id not in journals:
        raise EditError("NOT_FOUND", "Split journal not found.")
    action = "undo" if name == "undo_note_split" else "finalize"

    def authorize(data, tx):
        try:
            visible = _journal_visible(ctx, owner, data, tx)
        except (EditError, OSError, ValueError):
            visible = False
        if not visible:
            raise EditError("NOT_FOUND", "Split journal not found.")
        paths = data["paths"]
        for path in paths:
            ctx.path(path, prospective=True, managed=True)
        ctx.require(paths[0], "read", "edit")
        for child in paths[1:]:
            ctx.require(child, "read", "delete_soft" if action == "undo" else "edit")
        _split_boundary(ctx, paths)
        receipt = {"kind": "note_split_receipt", "split_id": split_id,
                   "state": "UNDONE" if action == "undo" else "FINALIZED"}
        if not fits(receipt, ctx.budget):
            raise EditError("INVALID_PAGE_BUDGET", "Increase the response limit for split status.")

    try:
        return await _run(ctx.config, journals[split_id][1], change, split_id, action, owner, authorize)
    except EditError as error:
        if action == "undo" and error.code in {"SCAN_INCOMPLETE", "UNSAFE_REFERENCE", "UNSUPPORTED_MARKDOWN"}:
            raise EditError("SPLIT_REFUSED", "The split could not be undone safely.") from None
        raise


async def mutate(ctx, name, args):
    if name == "move_note":
        return await _move(ctx, **args)
    return await _split(ctx, name, args)


async def delete_shared(ctx, rel, before, permanent):
    if ctx.config.active.identity is None:
        raise ValueError("VAULT_NOT_AVAILABLE")
    await durable_call(ctx.config, _delete, rel, before, permanent)


def _delete(store, _config, rel, before, permanent):
    try:
        _delete_entry(store, rel, *before, permanent)
    except OSError:
        raise ValueError("NOT_FOUND") from None


async def _move(ctx, old_path, new_path, update_links=True):
    config = ctx.config
    if ctx.config.shared_vault is None:
        return await _single_vault_move(ctx, old_path, new_path, update_links)
    check_blocked_suffixes(new_path, config.blocked_path_suffixes)
    requested_old, requested_new = ensure_md_extension(old_path), ensure_md_extension(new_path)
    check_move_path(requested_old, config)
    check_move_path(requested_new, config)
    ctx.require(requested_old, "read", "move")
    ctx.require(requested_new, "create")
    source = ctx.path(requested_old)
    if getattr(ctx, "excluded_tags", ()):
        # Check visibility before reporting prospective destination collisions.
        ctx.read(requested_old)
    canonical = ctx.path(requested_new, prospective=True)
    dest = canonical.with_name(Path(requested_new).name)
    root = Path(config.vault_path)
    old, new = source.relative_to(root).as_posix(), dest.relative_to(root).as_posix()

    protected = config.protected_tags

    def authorize(raw):
        ctx.ensure_available()
        tags = classify(raw, protected) if protected else frozenset()
        if hidden(tags, getattr(ctx, "excluded_tags", frozenset())):
            raise ValueError("NOT_FOUND")
        ctx.require(old, "read", "move")
        ctx.require(new, "create")
        if not update_links:
            ctx.require("/", "operator")
        for identity_id in ctx.policy.identities:
            if protected and hidden(tags, ctx.policy.exclusions(identity_id, ctx.vault)):
                continue
            before, _ = ctx.policy.action_bounds(identity_id, ctx.vault, old)
            _, after = ctx.policy.action_bounds(identity_id, ctx.vault, new)
            if ({"read", "discover"} & (after - before) or
                    "discover" in after and ctx.listed(new) and not ctx.listed(old)):
                ctx.require(old, "share")
                break
        require(ctx.path(requested_old).relative_to(root).as_posix() == old)
        require(ctx.path(requested_new, prospective=True).relative_to(root).as_posix() ==
                canonical.relative_to(root).as_posix())

    if not protected:
        authorize(b"")
    if old == new:
        raise EditError("MOVE_REFUSED", "Choose a distinct destination.")
    case_only = False
    if os.path.lexists(dest):
        case_only = (source.parent == dest.parent
                     and _has_exact_leaf(source) and not _has_exact_leaf(dest)
                     and os.path.samefile(source, dest))
        if not case_only:
            raise EditError("MOVE_REFUSED", "The destination is unavailable.")
    receipt = {"moved": True}
    if not fits(receipt, ctx.budget):
        raise EditError("INVALID_PAGE_BUDGET", "Increase the response limit for move receipts.")
    try:
        await durable_call(config, start_move, old, new, update_links, case_only, ctx.vault, authorize)
    except (EditError, OSError, ValueError, KeyError, TypeError) as error:
        if move_pending(config):
            move_recovery_required()
        if isinstance(error, EditError) and error.code in {
                "UNSUPPORTED_FILESYSTEM", "MOVE_RECOVERY_REQUIRED", "PRIVACY_REFUSED", "NOT_FOUND"}:
            raise
        if isinstance(error, ValueError) and str(error) == "NOT_FOUND":
            raise
        raise EditError("MOVE_REFUSED", "The move could not be completed safely.") from None
    return receipt


async def _single_vault_move(ctx, old_path, new_path, update_links):
    from ..tools.write import move_note

    check_blocked_suffixes(new_path, ctx.config.blocked_path_suffixes, ctx.config.blocked_suffix_message)
    receipt = {"moved": True, "maintenance_incomplete": True,
               "warning": "Link maintenance is incomplete."}
    if not fits(receipt, ctx.budget):
        raise EditError("INVALID_PAGE_BUDGET", "Increase the response limit for move receipts.")
    token = write_root.set(ctx.config)
    try:
        report = await move_note(ctx.config.vault_path, old_path, new_path, update_links, privacy=ctx)
    except (EditError, OSError, ValueError) as error:
        if isinstance(error, EditError) and error.code in {
                "PRIVACY_REFUSED", "NOT_FOUND", "MOVE_RECOVERY_REQUIRED", "UNSUPPORTED_FILESYSTEM"}:
            raise
        if isinstance(error, FileNotFoundError) or isinstance(error, ValueError) and str(error) == "NOT_FOUND":
            raise ValueError("NOT_FOUND") from None
        raise EditError("MOVE_REFUSED", "The move could not be completed safely.") from None
    finally:
        write_root.reset(token)
    if not report.pop("maintenance_incomplete"):
        if not report["skipped_alias_referrers"]:
            return {"moved": True}
        receipt = {"moved": True, "warning": "Some alias links were skipped."}
    detailed = {**receipt, **report}
    return detailed if fits(detailed, ctx.budget) else receipt
