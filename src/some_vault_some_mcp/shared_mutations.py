"""Authorized shared deletes, moves and splits under the vault mutation gate."""

import hmac
import json
import os
import posixpath
import secrets
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

from anyio import to_thread

from .core.atomic_write import ensure_parents, write_root
from .core.exclusive_move import _has_exact_leaf
from .core.note_source import EditError, revision, verify_revision
from .mcp.responses import fits, json_text
from .core.note_split import build_plan, check_split_path, plan_page
from .core.paths import EXCLUDED_DIRS, check_blocked_suffixes, ensure_md_extension
from .core.privacy import classify, hidden, require_unchanged
from .core.split_references import _walk
from .core.split_storage import ROOT, Storage, confined, identity, require
from .core.storage_identity import root_witness
from .core.split_transaction import (
    ID, MAX_JOURNAL, STABLE, Transaction, _create_journal_directory, _encode, apply, change,
    inspect_journals, recover_note_splits,
)
from .tools.split import _run, durable_call, preflight_status, split_status
from .tools.write import _ScannedNote, _delete_entry, _identity, _plan_links

_HANDLE_KEY = secrets.token_bytes(32)
_MOVE = f"{ROOT}/.move"
_MOVE_DONE = f"{ROOT}/.done-move"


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


def managed_link(config, rel, *, opened=None):
    """Verify that a live hard link is paired with the recorded private output."""
    with suppress(OSError, EditError, ValueError, KeyError, TypeError, IndexError):
        with Storage(config.vault_path, config.root_identity) as store:
            live = store.stat(rel)
            if not live or live.st_nlink != 2 or not store.stat(ROOT):
                return False
            if opened is not None and (opened.st_nlink != 2 or not os.path.samestat(opened, live)):
                return False
            for split_id in store.entries(ROOT):
                if not ID.fullmatch(split_id):
                    continue
                with suppress(OSError, EditError, ValueError, KeyError, TypeError, IndexError):
                    tx = Transaction(store, config, split_id).load()
                    if not ((tx.d.get("owner") or [None])[0] == config.shared_vault and tx.d["state"] == "HUB_COMMITTED" and
                            not tx.pending_update and rel in tx.paths):
                        continue
                    slot = f"o{tx.paths.index(rel)}"
                    private = store.stat(tx.private(slot))
                    if private and private.st_nlink == 2 and identity(live) == identity(private) == tx.files[slot]["inode"]:
                        return True
    return False


def needs_recovery(config, state_dir, vault=None):
    if _move_pending(config):
        return True
    owners = {}
    journals, warning = inspect_journals(config, owners=owners)
    return warning or any(state not in STABLE or (owners.get(key) or [None])[0] !=
                          (vault or state_dir.parent.name)
                          for key, (state, *_) in journals.items())


def recover_shared(config, state_dir, vault=None):
    vault = vault or state_dir.parent.name
    _recover_move(config, vault)
    recover_note_splits(config, vault)
    if needs_recovery(config, state_dir, vault):
        raise EditError("NEEDS_ATTENTION", "Inspect vault recovery state locally before enabling this vault.")


def outstanding(config, state_dir):
    journals, warning = inspect_journals(config)
    return bool(journals) or warning or _move_pending(config)


async def mutate(ctx, name, args):
    if name == "move_note":
        return await _move(ctx, **args)
    return await _split(ctx, name, args)


async def delete_shared(ctx, rel, before, permanent):
    if ctx.config.root_identity is None:
        raise ValueError("VAULT_NOT_AVAILABLE")
    await durable_call(ctx.config, _delete, rel, before, permanent)


def _delete(store, _config, rel, before, permanent):
    try:
        _delete_entry(store, rel, *before, permanent)
    except OSError:
        raise ValueError("NOT_FOUND") from None


def _image(info, raw):
    return {"inode": identity(info), "size": len(raw), "hash": revision(raw)}


def _move_pending(config):
    return any(os.path.lexists(Path(config.vault_path) / name) for name in (_MOVE, _MOVE_DONE))


def _check_move_path(path, config=None):
    check_split_path(path, config, shared=True)
    require(path.lower().endswith(".md"))


class _MoveJournal:
    def __init__(self, store, config, vault):
        self.s = store
        self.config = config
        self.lock = getattr(config, "root_lock", None)
        self.owner = [vault, self.lock.owner if self.lock and vault else None]

    def _load(self, path):
        info, raw = self.s.read(path, MAX_JOURNAL, private=True)
        checksum, _, body = raw.partition(b"\n")
        require(info.st_nlink == 1 and revision(body).encode() == checksum)
        data = json.loads(body)
        # Version 1 carried no restart-stable witness. Keep it for original-installation inspection.
        require(data["version"] == 2 and data["owner"] == self.owner)
        witness = root_witness(self.s.path)
        require(witness and data["root"] == witness)
        source, destination = data["source"], data["destination"]
        for path in (source, destination, *(step["path"] for step in data["repairs"])):
            _check_move_path(path)
        require(source != destination and isinstance(data["case_only"], bool))
        require(not data["case_only"] or posixpath.dirname(source) == posixpath.dirname(destination))
        paths = [step["path"] for step in data["repairs"]]
        require(source not in paths and len(paths) == len(set(paths)))
        require(destination not in paths or paths[-1] == destination)
        require(all(isinstance(step["before"], dict) and
                    (step["after"] is None or isinstance(step["after"], dict)) for step in data["repairs"]))
        require(isinstance(data["dirs"], dict) and type(data["seq"]) is int
                and isinstance(data["terminal"], bool) and _MOVE in data["dirs"])
        return data

    def _bind_dirs(self, data):
        for folder, expected in data["dirs"].items():
            require(self.s.directories.setdefault(folder, expected) == expected)

    def open(self):
        self.data = self._load(f"{_MOVE}/journal")
        self._bind_dirs(self.data)
        if self.s.stat(f"{_MOVE}/next"):
            pending = self._load(f"{_MOVE}/next")
            require(pending["seq"] == self.data["seq"] + 1)
            require(all(pending[key] == self.data[key] for key in self.data
                        if key not in {"seq", "repairs", "terminal"}))
            require(not self.data["terminal"] and
                    [(step["path"], step["before"]) for step in pending["repairs"]] ==
                    [(step["path"], step["before"]) for step in self.data["repairs"]])
            self.s.move(f"{_MOVE}/next", f"{_MOVE}/journal", replace_journal=True)
            self.data = pending

    def save(self):
        self.data["seq"] += 1
        raw = _encode(self.data)
        require(len(raw) <= MAX_JOURNAL)
        if self.data["seq"] == 1:
            self.s.create(f"{_MOVE}/journal", raw)
        else:
            self.s.create(f"{_MOVE}/next", raw)
            self.s.move(f"{_MOVE}/next", f"{_MOVE}/journal", replace_journal=True)

    def _matched_at(self, parent, leaf, record):
        if record is None:
            return None
        info = self.s.stat_at(parent, leaf)
        if not info or info.st_nlink != 1 or identity(info) != record["inode"]:
            return None
        info, raw = self.s.read_at(parent, leaf, record["size"], allow_resize=True)
        if raw is not None and info.st_nlink == 1 and {
            **_image(info, raw), "metadata": self.s.metadata_at(parent, leaf)
        } == record:
            return raw
        return None

    def _matched_bytes(self, path, record):
        with self.s.parent(path) as (parent, leaf):
            return self._matched_at(parent, leaf, record)

    def _matches(self, path, record):
        return self._matched_bytes(path, record) is not None

    def _verify(self, record):
        def verify(parent, leaf):
            require(self._matched_at(parent, leaf, record) is not None)
        return verify

    def _sync(self, *paths):
        for folder in sorted({posixpath.dirname(path) for path in paths}):
            with self.s.directory(folder) as fd:
                self.s.sync(fd)

    def _exact(self, path):
        folder, leaf = posixpath.split(path)
        return leaf in self.s.entries(folder)

    def create(self, old, new, updates, case_only, authorize=None):
        _check_move_path(old)
        _check_move_path(new)
        config = self.config
        witness = root_witness(self.s.path)
        if not witness:
            raise EditError("UNSUPPORTED_FILESYSTEM", "Safe move recovery is unavailable.")
        self.s.check_root()
        protected = config.protected_tags
        info, source_raw = self.s.read(old, config.split_scan_max_file_bytes, sync=True)
        require(info.st_nlink == 1 and bool(info.st_ino))
        if authorize:
            authorize(source_raw)
        source_image = _image(info, source_raw)
        original = {**source_image, "metadata": self.s.metadata(old)}
        rewrites, images = {}, {}
        root = Path(config.vault_path)
        if updates:
            target = new[:-3]
            if (not target or target != target.strip() or target.lower().endswith(".md")
                    or any(char in target for char in "#^|[]\r\n\\")):
                raise EditError("MOVE_REFUSED", "The destination cannot be represented as a wikilink.")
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
            require(old in images and images[old] == (source_image, 1))
            failed = []
            rewrites = _plan_links(config.vault_path, scanned, old, new, failed, [])
            require(not failed)

        if protected:
            require_unchanged(source_raw, rewrites.get(old, source_raw), protected)
        repairs = []
        for path, rewritten in rewrites.items():
            if protected and path != old:
                require_unchanged(scanned[path].raw, rewritten, protected)
            repair_path = new if path == old else path
            _check_move_path(repair_path)
            image, links = images[path]
            physical = root / path
            require(links == 1 and os.access(physical, os.W_OK) and os.access(physical.parent, os.W_OK | os.X_OK))
            if path != old:
                self._sync(path)
            before = original if path == old else {**image, "metadata": self.s.metadata(path)}
            repairs.append({"path": repair_path, "before": before, "after": None})

        ensure_parents(self.s, new)
        require(os.access(root / Path(new).parent, os.W_OK | os.X_OK) and
                os.access(root / Path(old).parent, os.W_OK | os.X_OK))
        self._sync(old, new)

        _create_journal_directory(self.s, self.lock, "move", _MOVE, _MOVE_DONE)
        self.data = {"version": 2, "seq": 0, "source": old, "destination": new, "original": original,
                     "root": witness, "owner": self.owner, "terminal": False,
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
            for step in repairs:
                path = old if step["path"] == new else step["path"]
                require(self._matches(path, step["before"]))
        if authorize:
            authorize(source_raw)
        require(self._exact(old) and not self._exact(new))
        verify = self._verify(original)
        if case_only:
            self.s.move(old, f"{_MOVE}/entry", verify_source=verify)
            self.s.move(f"{_MOVE}/entry", new, verify_source=verify)
        else:
            self.s.move(old, new, verify_source=verify)
        self.finish()

    def finish(self):
        source, dest = self.data["source"], self.data["destination"]
        original = self.data["original"]
        repairs = self.data["repairs"]
        tmp = f"{_MOVE}/entry"
        self._sync(source, dest, tmp)
        old, new, temporary = self._exact(source), self._exact(dest), self._exact(tmp)
        require(sum((old, new, temporary)) == 1 and (not temporary or self.data["case_only"]))
        stages = [(f"{_MOVE}/repair-{i}", step) for i, step in enumerate(repairs)]
        protected = self.config.protected_tags

        def verify_repair(parent, leaf, step):
            require(self._matches(dest, original))
            before = self._matched_bytes(step["path"], step["before"])
            after = self._matched_at(parent, leaf, step["after"])
            require(before is not None and after is not None)
            require_unchanged(before, after, protected)

        if old or temporary:
            current_source = tmp if temporary else source
            require(self._matches(current_source, original))
            # A local writer may have moved the original back after link repairs.
            # Prove every before-image before rolling back any part of the move.
            for step in repairs:
                path = current_source if step["path"] == dest else step["path"]
                require(self._matches(path, step["before"]))
        else:
            last = repairs[-1] if repairs and repairs[-1]["path"] == dest else None
            original_at_destination = self._matches(dest, original)
            require(original_at_destination or last is not None and self._matches(dest, last["after"]))
            for stage, step in stages:
                if self.s.stat(stage):
                    require(original_at_destination)
                    with self.s.parent(stage) as (parent, leaf):
                        verify_repair(parent, leaf, step)
                else:
                    require(self._matches(step["path"], step["after"]))
        expected_entries = {"journal", *(posixpath.basename(stage) for stage, _ in stages)}
        if temporary:
            expected_entries.add("entry")
        require(set(self.s.entries(_MOVE)) <= expected_entries)
        if temporary:
            self.s.move(tmp, source, verify_source=self._verify(original))
            old = True
        for stage, step in stages:
            path = step["path"]
            if self.s.stat(stage):
                verify = self._verify(step["after"])
                if old:
                    self.s.remove(stage, verify_source=verify)
                else:
                    self.s.move(stage, path, replace_journal=True,
                                verify_source=lambda parent, leaf: verify_repair(parent, leaf, step))
                    require(self._matches(path, step["after"]))
            elif not old:
                require(self._matches(path, step["after"]))
                # A visible replacement may precede its directory sync.
                self._sync(path)
        if not self.data["terminal"]:
            self.data["terminal"] = True
            self.save()
        require(self.s.entries(_MOVE) == ["journal"])
        self.s.move(f"{_MOVE}/journal", _MOVE_DONE)
        self.retire()

    def retire(self):
        terminal = self._load(_MOVE_DONE)
        require(terminal["terminal"])
        self._bind_dirs(terminal)
        if self.s.stat(_MOVE):
            with self.s.directory(_MOVE) as folder:
                require(not os.listdir(folder))
                self.s.sync(folder)
        journals, warning = inspect_journals(self.config)
        require(not warning and all(state in STABLE for state, *_ in journals.values()))
        self._sync(_MOVE_DONE)
        if self.lock:
            self.lock.finish("move")
        if self.s.stat(_MOVE):
            self.s.remove(_MOVE, directory=True)

        def verify_terminal(parent, leaf):
            info, raw = self.s.read_at(parent, leaf, MAX_JOURNAL, private=True)
            require(info.st_nlink == 1 and raw == _encode(terminal))

        self.s.remove(_MOVE_DONE, verify_source=verify_terminal)


def _start_move(store, config, source, destination, update_links, case_only, vault=None, authorize=None):
    require(not store.stat(ROOT) or (not store.stat(_MOVE) and not store.stat(_MOVE_DONE)))
    journal = _MoveJournal(store, config, vault)
    try:
        journal.create(source, destination, update_links, case_only, authorize)
    except (EditError, OSError, ValueError):
        if hasattr(journal, "data") or _move_pending(config):
            _move_recovery_required()
        raise


def _recover_move(config, vault=None):
    if not _move_pending(config):
        return

    def recover(store, _config):
        journal = _MoveJournal(store, config, vault)
        if store.stat(_MOVE_DONE):
            journal.retire()
        else:
            journal.open()
            journal.finish()

    try:
        confined(config, recover)
    except (KeyError, TypeError, ValueError, OSError) as error:
        raise EditError("NEEDS_ATTENTION", "Inspect vault move recovery state locally.") from error


async def _move(ctx, old_path, new_path, update_links=True):
    config = ctx.config
    if ctx.config.shared_vault is None:
        return await _single_vault_move(ctx, old_path, new_path, update_links)
    check_blocked_suffixes(new_path, config.blocked_path_suffixes)
    requested_old, requested_new = ensure_md_extension(old_path), ensure_md_extension(new_path)
    _check_move_path(requested_old, config)
    _check_move_path(requested_new, config)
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
        await durable_call(config, _start_move, old, new, update_links, case_only, ctx.vault, authorize)
    except (EditError, OSError, ValueError, KeyError, TypeError) as error:
        if _move_pending(config):
            _move_recovery_required()
        if isinstance(error, EditError) and error.code in {
                "UNSUPPORTED_FILESYSTEM", "MOVE_RECOVERY_REQUIRED", "PRIVACY_REFUSED", "NOT_FOUND"}:
            raise
        if isinstance(error, ValueError) and str(error) == "NOT_FOUND":
            raise
        raise EditError("MOVE_REFUSED", "The move could not be completed safely.") from None
    return receipt


async def _single_vault_move(ctx, old_path, new_path, update_links):
    from .tools.write import move_note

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


def _move_recovery_required():
    raise EditError("MOVE_RECOVERY_REQUIRED", "Inspect vault recovery state locally before retrying the move.") from None
