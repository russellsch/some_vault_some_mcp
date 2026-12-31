"""Host-local coordination for servers sharing a physical vault."""
import hashlib
import json
import os
import secrets
import sys
import stat
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path

from ..core.storage_identity import root_witness
from ..core.split_storage import ROOT


def _acquire(path, exclusive):
    file = os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), "r+b", buffering=0)
    try:
        if os.name == "nt":
            import ctypes
            import msvcrt
            from ctypes import wintypes
            # Lock beyond the record so every shared holder can read the owner.
            class Overlapped(ctypes.Structure):
                _fields_ = [("internal", ctypes.c_size_t * 2), ("offset", ctypes.c_ulonglong),
                            ("event", wintypes.HANDLE)]
            offset = Overlapped(offset=1 << 32)
            handle = wintypes.HANDLE(msvcrt.get_osfhandle(file.fileno()))
            if not ctypes.windll.kernel32.LockFileEx(handle, 3 if exclusive else 1, 0, 1, 0, ctypes.byref(offset)):
                raise BlockingIOError("Vault busy")
        else:
            import fcntl
            fcntl.flock(file, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        return file
    except BaseException:
        file.close()
        raise


class RootLock:
    @staticmethod
    def key(root):
        info = Path(root).stat()
        if sys.platform != "linux" and (witness := root_witness(root)):
            return witness + ".lock"
        volume = os.statvfs(root).f_fsid if sys.platform == "linux" else info.st_dev
        if not info.st_ino:
            raise ValueError("No stable vault identity")
        return f"{volume:x}-{info.st_ino:x}.lock"

    def __init__(self, root, *, shared, state_dir=None, configured=None):
        from ..shared_storage import root_topology
        self.configured = Path(configured or root).absolute()
        self.root = Path(root).resolve(strict=True)
        self.claim = self.root.stat()
        self.topology = root_topology(self.root)
        self.witness = root_witness(self.root)
        self.activation = secrets.token_hex(16)
        self.identity = self.key(self.root)
        self.shared = shared
        self.owner = str(state_dir) if shared else None
        self.files = ExitStack()
        self.folder = Path(os.environ.get("VAULT_LOCK_DIR", Path.home() / ".local/state/some-vault-mcp/locks"))
        if not self.folder.is_absolute() or self.folder.resolve().is_relative_to(self.root):
            raise ValueError("Use a private absolute VAULT_LOCK_DIR outside all vaults")
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.folder_claim = self.folder.stat()
        logical = os.path.normcase(os.path.abspath(configured or root))
        key = "path-" + hashlib.sha256(os.fsencode(logical)).hexdigest()
        self.path = self.folder / self.identity
        self.gate = self.folder / (self.identity + ".io")
        try:
            for path in sorted([self.path, self.folder / key]):
                file = self.files.enter_context(_acquire(path, shared))
                if path == self.path:
                    self.file = file
            with self.operation(startup=True):
                pass
        except BaseException:
            self.close()
            raise

    def check(self):
        if not (os.path.samestat(self.claim, self.configured.stat())
                and os.path.samestat(self.claim, self.root.stat())
                and os.path.samestat(self.folder_claim, self.folder.stat())
                and os.path.samestat(os.fstat(self.file.fileno()), self.path.stat())
                and self.witness == root_witness(self.root)):
            raise ValueError("VAULT_NOT_AVAILABLE")

    def verify(self):
        from ..shared_storage import root_topology
        self.check()
        return self.topology == root_topology(self.root)

    def _load(self):
        record = self.path.read_bytes()
        ids = set()
        if record:
            try:
                data = json.loads(record)
                if (data["owner"] != self.owner or not self.witness or data["root"] != self.witness
                        or data["version"] != 1 or not isinstance(data["ids"], list)):
                    raise ValueError
                ids = set(data["ids"])
            except (ValueError, TypeError, KeyError):
                raise ValueError("Finish shared recovery or inspect the original installation first") from None

        self.ids = ids
        self.pending = bool(record)

    def reconcile(self):
        """Never recover a copied journal or silently forget a missing one."""
        folder = self.root / ROOT
        try:
            info = folder.lstat()
        except FileNotFoundError:
            names = set()
        else:
            if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise ValueError("Inspect transaction storage")
            names = set(os.listdir(folder))
        terminals = {name[6:] for name in names if name.startswith(".done-")}
        actual = {"move" if name == ".move" else name.removeprefix(".initial-")
                  for name in names if not name.startswith(".done-")}
        if self.ids - actual - terminals or actual - terminals - self.ids:
            raise ValueError("Pending ownership and vault journals disagree. Inspect original storage.")
        return names

    @contextmanager
    def operation(self, *, write=False, startup=False):
        with _acquire(self.gate, write):
            self.check()
            self._load()
            if not startup:
                self.reconcile()
            yield
            self.check()

    @contextmanager
    def single_vault(self, config, *, write=False, transaction=False, recover=False):
        from ..core.split_transaction import STABLE, inspect_journals, recover_note_splits
        from ..shared_mutations import _move_pending, _recover_move
        # Ordinary atomic writes may run during a scan. A multi-file change
        # must also exclude readers until the whole tree is consistent.
        exclusive = transaction or recover
        writer = _acquire(self.path.with_suffix(".writer"), True) if write or exclusive else nullcontext()
        with writer, self.operation(write=exclusive):
            if not self.verify():
                raise ValueError("VAULT_NOT_AVAILABLE")
            if recover:
                _recover_move(config, None)
                recover_note_splits(config)
                self.reconcile()
            if self.pending or os.path.lexists(self.root / ROOT):
                owners = {}
                journals, warning = inspect_journals(config, owners=owners)
                if (_move_pending(config) or warning or set(journals) != self.ids or any(owners.values())
                        or any(value[0] not in STABLE for value in journals.values())):
                    raise ValueError("Vault requires writable recovery or inspection")
            yield
            if not self.verify():
                raise ValueError("VAULT_NOT_AVAILABLE")

    def _store(self, pending):
        self.check()
        if pending and not self.witness:
            raise ValueError("Recovery identity unavailable")
        data = json.dumps(dict(version=1, owner=self.owner, root=self.witness,
                               ids=sorted(self.ids))).encode() if pending else b""
        self.file.seek(0)
        if self.file.write(data) != len(data):
            raise OSError("Incomplete pending record")
        self.file.truncate(len(data))
        os.fsync(self.file.fileno())
        if os.name != "nt":
            fd = os.open(self.folder, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        self.pending = pending

    def begin(self, key):
        self.ids.add(key)
        self._store(True)

    def finish(self, key):
        if key in self.ids:
            self.ids.remove(key)
            self._store(bool(self.ids))

    def mark(self, pending):
        if not pending and self.ids:
            raise ValueError("Unfinished vault transactions")
        if pending != self.pending:
            self._store(pending)

    def close(self):
        self.files.close()
