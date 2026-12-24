"""Authorized shared deletes, moves and splits under the vault mutation gate."""

import hmac
import json
import os
import secrets
import stat
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

from anyio import to_thread

from .core.exclusive_move import _has_exact_leaf
from .core.note_source import EditError, fits, json_text, revision
from .core.note_split import build_plan, check_split_path, plan_page
from .core.paths import EXCLUDED_DIRS, check_blocked_suffixes, ensure_md_extension
from .core.split_references import _walk
from .core.split_storage import ROOT, Storage, confined, identity, require
from .core.split_transaction import (
    ID, MAX_JOURNAL, STABLE, Transaction, _encode, apply, change, inspect_journals, recover_note_splits,
)
from .tools.split import _run, durable_call, preflight_receipt, status_page
from .tools.write import _ScannedNote, _identity, _plan_links

_HANDLE_KEY = secrets.token_bytes(32)
_MOVE = f"{ROOT}/.move"


def _handle(ctx, value):
    return hmac.digest(_HANDLE_KEY, json_text([ctx.vault, ctx.identity, value]).encode(), "sha256").hex()[:40]


def _split_boundary(ctx, paths):
    for identity_id in ctx.policy.identities:
        source = ctx.policy.actions(identity_id, ctx.vault, paths[0])
        if any(ctx.policy.actions(identity_id, ctx.vault, path) != source for path in paths[1:]):
            raise EditError("SPLIT_REFUSED", "The split cannot preserve path permissions.")


def _split_children(ctx, plan):
    for child in plan.children:
        ctx.path(child, prospective=True)
        ctx.require(child, "create")
    _split_boundary(ctx, [plan.path, *plan.children])


def _review(ctx, plan):
    findings = []
    private_blocker = "SCAN_INCOMPLETE" in plan.blockers
    for finding in plan.findings:
        path = finding.get("path")
        if path and not any(part.lower() in EXCLUDED_DIRS for part in path.split("/")) and ctx.visible(path):
            findings.append(finding)
        elif finding["code"]:
            private_blocker = True
    blockers = ["SPLIT_REFUSED"] if private_blocker else plan.blockers
    return replace(plan, findings=findings, blockers=blockers)


def _source(ctx, path):
    rel = ensure_md_extension(path)
    source = ctx.path(rel, managed=True)
    resolved = source.relative_to(ctx.config.vault_path).as_posix()
    ctx.require(resolved, "read", "edit")
    return resolved


def _owned_journals(ctx):
    owner = [ctx.vault, ctx.identity]
    journals, _ = inspect_journals(
        ctx.config, visible=lambda data: data.get("owner") == owner and
        all("read" in ctx.actions(path) for path in data["paths"]),
    )
    return journals


async def _split(ctx, name, args):
    owner = [ctx.vault, ctx.identity]
    scope = _handle(ctx, "status")
    if name in {"plan_note_split", "apply_note_split"}:
        source = _source(ctx, args["path"])
        target = args.get("max_bytes")
        if name == "plan_note_split":
            plan = await to_thread.run_sync(lambda: build_plan(ctx.config, source, target, shared=True))
            _split_children(ctx, plan)
            undo = ("undo_note_split" in ctx.names and
                    all("delete" in ctx.actions(child) for child in plan.children))
            return plan_page(_review(ctx, plan), args.get("cursor"), ctx.budget,
                             handle=_handle(ctx, plan.plan_id), undo_available=undo)
        if "get_note_split_status" not in ctx.names:
            raise EditError("DISABLED", "Split status must be enabled before applying a split.")

        def authorize(plan, split_id):
            _split_children(ctx, plan)
            handle = _handle(ctx, plan.plan_id)
            if handle == args["plan_id"] and plan.revision == args["expected_revision"]:
                _review(ctx, plan).require_safe()
                preflight_receipt(plan, split_id, ctx.budget, scope=scope)
            return handle

        return await _run(ctx.config, [source], apply, source, args["plan_id"],
                          args["expected_revision"], target, owner, authorize)

    split_id = args.get("split_id")
    if split_id is not None and not ID.fullmatch(split_id):
        raise EditError("NOT_FOUND", "Split journal not found.")
    journals = await to_thread.run_sync(_owned_journals, ctx)
    if name == "get_note_split_status":
        return status_page(journals, split_id, args.get("cursor"), ctx.budget, scope=scope)
    if split_id not in journals:
        raise EditError("NOT_FOUND", "Split journal not found.")
    action = "undo" if name == "undo_note_split" else "finalize"

    def authorize(data):
        paths = data["paths"]
        for path in paths:
            ctx.path(path, prospective=True, managed=True)
        ctx.require(paths[0], "read", "edit")
        for child in paths[1:]:
            ctx.require(child, "read", "delete" if action == "undo" else "edit")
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


def managed_link(config, rel):
    """Verify that a live hard link is paired with the recorded private output."""
    with suppress(OSError, EditError, ValueError, KeyError, TypeError, IndexError):
        with Storage(config.vault_path, config.root_identity) as store:
            live = store.stat(rel)
            if not live or live.st_nlink != 2 or not store.stat(ROOT):
                return False
            for split_id in store.entries(ROOT):
                if not ID.fullmatch(split_id):
                    continue
                with suppress(OSError, EditError, ValueError, KeyError, TypeError, IndexError):
                    tx = Transaction(store, config, split_id).load()
                    if not (tx.d.get("owner") and tx.d["state"] == "HUB_COMMITTED" and
                            not tx.pending_update and rel in tx.paths):
                        continue
                    slot = f"o{tx.paths.index(rel)}"
                    private = store.stat(tx.private(slot))
                    if private and private.st_nlink == 2 and identity(live) == identity(private) == tx.files[slot]["inode"]:
                        return True
    return False


def needs_recovery(config, state_dir, vault=None):
    if os.path.lexists(os.path.join(config.vault_path, _MOVE)):
        return True
    owners = {}
    journals, warning = inspect_journals(config, owners=owners)
    return warning or any(state not in STABLE or (owners.get(key) or [None])[0] !=
                          (vault or state_dir.parent.name)
                          for key, (state, *_) in journals.items())


def recover_shared(config, state_dir, vault=None):
    vault = vault or state_dir.parent.name
    _recover_move(config)
    recover_note_splits(config, vault)
    if needs_recovery(config, state_dir, vault):
        raise EditError("NEEDS_ATTENTION", "Inspect vault recovery state locally before enabling this vault.")


def outstanding(config, state_dir):
    journals, warning = inspect_journals(config)
    return bool(journals) or warning or os.path.lexists(os.path.join(config.vault_path, _MOVE))


async def mutate(ctx, name, args):
    if name == "move_note":
        return await _move(ctx, **args)
    return await _split(ctx, name, args)


async def delete_shared(ctx, rel, before, permanent):
    if ctx.config.root_identity is None:
        raise ValueError("VAULT_NOT_AVAILABLE")
    await durable_call(ctx.config, _delete, rel, before, permanent)


def _delete(store, _config, rel, before, permanent):
    original, raw = before

    def check(info):
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino:
            raise ValueError("NOT_FOUND")
        if _identity(info, 0) != _identity(original, 0):
            raise ValueError("STALE_REVISION")

    def verify_source(fd, leaf):
        check(os.stat(leaf, dir_fd=fd, follow_symlinks=False))

    try:
        with store.parent(rel) as (fd, leaf):
            verify_source(fd, leaf)
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(leaf, flags, dir_fd=fd), "rb") as stream:
                check(os.fstat(stream.fileno()))
                if stream.read(len(raw) + 1) != raw:
                    raise ValueError("STALE_REVISION")
                if not permanent:
                    os.fsync(stream.fileno())
                verify_source(fd, leaf)

        if permanent:
            store.remove(rel, verify_source=verify_source)
            return

        parent = ""
        source = Path(rel)
        for part in (".trash", *source.parent.parts):
            parent = os.path.join(parent, part)
            info = store.stat(parent)
            if info is None:
                store.check_root()
                store.mkdir(parent)
            elif not stat.S_ISDIR(info.st_mode):
                raise ValueError("INVALID_ARGUMENT")
            with store.directory(parent):
                pass

        try:
            store.move(rel, os.path.join(parent, source.name), verify_source=verify_source)
        except FileExistsError:
            suffix = f".{secrets.token_hex(8)}{source.suffix or '.md'}"
            name = source.stem + suffix
            if len(os.fsencode(name)) > 255:
                name = "note" + suffix
            store.move(rel, os.path.join(parent, name), verify_source=verify_source)
    except OSError:
        raise ValueError("NOT_FOUND") from None


def _image(info, raw):
    return {"inode": identity(info), "size": len(raw), "hash": revision(raw),
            "metadata": [info.st_uid, info.st_gid, info.st_mode]}


def _check_move_path(path, config=None):
    check_split_path(path, config, shared=True)
    require(path.lower().endswith(".md"))


class _MoveJournal:
    def __init__(self, store):
        self.s = store

    def _load(self, name):
        info, raw = self.s.read(f"{_MOVE}/{name}", MAX_JOURNAL, private=True)
        checksum, _, body = raw.partition(b"\n")
        require(info.st_nlink == 1 and revision(body).encode() == checksum)
        data = json.loads(body)
        require(data["version"] == 1)
        source, destination = data["source"], data["destination"]
        for path in (source, destination, *(step["path"] for step in data["repairs"])):
            _check_move_path(path)
        require(source != destination and isinstance(data["case_only"], bool))
        require(not data["case_only"] or
                (os.path.dirname(source) == os.path.dirname(destination)
                 and source.casefold() == destination.casefold()))
        paths = [step["path"] for step in data["repairs"]]
        require(source not in paths and len(paths) == len(set(paths)))
        require(destination not in paths or paths[-1] == destination)
        require(all(isinstance(step["before"], dict) and
                    (step["after"] is None or isinstance(step["after"], dict)) for step in data["repairs"]))
        require(isinstance(data["dirs"], dict) and type(data["seq"]) is int)
        return data

    def open(self):
        self.data = self._load("journal")
        if self.s.stat(f"{_MOVE}/next"):
            pending = self._load("next")
            require(pending["seq"] == self.data["seq"] + 1)
            require(all(pending[key] == self.data[key] for key in self.data if key not in {"seq", "repairs"}))
            require([item["path"] for item in pending["repairs"]] ==
                    [item["path"] for item in self.data["repairs"]])
            self.s.move(f"{_MOVE}/next", f"{_MOVE}/journal", replace_journal=True)
            self.data = pending
        for path, value in self.data["dirs"].items():
            require(self.s.directories.setdefault(path, value) == value)

    def save(self):
        self.data["seq"] += 1
        raw = _encode(self.data)
        require(len(raw) <= MAX_JOURNAL)
        if self.data["seq"] == 1:
            self.s.create(f"{_MOVE}/journal", raw)
        else:
            self.s.create(f"{_MOVE}/next", raw)
            self.s.move(f"{_MOVE}/next", f"{_MOVE}/journal", replace_journal=True)

    def _matches(self, path, record):
        if record is None:
            return False
        info = self.s.stat(path)
        if not info or info.st_nlink != 1 or identity(info) != record["inode"]:
            return False
        info, raw = self.s.read(path, record["size"], allow_resize=True)
        return raw is not None and info.st_nlink == 1 and _image(info, raw) == record

    def _sync(self, *paths):
        for folder in sorted({os.path.dirname(path) for path in paths}):
            with self.s.directory(folder) as fd:
                os.fsync(fd)

    def _exact(self, path):
        folder, leaf = os.path.split(path)
        return leaf in self.s.entries(folder)

    def create(self, config, old, new, updates, case_only):
        info, raw = self.s.read(old, config.split_scan_max_file_bytes, sync=True)
        require(info.st_nlink == 1 and bool(info.st_ino))
        original = _image(info, raw)
        rewrites, images = {}, {}
        if updates:
            target = new[:-3]
            if (not target or target != target.strip() or target.lower().endswith(".md")
                    or any(char in target for char in "#^|[]\r\n\\")):
                raise EditError("MOVE_REFUSED", "The destination cannot be represented as a wikilink.")
            root = Path(config.vault_path)
            scanned = {}
            total = 0
            for path, size in _walk(root, move=True):
                if path.suffix.lower() != ".md":
                    continue
                total += size
                require(len(scanned) < config.split_scan_max_files and total <= config.split_scan_max_total_bytes)
                rel = path.relative_to(root).as_posix()
                candidate, content = self.s.read(rel, config.split_scan_max_file_bytes)
                require(len(content) == size and bool(candidate.st_ino))
                images[rel] = _image(candidate, content), candidate.st_nlink
                scanned[rel] = _ScannedNote(str(path), content, _identity(candidate, 0))
            require(old in images and images[old] == (original, 1))
            failed = []
            rewrites = _plan_links(config.vault_path, scanned, old, new, failed, [])
            require(not failed)

        repairs = []
        for path in rewrites:
            repair_path = new if path == old else path
            _check_move_path(repair_path)
            before, links = images[path]
            physical = Path(config.vault_path) / path
            require(links == 1 and before["metadata"][0] == os.geteuid() and
                    os.access(physical, os.W_OK) and os.access(physical.parent, os.W_OK | os.X_OK))
            if path != old:
                self._sync(path)
            repairs.append({"path": repair_path, "before": before, "after": None})

        root = Path(config.vault_path)
        parent = root
        for part in Path(new).parent.parts:
            rel = (parent / part).relative_to(root).as_posix()
            require(os.access(parent, os.X_OK))
            if self.s.stat(rel) is None:
                self.s.mkdir(rel)
            else:
                require(part in self.s.entries("" if parent == root else parent.relative_to(root).as_posix()))
            parent /= part
        require(os.access(parent, os.W_OK | os.X_OK) and
                os.access(Path(config.vault_path) / Path(old).parent, os.W_OK | os.X_OK))
        self._sync(old, new)

        if not self.s.stat(ROOT):
            self.s.mkdir(ROOT)
        self.s.mkdir(_MOVE)
        self.data = {"version": 1, "seq": 0, "source": old, "destination": new, "original": original,
                     "case_only": case_only, "repairs": repairs, "dirs": self.s.directories.copy()}
        self.save()
        for i, (step, raw) in enumerate(zip(repairs, rewrites.values(), strict=True)):
            def remember(inode):
                step["after"] = {"inode": inode, "size": len(raw), "hash": revision(raw),
                                 "metadata": step["before"]["metadata"]}
                self.save()

            stage = f"{_MOVE}/repair-{i}"
            self.s.create(stage, raw, remember, metadata=step["before"]["metadata"])
            require(self._matches(stage, step["after"]))
        if updates:
            require(set(images) == {path.relative_to(root).as_posix() for path, _ in _walk(root, move=True)
                                    if path.suffix.lower() == ".md"})
            for rel, (image, links) in images.items():
                info, raw = self.s.read(rel, image["size"])
                require(_image(info, raw) == image and info.st_nlink == links)
        require(self._exact(old) and not self._exact(new) and self._matches(old, original))
        if case_only:
            self.s.move(old, f"{_MOVE}/entry")
            require(self._matches(f"{_MOVE}/entry", original))
            self.s.move(f"{_MOVE}/entry", new)
        else:
            self.s.move(old, new)
        self.finish()

    def finish(self):
        source, dest = self.data["source"], self.data["destination"]
        original = self.data["original"]
        repairs = self.data["repairs"]
        tmp = f"{_MOVE}/entry"
        self._sync(source, dest, tmp)
        old, new, temporary = self._exact(source), self._exact(dest), self._exact(tmp)
        require(sum((old, new, temporary)) == 1 and (not temporary or self.data["case_only"]))
        if temporary:
            require(self._matches(tmp, original))
            self.s.move(tmp, source)
            old = True
        if old:
            require(self._matches(source, original))
        else:
            last = repairs[-1] if repairs and repairs[-1]["path"] == dest else None
            require(self._matches(dest, original) or last is not None and self._matches(dest, last["after"]))
        expected_entries = {"journal", *(f"repair-{i}" for i in range(len(repairs)))}
        require(set(self.s.entries(_MOVE)) <= expected_entries)
        for i, step in enumerate(repairs):
            stage = f"{_MOVE}/repair-{i}"
            path = step["path"]
            if self.s.stat(stage):
                require(self._matches(stage, step["after"]))
                if old:
                    self.s.remove(stage)
                else:
                    require(self._matches(dest, original) and self._matches(path, step["before"]))
                    self.s.move(stage, path, replace_journal=True)
                    require(self._matches(path, step["after"]))
            elif not old:
                require(self._matches(path, step["after"]))
                # A visible replacement may precede its directory sync.
                self._sync(path)
        self.s.remove(f"{_MOVE}/journal")
        self.s.remove(_MOVE, directory=True)


def _start_move(store, config, source, destination, update_links, case_only):
    require(not store.stat(ROOT) or not store.stat(_MOVE))
    journal = _MoveJournal(store)
    try:
        journal.create(config, source, destination, update_links, case_only)
    except (EditError, OSError, ValueError):
        if hasattr(journal, "data"):
            _move_recovery_required()
        raise


def _recover_move(config):
    if not os.path.lexists(os.path.join(config.vault_path, _MOVE)):
        return

    def recover(store, _config):
        entries = store.entries(_MOVE)
        if not entries:
            store.remove(_MOVE, directory=True)
            return
        journal = _MoveJournal(store)
        journal.open()
        journal.finish()

    confined(config, recover)


async def _move(ctx, old_path, new_path, update_links=True):
    config = ctx.config
    check_blocked_suffixes(new_path, config.blocked_path_suffixes)
    old, new = ensure_md_extension(old_path), ensure_md_extension(new_path)
    _check_move_path(old, config)
    _check_move_path(new, config)
    ctx.require(old, "read", "move")
    ctx.require(new, "create")
    if not update_links:
        ctx.require("/", "operator")
    for identity_id in ctx.policy.identities:
        before = ctx.policy.actions(identity_id, ctx.vault, old)
        after = ctx.policy.actions(identity_id, ctx.vault, new)
        if ({"read", "discover"} & (after - before) or
                "discover" in after and ctx.listed(new) and not ctx.listed(old)):
            ctx.require(old, "share")
            break
    source = ctx.path(old)
    dest = ctx.path(new, prospective=True)
    if old == new:
        raise EditError("MOVE_REFUSED", "Choose a distinct destination.")
    case_only = False
    if os.path.lexists(dest):
        case_only = (not ctx.case_sensitive and source.parent == dest.parent
                     and source.name.casefold() == dest.name.casefold()
                     and _has_exact_leaf(source) and not _has_exact_leaf(dest)
                     and os.path.samefile(source, dest))
        if not case_only:
            raise EditError("MOVE_REFUSED", "The destination is unavailable.")
    receipt = {"moved": True}
    if not fits(receipt, ctx.budget):
        raise EditError("INVALID_PAGE_BUDGET", "Increase the response limit for move receipts.")
    try:
        await durable_call(config, _start_move, old, new, update_links, case_only)
    except (EditError, OSError, ValueError, KeyError, TypeError) as error:
        if os.path.lexists(os.path.join(config.vault_path, _MOVE)):
            _move_recovery_required()
        if isinstance(error, EditError) and error.code in {"UNSUPPORTED_FILESYSTEM", "MOVE_RECOVERY_REQUIRED"}:
            raise
        raise EditError("MOVE_REFUSED", "The move could not be completed safely.") from None
    return receipt


def _move_recovery_required():
    raise EditError("MOVE_RECOVERY_REQUIRED", "Inspect vault recovery state locally before retrying the move.") from None
