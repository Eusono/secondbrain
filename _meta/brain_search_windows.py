"""Read-only Windows file access for direct search on a local drive."""
from contextlib import ExitStack
import ctypes
from ctypes import wintypes
import msvcrt
import os
from pathlib import Path
import stat

from brain_common import PathSafetyError, normalize_rel_posix

_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_create_file = _kernel.CreateFileW
_create_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                         wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
_create_file.restype = wintypes.HANDLE
_close = _kernel.CloseHandle
_close.argtypes = (wintypes.HANDLE,)
_close.restype = wintypes.BOOL
_info = _kernel.GetFileInformationByHandleEx
_info.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
_info.restype = wintypes.BOOL
_INVALID_HANDLE = ctypes.c_void_p(-1).value


def _open_component(path: Path, directory: bool, handles: ExitStack) -> int:
    # Open the reparse point itself. Keep each ancestor open without write/delete
    # sharing so it cannot be retargeted or renamed while opening its child.
    # FILE_LIST_DIRECTORY makes the directory handle participate in share checks;
    # an attributes-only handle does not enforce the no-write/no-delete share.
    access = 0x81 if directory else 0x80000000  # LIST_DIRECTORY | READ_ATTRIBUTES / GENERIC_READ
    flags = 0x00200000 | 0x02000000  # OPEN_REPARSE_POINT | BACKUP_SEMANTICS
    handle = _create_file("\\\\?\\" + str(path), access, 1, None, 3, flags, None)
    if handle == _INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    handles.callback(_close, handle)
    info = (wintypes.DWORD * 2)()  # FILE_ATTRIBUTE_TAG_INFO
    if not _info(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    attributes = info[0]
    if attributes & 0x400 or bool(attributes & 0x10) != directory:
        raise PathSafetyError(f"Reparse point or unexpected file type: {path}")
    return handle


def open_regular(root: Path, relative: str) -> tuple[int, os.stat_result]:
    if len(root.drive) != 2 or root.drive[1] != ":":
        raise OSError("Windows direct search requires a local drive path")
    parts = normalize_rel_posix(relative).split("/")
    if any(":" in part or part.endswith((".", " ")) for part in parts):
        raise PathSafetyError(f"Invalid Windows search path: {relative!r}")

    with ExitStack() as ancestors, ExitStack() as leaf:
        current = Path(root.anchor)
        for part in (*root.parts[1:], *parts[:-1]):
            current /= part
            _open_component(current, True, ancestors)
        handle = _open_component(current / parts[-1], False, leaf)
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
        leaf.pop_all()  # The CRT descriptor now owns the Windows handle.
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise PathSafetyError(f"Not a regular file: {relative!r}")
        except BaseException:
            os.close(fd)
            raise
        return fd, st
