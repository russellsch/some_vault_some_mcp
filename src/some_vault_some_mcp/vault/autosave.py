"""Optional local Git snapshots. Never stage in the working index or update HEAD."""
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from ..shared_storage import physical_root, validate_layout
from ..core.paths import EXCLUDED_DIRS, redirected
from ..core.split_storage import ROOT, Storage

REF = "refs/vault-mcp/autosave"
BUDGET = 5
_EXCLUDED = EXCLUDED_DIRS - {".obsidian"}
_OPERATIONS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_START", "BISECT_LOG",
               "rebase-apply", "rebase-merge", "sequencer", "index.lock")
log = logging.getLogger(__name__)


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class _Pause(Exception):
    """Only fixed, operator-safe descriptions may reach status."""


class _Unsupported(_Pause):
    pass


def _check(ok, reason):
    if not ok:
        raise _Pause(reason)


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_nlink,
            info.st_mtime_ns, info.st_ctime_ns)


class AutosaveWorker:
    def __init__(self, config, *, state_dir=None, verify_root=None, private_paths=()):
        self.config = config
        self.state_dir = state_dir
        self.verify_root = verify_root
        self.private_paths = tuple(private_paths)
        self.lock = config.active.lock
        self.activation = self.lock.activation if self.lock else None
        self._stop = threading.Event()
        self._thread = None
        self._busy = threading.Lock()
        self._validated = None
        self._status = dict(state="idle" if config.git_auto_commit_enabled else "disabled",
                            last_check=None, last_success_oid=None, last_success_time=None, reason=None)

    def status(self):
        return self._status.copy()

    def _report(self, state, reason=None, **updates):
        self._status = dict(self._status, state=state, reason=reason, **updates)
        logger = log.warning if reason else log.info
        logger("Git autosave vault=%s %s", self.lock.identity if self.lock else None, self._status)

    def start(self):
        if self.config.git_auto_commit_enabled and self._thread is None:
            self._stop.clear()
            if self._status["reason"] != "outcome-unknown":
                self._report("idle")
            self._thread = threading.Thread(target=self._loop, name="vault-autosave", daemon=True)
            try:
                self._thread.start()
            except Exception:
                self._thread = None
                raise

    def _loop(self):
        while not self._stop.wait(self.config.git_auto_commit_interval_seconds):
            self.run_once()

    def stop(self):
        self._stop.set()
        if self._thread is threading.current_thread():
            return
        if self._thread:
            self._thread.join()
            self._thread = None
        with self._busy:
            if self._status["reason"] != "outcome-unknown":
                self._report("disabled")

    def run_once(self):
        if not self.config.git_auto_commit_enabled or not self._busy.acquire(False):
            return
        try:
            if self._stop.is_set() or self._status["reason"] == "outcome-unknown":
                return
            self._report("running", last_check=_now())
            oid = _Capture(self).run()
            if oid:
                self._report("idle", last_success_oid=oid.decode("ascii"), last_success_time=_now())
            else:
                self._report("idle")
        except _Unsupported as exc:
            self._report("unsupported/not-repo", str(exc))
        except _Pause as exc:
            self._report("paused/error", str(exc))
        except BlockingIOError:
            self._report("paused/error", "vault busy")
        except TimeoutError:
            self._report("paused/error", "attempt timed out")
        except Exception:
            self._report("paused/error", "storage, recovery or Git check failed")
        finally:
            self._busy.release()


class _Capture:
    def __init__(self, worker):
        self.worker = worker
        self.lock = worker.lock
        self.config = worker.config
        self.root = self.lock.root
        self.meta = self.root / ".git"
        self.index = self.meta / "index"
        self.deadline = time.monotonic() + BUDGET
        self.reconciling = False
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0",
                        GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="", LC_ALL="C")

    def remaining(self):
        # Reserve time for reaping and inspecting the authoritative ref after dispatch.
        left = self.deadline - time.monotonic() - (0 if self.reconciling else 0.5)
        if left <= 0:
            raise TimeoutError
        if not self.reconciling and self.worker._stop.is_set():
            raise _Pause("stopping")
        return left

    def wait(self, fn, *args):
        future = self.io.submit(fn, *args)
        while not future.done():
            interval = min(self.remaining(), 0.1)
            try:
                return future.result(timeout=interval)
            except TimeoutError:
                continue
        return future.result()

    @contextmanager
    def process(self, args, *, index=None, discover=False, stdin=subprocess.PIPE):
        self.remaining()
        env = dict(self.env, GIT_INDEX_FILE=str(index or self.index))
        if not discover:
            env.update(GIT_DIR=str(self.meta), GIT_WORK_TREE=str(self.root))
        cmd = [self.executable, "--no-pager", "-c", "core.hooksPath=" + os.devnull,
               "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
               "-c", "core.splitIndex=false", "-c", "commit.gpgSign=false",
               "-c", "maintenance.auto=false", "-c", "gc.auto=0", *args]
        with subprocess.Popen(cmd, cwd=self.root, env=env, stdin=stdin,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                yield proc
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    def git(self, *args, data=None, allowed=(0,), **options):
        with self.process(args, **options) as proc:
            out, err = self.wait(proc.communicate, data)
            _check(proc.returncode in allowed and not err, "Git command or enumeration failed")
            return out if proc.returncode == 0 else None

    def verify(self):
        if self.worker.verify_root:
            _check(self.worker.verify_root() is not False, "vault unavailable")
        _check(self.config.active.lock is self.lock and self.lock.activation == self.worker.activation
               and self.lock.witness and self.lock.verify(), "vault identity unavailable")
        self.lock.reconcile()
        if self.lock.shared:
            from ..shared_mutations import needs_recovery
            _check(not needs_recovery(self.config, self.worker.state_dir, self.config.shared_vault),
                   "recovery required")
        elif self.lock.pending or os.path.lexists(self.root / ROOT):
            from ..shared_mutations import _move_pending
            from ..core.split_transaction import STABLE, inspect_journals
            owners = {}
            journals, warning = inspect_journals(self.config, owners=owners)
            _check(not warning and not _move_pending(self.config) and set(journals) == self.lock.ids
                   and not any(owners.values()) and all(v[0] in STABLE for v in journals.values()),
                   "recovery required")
        self.remaining()

    def repository(self):
        self.executable = shutil.which("git")
        if not self.executable:
            raise _Unsupported("Git unavailable")
        if not os.path.lexists(self.meta) or not stat.S_ISDIR(self.meta.lstat().st_mode) or redirected(self.meta.lstat()):
            raise _Unsupported("standalone repository required (no parent, worktree or submodule)")
        self.meta_id = self.metadata()
        try:
            root = self.git("rev-parse", "--show-toplevel", discover=True)
            if (Path(os.fsdecode(root[:-1])) != self.root or
                    self.git("rev-parse", "--is-bare-repository", "--is-shallow-repository") != b"false\nfalse\n"
                    or self.git("rev-parse", "--show-superproject-working-tree")
                    or self.git("config", "--get-regexp", r"^(extensions\.partialclone|remote\..*\.promisor)$",
                                allowed=(0, 1)) is not None):
                raise _Unsupported("standalone complete repository required")
        except _Pause as exc:
            raise _Unsupported("standalone complete repository required") from exc
        for field in ("user.name", "user.email"):
            _check((self.git("config", "--get", field, allowed=(0, 1)) or b"").strip(),
                   "Git identity required")
        self.private = set()
        for path in (*self.worker.private_paths, self.config.db_path, self.worker.state_dir, self.lock.folder):
            if path:
                path = Path(path).expanduser().absolute()
                for candidate in {path, path.resolve()}:
                    _check(candidate != self.root, "server state overlaps vault")
                    if candidate.is_relative_to(self.root):
                        self.private.add(candidate.relative_to(self.root).as_posix().casefold())
                    else:
                        validate_layout(str(candidate), [str(self.root)])
        validate_layout(str(self.lock.folder), [str(self.root)])
        _check(physical_root(self.lock.folder) == self.lock.folder, "unsafe temporary directory")

    def metadata(self):
        ids = []
        for name in ("", "objects", "refs"):
            path = self.meta / name
            _check(physical_root(path) == path and not redirected(path.lstat()), "unsafe Git metadata")
            ids.append((path.stat().st_dev, path.stat().st_ino))
        for name in ("HEAD", "config", "index", "packed-refs", "refs/vault-mcp", REF,
                     "logs", "logs/refs", "logs/refs/vault-mcp", "logs/" + REF, "objects/info", "objects/pack"):
            path = self.meta / name
            if os.path.lexists(path):
                info = path.lstat()
                _check(not redirected(info) and (stat.S_ISDIR(info.st_mode) or info.st_nlink == 1),
                       "unsafe Git metadata")
        if (any(os.path.lexists(self.meta / name) for name in
                ("commondir", "gitdir", "objects/info/alternates", "info/grafts", "shallow"))
                or any((self.meta / "objects/pack").glob("*.promisor"))):
            raise _Unsupported("standalone complete repository required")
        for bucket in (self.meta / "objects").iterdir():
            _check(not redirected(bucket.lstat()), "unsafe Git object storage")
        return ids

    def source(self):
        _check(self.metadata() == self.meta_id, "repository changed")
        _check(not any(os.path.lexists(self.meta / name) for name in _OPERATIONS), "Git operation in progress")
        _check(not os.path.lexists(self.meta / (REF + ".lock")), "autosave ref locked")
        branch = self.git("symbolic-ref", "-q", "HEAD", allowed=(0, 1))
        _check(branch and branch.startswith(b"refs/heads/"), "detached HEAD")
        head = self.git("rev-parse", "-q", "--verify", "HEAD^{commit}", allowed=(0, 1))
        _check(head, "HEAD commit required")
        index = _stamp(self.index.lstat()) if self.index.exists() else None
        _check(self.git("diff-index", "--cached", "--quiet", "--no-ext-diff", "--ignore-submodules=none",
                        head.strip(), "--", allowed=(0, 1)) is not None, "staged changes")
        return head.strip(), branch, index

    def tip(self):
        _check(self.git("symbolic-ref", "-q", "--no-recurse", REF, allowed=(0, 1)) is None,
               "symbolic autosave ref")
        oid = self.git("rev-parse", "-q", "--verify", REF, allowed=(0, 1))
        _check(oid or not os.path.lexists(self.meta / REF), "invalid autosave ref")
        return oid.strip() if oid else None

    def excluded(self, rel):
        rel = rel.casefold()
        return (any(part in _EXCLUDED or re.fullmatch(r"\..+\.move-[0-9a-f]{16}\.tmp", part, re.S)
                    for part in rel.split("/"))
                or any(rel == item or rel.startswith(item + "/") for item in self.private))

    def marker(self):
        return b"Vault-MCP-Autosave: 1\nVault-MCP-Root: " + self.lock.witness.encode() + b"\nVault-MCP-HEAD: "

    def history(self, tip):
        if not tip:
            self.worker._validated = None
            return None
        cached = self.worker._validated
        if cached and cached[0] == tip and cached[1] == self.private:
            return cached[2]
        reason = "foreign or incomplete autosave history"
        chain = self.git("log", "--no-show-signature", "--no-notes", "-z",
                         "--format=%H%x00%T%x00%P%x00%B%x00%ct", tip, "--").split(b"\x00")
        _check(chain.pop() == b"" and len(chain) % 5 == 0 and chain, reason)
        expected = tip
        blobs = set()
        for i in range(0, len(chain), 5):
            oid, tree, parent, body = chain[i:i + 4]
            _check(oid == expected and re.fullmatch(
                rb"vault: snapshot [^\n]+\n\n" + re.escape(self.marker()) +
                rb"[0-9a-f]{" + str(len(tip)).encode() + rb"}\n", body), reason)
            expected = parent
            for entry in self.git("ls-tree", "-r", "-t", "-z", tree).split(b"\0")[:-1]:
                self.remaining()
                header, path = entry.split(b"\t", 1)
                mode, kind, obj = header.split()
                _check(not self.excluded(os.fsdecode(path)), "forbidden autosave history")
                if kind != b"tree":
                    _check(mode in (b"100644", b"100755") and kind == b"blob", reason)
                    blobs.add(obj)
        _check(not expected, reason)
        if blobs:
            types = self.git("cat-file", "--batch-check=%(objecttype)", data=b"\n".join(blobs) + b"\n")
            _check(types == b"blob\n" * len(blobs), reason)
        timestamp = datetime.fromtimestamp(int(chain[4]), timezone.utc).isoformat(timespec="seconds")
        self.worker._status = dict(self.worker._status, last_success_oid=tip.decode("ascii"),
                                   last_success_time=timestamp)
        self.worker._validated = tip, self.private, chain[1]
        return chain[1]

    def files(self, store):
        # A tracked path absent from disk at enumeration is a deletion. Once
        # enumerated, disappearance or substitution must fail the whole capture.
        ignore_case = self.git("config", "--bool", "--get", "core.ignorecase", allowed=(0, 1)) == b"true\n"
        pending = [""]
        files = {}
        while pending:
            folder = pending.pop()
            with store.directory(folder) as parent, os.scandir(parent) as entries:
                names = {}
                for entry in entries:
                    self.remaining()
                    name = os.fsencode(entry.name)
                    if ignore_case:
                        name = name.lower()
                        _check(name not in names, "ambiguous case-insensitive paths")
                    names[name] = entry
                    rel = folder + "/" + entry.name if folder else entry.name
                    if folder and entry.name.casefold() == ".git":
                        raise _Unsupported("nested repository")
                    if self.excluded(rel):
                        continue
                    # Windows DirEntry.stat omits file IDs and link counts.
                    info = os.lstat(entry.path) if os.name == "nt" else entry.stat(follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode):
                        continue
                    _check(not redirected(info), "unavailable source")
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(rel)
                    elif stat.S_ISREG(info.st_mode):
                        files[rel] = info
                # Linked metadata can still belong to a bare repo. Never follow it to check.
                head = b"head" if ignore_case else b"HEAD"
                if (folder and {head, b"objects", b"refs"} <= names.keys()
                        and (names[head].is_symlink() or names[head].is_file(follow_symlinks=False))
                        and all(names[key].is_symlink() or names[key].is_dir(follow_symlinks=False)
                                for key in (b"objects", b"refs"))):
                    raise _Unsupported("nested bare repository")

        tracked = self.git("ls-files", "--stage", "-z").split(b"\0")[:-1]
        paths = set()
        objects = set()
        for row in tracked:
            header, path = row.split(b"\t", 1)
            mode, oid, stage = header.split()
            if mode == b"160000":
                raise _Unsupported("submodule")
            _check(stage == b"0", "unmerged index")
            key = path.lower() if ignore_case else path
            _check(key not in paths, "ambiguous tracked paths")
            paths.add(key)
            objects.add(oid)
        if objects:
            types = self.git("cat-file", "--batch-check=%(objecttype)", data=b"\n".join(objects) + b"\n")
            _check(types == b"blob\n" * len(objects), "missing Git objects")
        # Classify the names already observed. Re-enumerating untracked files
        # here would turn a concurrent disappearance into a successful deletion.
        untracked = []
        for rel in files:
            path = os.fsencode(rel)
            if (path.lower() if ignore_case else path) not in paths:
                # A leading colon otherwise introduces Git pathspec magic.
                untracked.append(b"./" + path)
        if untracked:
            ignored = self.git("check-ignore", "--no-index", "-z", "--stdin", allowed=(0, 1),
                               data=b"\0".join(untracked) + b"\0")
            for path in (ignored or b"").split(b"\0")[:-1]:
                del files[os.fsdecode(path.removeprefix(b"./"))]
        return files.items()

    def blob(self, store, rel, before, index):
        from ..shared_mutations import managed_link
        reason = "source changed during capture"
        with store.parent(rel) as (parent, leaf), store._open_at(parent, leaf) as (info, stream):
            _check(os.path.samestat(info, before), reason)
            if info.st_nlink != 1:
                _check(managed_link(self.config, rel, opened=info), "unmanaged hard link")
            # Spool large files privately. Git sees bytes only after descriptor validation.
            with tempfile.SpooledTemporaryFile(max_size=1024 * 1024, dir=index.parent) as spool:
                while chunk := stream.read(1024 * 1024):
                    self.remaining()
                    spool.write(chunk)
                store.check_parent(parent)
                store.check_entry(parent, leaf, before)
                _check(spool.tell() == info.st_size and _stamp(os.fstat(stream.fileno())) == _stamp(info), reason)
                spool.seek(0)
                if info.st_size <= 1024 * 1024:
                    return self.git("hash-object", "-w", "--stdin", "--no-filters",
                                    data=spool.read(), index=index).strip()
                with self.process(("hash-object", "-w", "--stdin", "--no-filters"),
                                  index=index, stdin=spool) as proc:
                    out, err = self.wait(proc.communicate)
                    _check(proc.returncode == 0 and not err, "blob insertion failed")
                    return out.strip()

    def tree(self):
        with Storage(self.root, self.lock.claim) as store:
            files = self.files(store)
            with tempfile.TemporaryDirectory(dir=self.lock.folder) as tmp:
                folder = Path(tmp)
                index = folder / "index"
                claim = folder.lstat()
                _check(physical_root(folder) == folder and not redirected(claim), "unsafe temporary directory")
                rows = bytearray()
                for rel, info in files:
                    oid = self.blob(store, rel, info, index)
                    mode = b"100755" if info.st_mode & stat.S_IXUSR else b"100644"
                    rows.extend(mode + b" " + oid + b"\t" + os.fsencode(rel) + b"\0")
                _check(os.path.samestat(claim, folder.lstat()), "temporary directory changed")
                self.git("read-tree", "--empty", index=index)
                self.git("update-index", "-z", "--index-info", data=bytes(rows), index=index)
                tree = self.git("write-tree", index=index).strip()
                store.check_root()
                _check(os.path.samestat(claim, folder.lstat()), "temporary directory changed")
                return tree

    def prepare(self, proc, previous, candidate):
        old = previous or b"0" * len(candidate)
        proc.stdin.write(b"start\noption no-deref\nupdate " + REF.encode() + b" " + candidate + b" " + old +
                         b"\nprepare\n")
        proc.stdin.flush()
        _check(self.wait(proc.stdout.readline) == b"start: ok\n" and
               self.wait(proc.stdout.readline) == b"prepare: ok\n", "ref changed or locked")
        _check(self.tip() == previous, "ref changed during prepare")

    def commit(self, proc):
        proc.stdin.write(b"commit\n")
        proc.stdin.close()
        _check(self.wait(proc.stdout.readline) == b"commit: ok\n" and self.wait(proc.wait) == 0,
               "publication not acknowledged")

    def run(self):
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="autosave-git") as self.io:
            return self.publish()

    def publish(self):
        gate = (self.lock.operation(write=True) if self.lock.shared
                else self.lock.single_vault(self.config, transaction=True))
        dispatched = False
        try:
            with ExitStack() as transaction, ExitStack() as capture:
                capture.enter_context(gate)
                self.verify()
                self.repository()
                source = self.source()
                previous = self.tip()
                prior_tree = self.history(previous)
                tree = self.tree()
                if tree != prior_tree:
                    message = b"vault: snapshot " + _now().encode() + b"\n\n" + self.marker() + source[0] + b"\n"
                    parent = ("-p", previous) if previous else ()
                    candidate = self.git("commit-tree", tree, *parent, data=message).strip()
                self.verify()
                _check(source == self.source() and self.tip() == previous, "repository changed during capture")
                if tree == prior_tree:
                    return None
                proc = transaction.enter_context(self.process(("update-ref", "--stdin", "--no-deref")))
                try:
                    self.prepare(proc, previous, candidate)
                    capture.close()
                    self.remaining()
                    dispatched = True
                    self.commit(proc)
                finally:
                    if not dispatched and proc.poll() is None:
                        # EOF aborts an open transaction and lets Git remove its own lock.
                        proc.stdin.close()
                        proc.wait(timeout=0.25)
        except Exception:
            if not dispatched:
                raise
            self.reconciling = True
            try:
                self.worker._validated = None
                if self.tip() == candidate and self.history(candidate) == tree:
                    return candidate
            except Exception:
                pass
            raise _Pause("outcome-unknown") from None
        self.worker._validated = candidate, self.private, tree
        return candidate
