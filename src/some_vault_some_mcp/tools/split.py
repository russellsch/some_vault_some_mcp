"""Explicit note split operations. Mutations run under the server's vault gate."""

import asyncio
import os

import anyio

from ..core.atomic_write import file_locks
from ..core.note_source import EditError, verify_revision
from ..mcp.responses import fits
from ..core.note_split import build_plan, plan_note_split, public_plan_id
from ..core.split_storage import ROOT, confined
from ..core.split_transaction import (
    ATTENTION, ID, apply, change, inspect_journals, recover_note_splits,
)

__all__ = ["plan_note_split", "apply_note_split", "get_note_split_status",
           "undo_note_split", "finalize_note_split", "recover_note_splits"]


def _detail(config, split_id):
    if not isinstance(split_id, str) or not ID.fullmatch(split_id):
        raise EditError("INVALID_ARGUMENT", "Use the complete split ID.")
    journals, _ = inspect_journals(config)
    if split_id not in journals:
        raise EditError("NOT_FOUND", "Split journal not found.")
    return journals[split_id]


def get_note_split_status(config, split_id=None):
    if split_id is not None and (not isinstance(split_id, str) or not ID.fullmatch(split_id)):
        raise EditError("INVALID_ARGUMENT", "Use the complete split ID.")
    journals, warning = inspect_journals(config)
    return split_status(journals, split_id, config.max_read_response_bytes, warning=warning)


def split_status(journals, split_id, budget, *, shared=False, warning=False):
    result = {"kind": "note_split_status"}
    if split_id is None:
        result["splits"] = [{"split_id": key, "state": item[0]} for key, item in journals.items()]
        if warning:
            result["warning"] = "Split status may be incomplete. Retry or ask the vault operator to inspect storage."
    else:
        if split_id not in journals:
            raise EditError("NOT_FOUND", "Split journal not found.")
        state, paths, backup = journals[split_id]
        result.update(split_id=split_id, state=state)
        if paths:  # A damaged journal may have no verified paths.
            result.update(source_path=paths[0], child_count=len(paths) - 1)
        if backup and not shared:
            result["backup"] = f"{ROOT}/{split_id}/backup"
        result["advice"] = {
            "HUB_COMMITTED": "Review the hub before undo or finalize. Finalizing prevents undo.",
            "UNDONE": "Finalize to remove retained copies.",
            "RECOVERY_BLOCKED_READ_ONLY": "Restart with writable storage for recovery.",
        }.get(state, "Preserve files for manual inspection.")
    if not fits(result, budget):
        raise EditError("LIMIT_EXCEEDED", "Increase VAULT_MAX_READ_RESPONSE_BYTES for split status.")
    return result


def preflight_status(plan, split_id, budget, inspection, *, shared=False):
    journals, warning = inspection
    if warning:
        raise EditError(ATTENTION, "The split could not start safely.")
    # Reserve the longest recovery state in case the apply reply is lost.
    paths = [plan.path, *plan.children]
    pending = {**journals, split_id: ("RECOVERY_BLOCKED_READ_ONLY", paths, True)}
    split_status(pending, None, budget)
    # Committed detail includes more advice and is larger than the apply receipt.
    pending[split_id] = ("HUB_COMMITTED", paths, True)
    split_status(pending, split_id, budget, shared=shared)


async def _run(config, paths, action, *args):
    async with file_locks(*(os.path.join(config.vault_path, path) for path in paths)):
        result = await durable_call(config, action, *args)
        if result["state"] in ("NEEDS_ATTENTION", "RECOVERY_BLOCKED_READ_ONLY"):
            return {"kind": "error", "code": result["state"],
                    "message": "Preserve the split journal and inspect status.", **result}
        return {"kind": "note_split_receipt", **result}


async def durable_call(config, action, *args):
    # Keep the gate until the private worker exits, even after repeated cancellation.
    with anyio.CancelScope(shield=True):
        task = asyncio.create_task(anyio.to_thread.run_sync(confined, config, action, *args))
        cancelled = False
        while True:
            try:
                result = await asyncio.shield(task)
                break
            except asyncio.CancelledError:
                if task.cancelled():
                    raise
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError
        return result



async def apply_note_split(config, path, plan_id, expected_revision, max_bytes=None):
    if not config.enable_note_split_apply or config.note_split_grammar != "basic-v1":
        raise EditError("DISABLED", "Split apply is disabled.")
    if "get_note_split_status" in config.disabled_tools:
        raise EditError("DISABLED", "Split status must be enabled before applying a split.")
    plan = await anyio.to_thread.run_sync(build_plan, config, path, max_bytes)
    verify_revision(expected_revision, plan.revision, stale_code="STALE_PLAN")
    if config.active.token:
        if plan_id != public_plan_id(config, plan):
            raise EditError("STALE_PLAN", "Request a fresh plan for this vault.")
        plan_id = plan.plan_id
    inspection = await anyio.to_thread.run_sync(inspect_journals, config)
    preflight_status(plan, "0" * 32, config.max_read_response_bytes, inspection)
    return await _run(config, [plan.path, *plan.children], apply, path, plan_id, expected_revision,
                      max_bytes)


async def undo_note_split(config, split_id):
    _, paths, *_ = await anyio.to_thread.run_sync(_detail, config, split_id)
    return await _run(config, paths, change, split_id, "undo")


async def finalize_note_split(config, split_id):
    _, paths, *_ = await anyio.to_thread.run_sync(_detail, config, split_id)
    return await _run(config, paths, change, split_id, "finalize")
