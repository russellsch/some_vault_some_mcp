"""Explicit note split operations. Mutations run under the server's vault gate."""

import asyncio
import os
import re

import anyio

from ..core.atomic_write import file_locks
from ..core.note_source import EditError, fits, json_text, revision
from ..core.note_split import build_plan, plan_note_split, public_plan_id
from ..core.split_storage import ROOT, confined
from ..core.split_transaction import (
    ID, apply, change, inspect_journals, recover_note_splits,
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


def get_note_split_status(config, split_id=None, cursor=None):
    if split_id is not None and (not isinstance(split_id, str) or not ID.fullmatch(split_id)):
        raise EditError("INVALID_ARGUMENT", "Use the complete split ID.")
    journals, warning = inspect_journals(config)
    return status_page(journals, split_id, cursor, config.max_read_response_bytes, warning=warning, activation=config.activation)


def status_page(journals, split_id, cursor, budget, *, scope=None, warning=False, activation=''):
    if split_id is None:
        items = [{"split_id": key, "state": value[0]} for key, value in journals.items()]
        page = {"kind": "note_split_status", "splits": [], "next_cursor": None}
        if warning:
            page["warning"] = "Unknown transaction storage requires inspection."
        bucket = page["splits"]
        snapshot = [items, warning]
    else:
        if split_id not in journals:
            raise EditError("NOT_FOUND", "Split journal not found.")
        state, items, seq, plan, backup = journals[split_id]
        page = {"kind": "note_split_status", "split_id": split_id, "state": state, "paths": [], "next_cursor": None}
        if backup and scope is None:
            page["backup"] = f"{ROOT}/{split_id}/backup"
        if scope is None:
            page["advice"] = {
                "HUB_COMMITTED": "Linked files reject targeted edits. Replacement prevents undo. Finalize removes backup and links.",
                "UNDONE": "Finalize to remove retained copies.",
                "RECOVERY_BLOCKED_READ_ONLY": "Restart with writable storage for recovery.",
            }.get(state, "Preserve files for manual inspection.")
        snapshot = [split_id, state, seq, plan]
        bucket = page["paths"]
    token = revision(json_text([activation, scope, snapshot]).encode())[7:]
    index = 0
    if cursor is not None:
        match = isinstance(cursor, str) and re.fullmatch(r"status1-([0-9a-f]{64})-([1-9][0-9]{0,18})", cursor)
        if not match or int(match[2]) >= len(items):
            raise EditError("INVALID_CURSOR", "Invalid split status cursor.")
        if match[1] != token:
            raise EditError("STALE_CURSOR", "Split status changed.")
        index = int(match[2])
    if split_id and not index:
        # Continuations can omit the backup and advice already shown on the first page.
        minimal = {k: v for k, v in page.items() if k not in ("backup", "advice")}
        for i, path in enumerate(items[1:], 2):
            following = f"status1-{token}-{i}" if i < len(items) else None
            if not fits(dict(minimal, paths=[path], next_cursor=following), budget):
                raise EditError("INVALID_PAGE_BUDGET", "Increase the response limit for split status.")
    for i in range(index, len(items)):
        bucket.append(items[i])
        previous = page["next_cursor"]
        page["next_cursor"] = f"status1-{token}-{i+1}" if i+1 < len(items) else None
        if not fits(page, budget):
            page.pop("advice", None)
            if index and not fits(page, budget):
                page.pop("backup", None)
            if fits(page, budget):
                continue
            bucket.pop()
            page["next_cursor"] = previous
            if not bucket:
                raise EditError("INVALID_PAGE_BUDGET", "Increase the response limit for split status.")
            break
    if not fits(page, budget):
        raise EditError("INVALID_PAGE_BUDGET", "Increase the response limit for split status.")
    return page


def preflight_receipt(plan, split_id, budget, *, scope=None):
    state = "HUB_COMMITTED"
    status_page({split_id: (state, [plan.path, *plan.children], 0, plan.plan_id, True)},
                split_id, None, budget, scope=scope)
    if not fits({"kind": "note_split_receipt", "split_id": split_id, "state": state}, budget):
        raise EditError("INVALID_PAGE_BUDGET", "Increase the response limit for split status.")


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
    if config.activation:
        if plan_id != public_plan_id(config, plan):
            raise EditError("STALE_PLAN", "Request a fresh plan for this vault.")
        plan_id = plan.plan_id
    preflight_receipt(plan, "0" * 32, config.max_read_response_bytes)
    return await _run(config, [plan.path, *plan.children], apply, path, plan_id, expected_revision,
                      max_bytes)


async def undo_note_split(config, split_id):
    _, paths, *_ = await anyio.to_thread.run_sync(_detail, config, split_id)
    return await _run(config, paths, change, split_id, "undo")


async def finalize_note_split(config, split_id):
    _, paths, *_ = await anyio.to_thread.run_sync(_detail, config, split_id)
    return await _run(config, paths, change, split_id, "finalize")
