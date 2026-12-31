"""Crash-recoverable note splits. The caller holds the vault mutation gate."""

import errno
import hashlib
import json
import os
import posixpath
import re
import secrets
from contextlib import suppress
from copy import copy

from . import note_split
from .note_source import EditError, revision, verify_revision
from ..mcp.responses import json_text
from .privacy import normalize_tag
from .split_storage import ROOT, Storage, confined, identity, require, unsupported
from .storage_identity import root_witness

ID = re.compile("[0-9a-f]{32}")
STABLE = {"HUB_COMMITTED", "UNDONE"}
ATTENTION = "NEEDS_ATTENTION"
JOURNAL = "journal.json"
MAX_JOURNAL = 128 * 1024 * 1024
STORAGE_VERSION = 1
_FAILURES = (EditError, OSError, ValueError, KeyError, TypeError, IndexError, RecursionError)


def _encode(data):
    raw = json_text(data).encode()
    return revision(raw).encode() + b"\n" + raw


def _witness(store):
    store.check_root()
    witness = root_witness(store.path)
    store.check_root()
    return witness


def _create_journal_directory(store, lock, key, folder, *other_artifacts):
    creating_root = store.stat(ROOT) is None
    artifacts = (folder, *other_artifacts)
    if not creating_root:
        require(all(store.stat(path) is None for path in artifacts))
    try:
        if lock is not None:
            lock.begin(key)
        if creating_root:
            store.mkdir(ROOT)
            creating_root = False
        store.mkdir(folder)
    except OSError:
        # Only this call can prove setup failed before any journal writes.
        if lock is not None:
            store.check_root()
            root = store.stat(ROOT)
            no_artifacts = (root is None if creating_root else
                            root is not None and all(store.stat(path) is None for path in artifacts))
            if no_artifacts:
                store.check_root()
                lock.finish(key)
        raise


def _load(store, path, split_id):
    info, raw = store.read(path, MAX_JOURNAL, private=True)
    checksum, _, body = raw.partition(b"\n")
    require(info.st_nlink == 1 and revision(body).encode() == checksum)
    data = json.loads(body)
    require(isinstance(data, dict) and data["id"] == split_id
            and data["version"] in (1, 2, note_split.TAG_VERSION))
    require(data.get("storage_version") == STORAGE_VERSION and data.get("storage")
            and data["storage"] == _witness(store))
    require(data["state"] in STABLE | {ATTENTION, "PREPARING", "CHILDREN_READY",
                                     "SOURCE_MOVED", "ROLLING_BACK", "UNDOING", "FINALIZING"})
    for path in data["paths"]:
        note_split.check_split_path(path, shared=bool(data.get("owner")))
        require(path.lower().endswith(".md"))
    require(data["paths"] and len(set(data["paths"])) == len(data["paths"]))
    manifest = data["manifest"]
    encoded = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    require(hashlib.sha256(encoded).hexdigest() == data["plan"])
    require(data["paths"] == [manifest["path"], *(item["path"] for item in manifest["children"])])
    require(manifest["version"] == data["version"])
    if data["version"] != 1:
        owner = data["owner"]
        require(manifest["shared"] is bool(owner))
        require(owner is None or isinstance(owner, list) and len(owner) == 2 and
                all(isinstance(part, str) and part for part in owner))
        require(len({posixpath.dirname(path) for path in data["paths"]}) == 1)
    else:
        require("owner" not in data and manifest["destination_folder"] ==
                (data["destination"] if data["destination"] is not None else posixpath.dirname(data["paths"][0])))
    require(data["source"]["hash"] == manifest["revision"])
    require(isinstance(data["files"], dict) and 0 <= data["count"] < len(data["paths"]))
    if data["version"] == note_split.TAG_VERSION:
        tags = manifest["propagation"]
        require(type(manifest["renderer"]) is int and manifest["renderer"] == note_split.TAG_RENDERER and
                isinstance(tags, list) and tags == sorted({normalize_tag(tag) for tag in tags}))
        images = [(manifest["hub_revision"], manifest["hub_bytes"]),
                  *((item["revision"], item["bytes"]) for item in manifest["children"])]
        for name, record in data["files"].items():
            if name in {"backup", "original"}:
                expected = data["source"]["hash"], data["source"]["size"]
            else:
                require(re.fullmatch(r"[oq](0|[1-9][0-9]*)", name))
                expected = images[int(name[1:])]
            require((record["hash"], record["size"]) == expected)
    if data["state"] in STABLE:
        expected = {"backup", *(f"o{i}" for i in range(len(data["paths"])))}
        if data["state"] == "HUB_COMMITTED":
            expected.add("original")
        else:
            expected.update(f"q{i}" for i in range(len(data["paths"])))
        require(set(data["files"]) == expected)
    for key in data["files"]:
        require(re.fullmatch(r"backup|original|[oq][0-9]+", key))
    require(isinstance(data["dirs"], dict) and isinstance(data["seq"], int))
    return data


class Transaction:
    def __init__(self, store, config, split_id):
        # Share the open vault descriptor, never another journal's directory history.
        self.s = copy(store)
        self.s.directories = store.directories.copy()
        self.config = config
        self.id = split_id
        self.folder = f"{ROOT}/{split_id}"

    def private(self, key):
        return f"{self.folder}/{key}"

    def load(self, *, resume=False):
        self.d = _load(self.s, self.private(JOURNAL), self.id)
        self.pending_update = self.s.stat(self.private("next")) is not None
        if self.pending_update:
            pending = _load(self.s, self.private("next"), self.id)
            require(pending["seq"] == self.d["seq"] + 1 and pending["plan"] == self.d["plan"] and
                    all(pending[field] == self.d[field] for field in ("storage", "paths", "dirs", "source", "metadata")) and
                    pending.get("owner") == self.d.get("owner"))
        self.paths = self.d["paths"]
        self.files = self.d["files"]
        state = pending["state"] if self.pending_update else self.d["state"]
        self.check_directories(public=state not in STABLE | {"FINALIZING", ATTENTION})
        if self.pending_update:
            if resume:
                self.s.move(self.private("next"), self.private(JOURNAL), replace_journal=True)
                self.pending_update = False
            self.d = pending
            self.files = self.d["files"]
        return self

    def check_directories(self, *, public=True):
        dirs = self.d["dirs"]
        required = {"", ROOT, self.folder, *(posixpath.dirname(path) for path in self.paths)}
        require(required <= dirs.keys())
        for path, key in dirs.items():
            require(self.s.directories.setdefault(path, key) == key)
            if public or path in ("", ROOT, self.folder):
                with self.s.directory(path) as parent:
                    require(self.s.parent_identity(parent) == key)

    def save(self, **changes):
        self.d.update(changes)
        self.d["seq"] += 1
        raw = _encode(self.d)
        require(len(raw) <= MAX_JOURNAL)
        if self.d["seq"] == 1:
            self.s.create(self.private(JOURNAL), raw)
        else:
            self.s.create(self.private("next"), raw)
            self.s.move(self.private("next"), self.private(JOURNAL), replace_journal=True)

    def receipt(self):
        return {"split_id": self.id, "state": self.d["state"]}

    def read(self, key, path=None, *, allow_live_edit=False):
        record = self.files[key]
        path = path or self.private(key)
        allow_live_edit = allow_live_edit and key.startswith("o") and key != "original"
        info, raw = self.s.read(path, record["size"], allow_resize=allow_live_edit)
        require(identity(info) == record["inode"])
        if key == "original":
            require(self.s.metadata(path) == self.d["metadata"])
            require(info.st_nlink == 1)
        elif key == "backup":
            require(info.st_nlink == 1)
            self.s.private_file(path, info)
        elif not allow_live_edit:
            self.s.private_file(path, info)
        if raw is None or revision(raw) != record["hash"]:
            require(allow_live_edit)
            live = self.s.stat(self.paths[int(key[1:])])
            require(live is not None and identity(live) == record["inode"])
        return raw

    def originals(self):
        if "backup" in self.files:
            self.read("backup")
        if "original" in self.files:
            self.read("original")

    def stage(self, key, raw):
        if not self.s.anonymous:
            self.save(creating=key)

        def remember(inode):
            self.files[key] = dict(inode=inode, hash=revision(raw), size=len(raw))
            self.save(creating=key)
        if self.s.anonymous:
            self.s.create(self.private(key), raw, remember)
        else:
            self.s.create(self.private(key), raw, opened=remember)
        self.read(key)
        self.save(creating=None)

    def output(self, index, *, public=False):
        key = f"o{index}"
        raw = self.read(key)
        if public:
            self.read(key, self.paths[index])
        return raw

    def validate(self):
        self.originals()
        original = self.read("original") if "original" in self.files else self.live_original()
        published = set()
        for i in range(1, self.d["count"] + 1):
            self.output(i, public=True)
            published.add(self.paths[i])
        plan = note_split._build_plan(self.config, self.paths[0], self.d["target"],
                                      version=self.d["version"], shared=bool(self.d.get("owner")),
                                      destination_folder=self.d.get("destination"),
                                      original=original, published=published,
                                      propagation=self.d["manifest"].get("propagation")
                                      if self.d["version"] == note_split.TAG_VERSION else None)
        if plan.plan_id != self.d["plan"] or plan.hub != self.output(0):
            raise EditError("STALE_PLAN", "Plan changed during publication.")
        plan.require_safe()
        self.check_directories()
        self.originals()

    def live_original(self, parent=None, leaf=None):
        if parent is None:
            with self.s.parent(self.paths[0]) as (parent, leaf):
                return self.live_original(parent, leaf)
        info, raw = self.s.read_at(parent, leaf, self.d["source"]["size"])
        require(identity(info) == self.d["source"]["inode"] and info.st_nlink == 1 and
                revision(raw) == self.d["source"]["hash"] and
                self.s.metadata_at(parent, leaf) == self.d["metadata"])
        return raw

    def apply(self, plan, target, owner=None):
        witness = _witness(self.s)
        if not witness:
            unsupported()
        self.paths = [plan.path, *plan.children]
        info, raw = self.s.read(plan.path, self.config.max_source_bytes, sync=True)
        if info.st_nlink != 1 or not info.st_ino or (os.name != "nt" and
                (info.st_uid != os.geteuid() or not info.st_mode & 0o400)):
            unsupported()
        metadata = self.s.metadata(plan.path)
        if raw != plan.original:
            raise EditError("STALE_PLAN", "Source changed.")
        for path in plan.children:
            if self.s.stat(path):
                raise EditError("STALE_PLAN", "Destination already exists.")
        lock = self.config.active.lock
        folder = self.folder
        if owner is not None:
            self.folder = f"{ROOT}/.initial-{self.id}"
        other = folder if owner is not None else f"{ROOT}/.initial-{self.id}"
        _create_journal_directory(self.s, lock, self.id, self.folder, other, f"{ROOT}/.done-{self.id}")
        self.files = {}
        self.d = dict(version=plan.manifest["version"], storage_version=STORAGE_VERSION, storage=witness,
                      id=self.id, state="PREPARING", seq=0,
                      paths=self.paths, files=self.files, count=0, pending=None,
                      plan=plan.plan_id, manifest=plan.manifest,
                      target=target, dirs=dict(self.s.directories),
                      source=dict(inode=identity(info), hash=plan.revision, size=len(raw)),
                      metadata=metadata)
        if self.d["version"] == 1:
            self.d["destination"] = plan.manifest["destination_folder"]
        else:
            self.d["owner"] = owner
        if owner is not None:
            self.d["dirs"][folder] = self.d["dirs"].pop(self.folder)
        try:
            self.save()
        except (OSError, EditError):
            # Only the creating call may discard its still-empty, identity-checked folder.
            if not self.s.entries(self.folder):
                self.s.remove(self.folder, directory=True)
                if lock is not None:
                    lock.finish(self.id)
            raise
        if owner is not None:
            self.s.move(self.folder, folder)
            self.s.directories[folder] = self.s.directories.pop(self.folder)
            self.folder = folder
        self.stage("backup", raw)
        hashes = [plan.manifest["hub_revision"], *(child["revision"] for child in plan.manifest["children"])]
        for i, output in enumerate([plan.hub, *plan.children.values()]):
            if revision(output) != hashes[i]:
                raise EditError("STALE_PLAN", "Generated bytes differ from the reviewed plan.")
            self.stage(f"o{i}", output)
        for i in range(len(self.paths)):
            self.output(i)
        for i, path in enumerate(self.paths[1:], 1):
            self.save(pending=i)
            self.s.publish(self.private(f"o{i}"), path)
            self.output(i, public=True)
            self.save(pending=None, count=i)
            self.validate()
        self.save(state="CHILDREN_READY")
        self.validate()
        self.live_original()
        self.s.move(plan.path, self.private("original"), verify_source=self.live_original)
        self.files["original"] = self.d["source"]
        self.originals()
        self.save(state="SOURCE_MOVED")
        return self.commit()

    def commit(self):
        self.validate()
        if not self.s.stat(self.paths[0]):
            self.save(pending=0)
            self.s.publish(self.private("o0"), self.paths[0])
        else:
            require(self.d["pending"] == 0)
        self.output(0, public=True)
        self.validate()
        self.output(0, public=True)
        self.save(state="HUB_COMMITTED", pending=None)
        return self.receipt()

    def check_restore(self):
        children = {}
        for i in range(1, self.d["count"] + 1):
            # Exclude a path from the surviving-reference scan only with a live witness.
            slot = f"q{i}"
            if slot in self.files:
                self.read(f"o{i}", self.private(slot))
                require(not self.s.stat(self.paths[i]))
            children[self.paths[i]] = self.output(i, public=slot not in self.files)
        original = self.read("backup")
        hub = self.output(0) if self.d["state"] in ("UNDOING", "HUB_COMMITTED") else b""
        note_split.check_restore(self.config, self.paths[0], original, children, hub=hub,
                                 ranges=self.d["manifest"]["children"][:len(children)])

    def undo(self):
        require(self.d["state"] == "HUB_COMMITTED")
        self.originals()
        try:
            for i in range(len(self.paths)):
                self.output(i, public=True)
        except _FAILURES:
            raise EditError("OUTPUT_CHANGED", "The hub or a child changed. Undo refused.") from None
        self.check_restore()
        self.save(state="UNDOING")
        try:
            return self.restore()
        except EditError:
            # After the intent is durable this is no longer a preflight rejection.
            # Do not let a later restart silently retry the interrupted deletion.
            self.save(state=ATTENTION)
            return self.receipt()

    def quarantine(self, i):
        key = f"q{i}"
        public = self.paths[i]
        slot = self.private(key)
        if key in self.files:
            self.read(f"o{i}", slot)
            self.output(i)
            require(not self.s.stat(public) or i == 0)
            return
        self.originals()
        if not self.s.stat(slot):
            self.output(i, public=True)
            self.save(quarantining=i)
            self.s.move(public, slot)
        else:
            require(self.d.get("quarantining") == i)
        try:
            self.read(f"o{i}", slot)
            self.output(i)
        except _FAILURES:
            with suppress(OSError):
                self.s.move(slot, public)
            raise
        self.files[key] = self.files[f"o{i}"]
        self.save(quarantining=None)

    def restore(self):
        undo = self.d["state"] == "UNDOING"
        if self.d.get("restoring") and not self.s.stat(self.private("original")):
            self.live_original()
            del self.files["original"]
            self.save(restoring=False)
        self.originals()
        if undo:
            # Once the hub is aside, restore the source before checking children again.
            if "q0" not in self.files and not self.s.stat(self.private("q0")):
                self.check_restore()
            self.quarantine(0)
        if "original" in self.files:
            self.save(restoring=True)
            self.originals()
            self.s.move(self.private("original"), self.paths[0])
            self.live_original()
            del self.files["original"]
            self.save(restoring=False)
        self.live_original()
        if self.d["count"]:
            pending = self.d.get("quarantining")
            if pending and self.s.stat(self.private(f"q{pending}")):
                self.quarantine(pending)
            self.check_restore()
            for i in range(1, self.d["count"] + 1):
                self.quarantine(i)
        if undo:
            self.save(state="UNDONE")
            return self.receipt()
        return self.finalize()

    def verify_private(self):
        require(set(self.s.entries(self.folder)) == {*self.files, JOURNAL})
        self.originals()
        for key in self.files:
            self.read(key, allow_live_edit=True)

    def finalize(self):
        if self.d["state"] != "FINALIZING":
            require(self.d["state"] in STABLE | {"ROLLING_BACK"})
            self.verify_private()
            self.save(state="FINALIZING", origin=self.d["state"])
        deleting = self.d.get("deleting")
        if deleting and not self.s.stat(self.private(deleting)):
            del self.files[deleting]
            self.save(deleting=None)
        self.verify_private()
        for key in sorted(self.files, key=lambda k: k == "backup"):
            self.save(deleting=key)
            self.originals()
            self.read(key, allow_live_edit=True)
            self.s.remove(self.private(key))
            del self.files[key]
            self.save(deleting=None)
        require(self.s.entries(self.folder) == [JOURNAL])
        done = f"{ROOT}/.done-{self.id}"
        self.s.move(self.private(JOURNAL), done)
        _finish(self.s, self.config, done, self.id)
        return {"split_id": self.id, "state": "FINALIZED"}

    def resume(self):
        state = self.d["state"]
        # A visible rename or link may have been interrupted before its directory sync.
        folders = [self.folder]
        if self.d.get("restoring"):
            folders.insert(0, posixpath.dirname(self.paths[0]))
        elif state == "CHILDREN_READY":
            folders.append(posixpath.dirname(self.paths[0]))
        for key in ("pending", "quarantining"):
            index = self.d.get(key)
            if index is not None:
                folders.append(posixpath.dirname(self.paths[index]))
        for folder in folders:
            with self.s.directory(folder) as fd:
                self.s.sync(fd)
        if state in STABLE:
            self.verify_private()
            return self.receipt()
        if state == "FINALIZING":
            return self.finalize()
        if state in ("UNDOING", "ROLLING_BACK"):
            return self.restore()
        require(state in ("PREPARING", "CHILDREN_READY", "SOURCE_MOVED"))
        creating = self.d.get("creating")
        if creating:
            if self.s.stat(self.private(creating)):
                require(creating in self.files)
                self.read(creating)
            else:
                self.files.pop(creating, None)
            self.save(creating=None)
        pending = self.d["pending"]
        if pending and self.s.stat(self.paths[pending]):
            self.output(pending, public=True)
            self.save(count=pending, pending=None)
        if state == "CHILDREN_READY" and self.s.stat(self.private("original")):
            self.files["original"] = self.d["source"]
            self.originals()
            self.save(state="SOURCE_MOVED")
        if self.d["state"] == "SOURCE_MOVED":
            return self.commit()
        self.verify_private()
        self.save(state="ROLLING_BACK")
        return self.restore()


def _terminal(store, marker, split_id):
    # A durable terminal journal distinguishes cleanup from a pre-journal crash.
    data = _load(store, marker, split_id)
    require(data["state"] == "FINALIZING" and not data["files"] and not data.get("deleting"))
    require(store.directories[""] == data["dirs"][""])
    with store.directory(ROOT) as parent:
        require(store.parent_identity(parent) == data["dirs"][ROOT])
    folder = f"{ROOT}/{split_id}"
    info = store.stat(folder)
    if info:
        require(identity(info) == data["dirs"][folder] and not store.entries(folder))
    return data


def _finish(store, config, marker, split_id):
    evidence = store.stat(marker)
    require(evidence is not None)
    data = _terminal(store, marker, split_id)
    folder = f"{ROOT}/{split_id}"
    if store.stat(folder):
        with store.directory(folder) as parent:
            store.sync(parent)
    with store.directory(ROOT) as parent:
        store.sync(parent)
    lock = config.active.lock
    if lock is not None:
        lock.finish(split_id)
    if store.stat(folder):
        def check_folder(parent, leaf):
            current = store.stat_at(parent, leaf)
            require(current is not None and identity(current) == data["dirs"][folder])

        store.remove(folder, directory=True, verify_source=check_folder)

    def check_marker(parent, leaf):
        current, raw = store.read_at(parent, leaf, MAX_JOURNAL, private=True)
        require(os.path.samestat(current, evidence) and current.st_nlink == 1 and raw == _encode(data))

    store.remove(marker, verify_source=check_marker)


def _entries(store):
    if not store.stat(ROOT):
        return []
    return store.entries(ROOT)


def _recover(store, config, name):
    tx = Transaction(store, config, name)
    try:
        tx.load(resume=True)
        return tx.resume()
    except _FAILURES as error:
        if isinstance(error, OSError) and error.errno in (errno.EROFS, errno.EACCES, errno.EPERM):
            return {"split_id": name, "state": "RECOVERY_BLOCKED_READ_ONLY"}
        with suppress(*_FAILURES):
            tx.load()
            if tx.d["state"] != ATTENTION:
                tx.save(state=ATTENTION)
        return {"split_id": name, "state": ATTENTION, "action": "Preserve files for manual inspection."}


def _terminal_inventory(store, config, marker):
    split_id = marker[6:]
    for name in _entries(store):
        if name in (marker, split_id):
            continue
        if name.startswith(".done-") and ID.fullmatch(name[6:]):
            _terminal(store, f"{ROOT}/{name}", name[6:])
            continue
        if not ID.fullmatch(name):
            return False
        tx = Transaction(store, config, name).load()
        if tx.pending_update or tx.d["state"] not in STABLE:
            return False
        tx.verify_private()
    return True


def recover_note_splits(config, vault=None):
    def recover(store, config):
        for name in _entries(store):
            if ID.fullmatch(name):
                try:
                    owner = Transaction(store, config, name).load().d.get("owner")
                except _FAILURES:
                    if vault is None:
                        _recover(store, config, name)
                    continue
                if (owner[0] if owner else None) == vault:
                    _recover(store, config, name)
            elif name.startswith(".done-") and ID.fullmatch(name[6:]):
                with suppress(*_FAILURES):
                    marker = f"{ROOT}/{name}"
                    owner = _terminal(store, marker, name[6:]).get("owner")
                    if (owner[0] if owner else None) == vault and _terminal_inventory(store, config, name):
                        _finish(store, config, marker, name[6:])
            elif vault is not None and name.startswith(".initial-") and ID.fullmatch(name[9:]):
                with suppress(*_FAILURES):
                    split_id = name[9:]
                    folder = f"{ROOT}/{name}"
                    require(not store.stat(f"{ROOT}/{split_id}"))
                    contents = store.entries(folder)
                    require(contents == [JOURNAL])
                    data = _load(store, f"{folder}/{JOURNAL}", split_id)
                    require(data["state"] == "PREPARING" and data["seq"] == 1 and not data["files"] and
                            data["owner"][0] == vault and data["dirs"][f"{ROOT}/{split_id}"] ==
                            identity(store.stat(folder)))
                    for path, key in data["dirs"].items():
                        if path != f"{ROOT}/{split_id}":
                            with store.directory(path) as parent:
                                require(store.parent_identity(parent) == key)
                    # The durable intent proves publication never started.
                    store.move(folder, f"{ROOT}/{split_id}")
                    _recover(store, config, split_id)

    with suppress(*_FAILURES):
        with Storage(config.vault_path, config.active.identity) as store:
            if not _entries(store):
                return
        confined(config, recover)


def managed_link(config, rel, *, opened=None):
    """Verify that a live hard link is paired with the recorded private output."""
    with suppress(OSError, EditError, ValueError, KeyError, TypeError, IndexError):
        with Storage(config.vault_path, config.active.identity) as store:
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


def inspect_journals(config, *, owners=None, visible=None):
    result = {}
    warning = False
    try:
        with Storage(config.vault_path, config.active.identity) as store:
            names = set(_entries(store))
            ids = set()
            for name in names - {".move", ".done-move"}:
                key = name.removeprefix(".done-")
                if ID.fullmatch(key):
                    ids.add(key)
                else:
                    warning = True
            for name in sorted(ids):
                try:
                    marker = f".done-{name}"
                    if marker in names:
                        data = _terminal(store, f"{ROOT}/{marker}", name)
                        tx = None
                        writable = {ROOT}
                        needs_write = True
                    else:
                        tx = Transaction(store, config, name).load()
                        data = tx.d
                    if visible is not None and not visible(data, tx):
                        continue
                    if owners is not None:
                        owners[name] = data.get("owner")
                    if marker not in names:
                        writable = {tx.folder}
                        needs_write = tx.pending_update or data["state"] not in STABLE
                        if not needs_write:
                            tx.verify_private()
                        elif data["state"] == "FINALIZING":
                            writable.add(ROOT)
                        elif data["state"] not in STABLE:
                            if "original" in tx.files or data["state"] in ("CHILDREN_READY", "SOURCE_MOVED"):
                                writable.add(posixpath.dirname(tx.paths[0]))
                            for i in range(1, (data["pending"] or data["count"]) + 1):
                                if f"q{i}" not in tx.files:
                                    writable.add(posixpath.dirname(tx.paths[i]))
                    state = data["state"]
                    if needs_write and state != ATTENTION:
                        if any(not os.access(os.path.join(config.vault_path, folder), os.W_OK)
                               for folder in writable):
                            state = "RECOVERY_BLOCKED_READ_ONLY"
                        elif state in STABLE:
                            state = "RECOVERY_PENDING"
                    result[name] = (state, data["paths"], "backup" in data["files"])
                except _FAILURES:
                    if visible is None:
                        result[name] = (ATTENTION, [], False)
                    else:
                        warning = True
    except _FAILURES:
        warning = True
    return result, warning


def apply(store, config, path, plan_id, expected_revision, target, owner=None, authorize=None,
          excluded=frozenset()):
    entries, warning = inspect_journals(config)
    if warning or any(entry[0] not in STABLE for entry in entries.values()):
        raise EditError(ATTENTION, "The split could not start safely.")
    plan = note_split.build_plan(config, path, target, shared=owner is not None, excluded=excluded)
    tx = Transaction(store, config, secrets.token_hex(16))
    reviewed_id = authorize(plan, tx.id) if authorize is not None else plan.plan_id
    verify_revision(expected_revision, plan.revision, stale_code="STALE_PLAN")
    if reviewed_id != plan_id:
        raise EditError("STALE_PLAN", "Recompute the split plan before applying.")
    plan.require_safe()
    try:
        return tx.apply(plan, target, owner)
    except _FAILURES as error:
        if tx.s.stat(ROOT) and tx.s.stat(tx.folder):
            result = _recover(tx.s, config, tx.id)
            if result["state"] != "FINALIZED":
                return result
        if isinstance(error, EditError):
            raise
        if isinstance(error, FileExistsError):
            raise EditError("STALE_PLAN", "Destination occupied during publication.") from None
        unsupported()


def change(store, config, split_id, action, owner=None, authorize=None):
    if owner is not None or authorize is not None:
        tx = Transaction(store, config, split_id).load()
        if tx.d.get("owner") != owner:
            raise EditError("NOT_FOUND", "Split journal not found.")
        if tx.pending_update:
            raise EditError(ATTENTION, "The split could not start safely.")
        authorize(tx.d, tx)
    try:
        if owner is None and authorize is None:
            tx = Transaction(store, config, split_id).load()
            if tx.d.get("owner") is not None:
                raise EditError("NOT_FOUND", "Split journal not found.")
            tx.load(resume=True)
        if tx.d["state"] not in STABLE or action == "undo" and tx.d["state"] != "HUB_COMMITTED":
            raise EditError("INVALID_STATE", "This operation is unavailable in the current state.")
        return tx.undo() if action == "undo" else tx.finalize()
    except _FAILURES as error:
        if isinstance(error, EditError) and error.code != ATTENTION:
            raise
        result = _recover(store, config, split_id)
        if result["state"] in STABLE and not (action == "undo" and result["state"] == "UNDONE"):
            raise EditError("SPLIT_FAILED", "Operation could not start. Check split status.") from None
        return result
