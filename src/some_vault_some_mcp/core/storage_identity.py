"""Physical vault identity, independent of mutable directory timestamps."""
import ctypes
import hashlib
import os
import stat
import sys
from contextvars import ContextVar

cursor_root = ContextVar("cursor_root", default="")


def _linux_birth(path, info):
    # statx has a fixed layout on both Linux architectures we ship.
    class Statx(ctypes.Structure):
        _fields_ = [("mask", ctypes.c_uint32), ("_pad", ctypes.c_byte * 28),
                    ("ino", ctypes.c_uint64), ("_pad2", ctypes.c_byte * 40),
                    ("birth", ctypes.c_int64), ("ns", ctypes.c_uint32), ("_tail", ctypes.c_byte * 164)]

    data = Statx()
    libc = ctypes.CDLL(None, use_errno=True)
    if (libc.statx(-100, os.fsencode(path), 0x100, 0x900, ctypes.byref(data))
            or data.mask & 0x900 != 0x900 or data.ino != info.st_ino):
        return None
    return data.birth, data.ns


def _mac_volume(path):
    # ATTR_VOL_INFO | ATTR_VOL_UUID
    attrs = (ctypes.c_uint32 * 6)(5, 0, 0x80040000, 0, 0, 0)
    result = ctypes.create_string_buffer(20)
    if ctypes.CDLL(None).getattrlist(os.fsencode(path), attrs, result, 20, 0):
        raise OSError("Cannot identify volume")
    return result.raw[4:].hex()


def _windows_id(path):
    from ctypes import wintypes as w
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.restype = w.HANDLE
    handle = api.CreateFileW(os.fspath(path), 0x80, 7, None, 3, 0x02000000, None)
    if handle == w.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        data = ctypes.create_string_buffer(24)  # FILE_ID_INFO
        if not api.GetFileInformationByHandleEx(w.HANDLE(handle), 18, data, len(data)):
            raise ctypes.WinError(ctypes.get_last_error())
        return data.raw.hex()
    finally:
        api.CloseHandle(w.HANDLE(handle))


def root_witness(path) -> str | None:
    """Return a restart-stable digest or decline replay on an unproven volume."""
    info = os.stat(path, follow_symlinks=False)
    if not info.st_ino or not stat.S_ISDIR(info.st_mode):
        return None
    try:
        if sys.platform == "linux":
            volume, birth = os.statvfs(path).f_fsid, _linux_birth(path, info)
        elif sys.platform == "darwin":
            volume, birth = _mac_volume(path), info.st_birthtime
        elif os.name == "nt":
            volume = _windows_id(path)
            birth = getattr(info, "st_birthtime_ns", None) or info.st_ctime_ns
        else:
            return None
    except (AttributeError, OSError):
        return None
    if not volume or not birth or not os.path.samestat(info, os.stat(path, follow_symlinks=False)):
        return None
    return hashlib.sha256(repr((volume, info.st_ino, birth)).encode()).hexdigest()
