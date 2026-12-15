"""Hold a file open as an on-access file scanner does, for tests of moves that Windows refuses meanwhile."""

from __future__ import annotations

import ctypes
from collections.abc import Callable
from pathlib import Path

_GENERIC_READ = 0x80000000
_SHARE_READ = 0x1
_SHARE_READ_WRITE = _SHARE_READ | 0x2
_SHARE_DELETE = 0x4
_OPEN_EXISTING = 3
# Lets CreateFileW open a directory as well as a file.
_BACKUP_SEMANTICS = 0x02000000


def hold_for_scan(path: Path, *, share_delete: bool = True, share_write: bool = True) -> Callable[[], None]:
    """Open path for reading, sharing reads, writes and by default deletes, and return what closes it.

    A scanner such as Microsoft Defender shares every access, so only a directory around the file is held
    back. share_delete=False holds the file itself as a reader that shares no deletion does, and
    share_write=False as one that shares no writing does, as Windows treats a running program.
    """
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                     wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    share = (_SHARE_READ_WRITE if share_write else _SHARE_READ) | (_SHARE_DELETE if share_delete else 0)
    handle = kernel32.CreateFileW(str(path), _GENERIC_READ, share, None, _OPEN_EXISTING, _BACKUP_SEMANTICS, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    closed = []

    def close() -> None:
        if not closed:
            closed.append(True)
            kernel32.CloseHandle(handle)

    return close
