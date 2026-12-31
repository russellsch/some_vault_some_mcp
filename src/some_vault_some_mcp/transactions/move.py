"""Stage, publish and recover link repairs under a durable move journal."""

import json
import os
import posixpath
from pathlib import Path

from ..core.atomic_write import ensure_parents
from ..core.note_source import EditError, revision
from ..core.note_split import check_split_path
from ..core.privacy import require_unchanged
from ..core.split_references import _walk
from ..core.split_storage import ROOT, confined, identity, require
from ..core.split_transaction import MAX_JOURNAL, STABLE, _create_journal_directory, _encode, inspect_journals
from ..core.storage_identity import root_witness
from .rewrites import ScannedNote, note_identity, plan_links

_MOVE = f"{ROOT}/.move"
_MOVE_DONE = f"{ROOT}/.done-move"


def _image(info, raw):
    return {"inode": identity(info), "size": len(raw), "hash": revision(raw)}


def move_pending(config):
    return any(os.path.lexists(Path(config.vault_path) / name) for name in (_MOVE, _MOVE_DONE))


def check_move_path(path, config=None):
    check_split_path(path, config, shared=True)
    require(path.lower().endswith(".md"))


class _MoveJournal:
    def __init__(self, store, config, vault):
        self.s = store
        self.config = config
        self.lock = config.active.lock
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
            check_move_path(path)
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
        check_move_path(old)
        check_move_path(new)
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
                scanned[rel] = ScannedNote(str(path), content, note_identity(candidate, 0))
            require(old in images and images[old] == (source_image, 1))
            failed = []
            rewrites = plan_links(config.vault_path, scanned, old, new, failed, [])
            require(not failed)

        if protected:
            require_unchanged(source_raw, rewrites.get(old, source_raw), protected)
        repairs = []
        for path, rewritten in rewrites.items():
            if protected and path != old:
                require_unchanged(scanned[path].raw, rewritten, protected)
            repair_path = new if path == old else path
            check_move_path(repair_path)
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


def start_move(store, config, source, destination, update_links, case_only, vault=None, authorize=None):
    require(not store.stat(ROOT) or (not store.stat(_MOVE) and not store.stat(_MOVE_DONE)))
    journal = _MoveJournal(store, config, vault)
    try:
        journal.create(source, destination, update_links, case_only, authorize)
    except (EditError, OSError, ValueError):
        if hasattr(journal, "data") or move_pending(config):
            move_recovery_required()
        raise


def recover_move(config, vault=None):
    if not move_pending(config):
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


def move_recovery_required():
    raise EditError("MOVE_RECOVERY_REQUIRED", "Inspect vault recovery state locally before retrying the move.") from None
