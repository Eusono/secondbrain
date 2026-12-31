"""Guarded Windows file access on a local drive."""
from contextlib import ExitStack, contextmanager
import ctypes
from ctypes import wintypes
import msvcrt
import os
from pathlib import Path
import secrets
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

class _Overlapped(ctypes.Structure):
    _fields_ = [
        ("internal", ctypes.c_size_t), ("internal_high", ctypes.c_size_t),
        ("offset", wintypes.DWORD), ("offset_high", wintypes.DWORD),
        ("event", wintypes.HANDLE),
    ]


_lock_file = _kernel.LockFileEx
_lock_file.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                       wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_Overlapped))
_lock_file.restype = wintypes.BOOL


def try_lock(fd: int, *, shared: bool) -> bool:
    flags = 1 if shared else 3  # FAIL_IMMEDIATELY | optional EXCLUSIVE_LOCK
    if _lock_file(msvcrt.get_osfhandle(fd), flags, 0, 1, 0, ctypes.byref(_Overlapped())):
        return True
    error = ctypes.get_last_error()
    if error == 33:  # ERROR_LOCK_VIOLATION
        return False
    raise ctypes.WinError(error)


def _open_component(path: Path, directory: bool, handles: ExitStack, *,
                    writable: bool = False, share_write: bool = False) -> int:
    # Open the reparse point itself. Keep each ancestor open without write/delete
    # sharing so it cannot be retargeted or renamed while opening its child.
    # FILE_LIST_DIRECTORY makes the directory handle participate in share checks;
    # an attributes-only handle does not enforce the no-write/no-delete share.
    access = 0x81 if directory else 0x80000000  # LIST_DIRECTORY | READ_ATTRIBUTES / GENERIC_READ
    if writable:
        access |= 0x40000000  # GENERIC_WRITE
    flags = 0x00200000 | 0x02000000  # OPEN_REPARSE_POINT | BACKUP_SEMANTICS
    share = 3 if share_write else 1  # FILE_SHARE_READ | optional FILE_SHARE_WRITE
    disposition = 4 if writable else 3  # OPEN_ALWAYS / OPEN_EXISTING
    handle = _create_file("\\\\?\\" + str(path), access, share, None, disposition, flags, None)
    if handle == _INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    handles.callback(_close, handle)
    info = (wintypes.DWORD * 2)()  # FILE_ATTRIBUTE_TAG_INFO
    if not _info(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    attributes = info[0]
    if attributes & 0x400:
        raise PathSafetyError(f"Reparse point rejected: {path}")
    if bool(attributes & 0x10) != directory:
        if directory:
            raise NotADirectoryError(str(path))
        raise IsADirectoryError(str(path))
    return handle


def _parts(relative: str) -> list[str]:
    parts = normalize_rel_posix(relative).split("/")
    if any(":" in part or part.endswith((".", " ")) for part in parts):
        raise PathSafetyError(f"Invalid Windows path: {relative!r}")
    return parts


@contextmanager
def guarded_directory(path: Path, *, create: bool = False):
    if not path.is_absolute() or len(path.drive) != 2 or path.drive[1] != ":":
        raise OSError("Guarded Windows file access requires an absolute local drive path")
    parts = _parts("/".join(path.parts[1:])) if path.parts[1:] else ()
    with ExitStack() as handles:
        current = Path(path.anchor)
        for part in parts:
            current /= part
            try:
                _open_component(current, True, handles)
            except FileNotFoundError:
                if not create:
                    raise
                current.mkdir(exist_ok=True)
                _open_component(current, True, handles)
        yield current


def open_regular(root: Path, relative: str, *, share_write: bool = False) -> tuple[int, os.stat_result]:
    parts = _parts(relative)
    with guarded_directory(root.joinpath(*parts[:-1])) as parent:
        return _open_leaf(parent / parts[-1], share_write=share_write)


def open_lock(path: Path) -> int:
    with guarded_directory(path.parent, create=True) as parent:
        fd, _ = _open_leaf(parent / _parts(path.name)[0], writable=True, share_write=True)
        return fd


def _open_leaf(path: Path, *, writable: bool = False, share_write: bool = False) -> tuple[int, os.stat_result]:
    with ExitStack() as leaf:
        handle = _open_component(path, False, leaf, writable=writable, share_write=share_write)
        access = os.O_RDWR if writable else os.O_RDONLY
        fd = msvcrt.open_osfhandle(handle, access | os.O_BINARY | os.O_NOINHERIT)
        leaf.pop_all()  # The CRT descriptor now owns the Windows handle.
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise PathSafetyError(f"Not a regular file: {path!s}")
        except BaseException:
            os.close(fd)
            raise
        return fd, st


class _RenameInfo(ctypes.Structure):
    _fields_ = [
        ("replace", wintypes.DWORD), ("root", wintypes.HANDLE),
        ("length", wintypes.DWORD), ("name", wintypes.WCHAR * 1),
    ]


class _IoStatus(ctypes.Structure):
    _fields_ = [("status", ctypes.c_void_p), ("information", ctypes.c_size_t)]


_nt = ctypes.WinDLL("ntdll")
_set_info = _nt.NtSetInformationFile
_set_info.argtypes = (wintypes.HANDLE, ctypes.POINTER(_IoStatus), wintypes.LPVOID,
                      wintypes.DWORD, ctypes.c_int)
_set_info.restype = wintypes.LONG
_to_winerror = _nt.RtlNtStatusToDosError
_to_winerror.argtypes = (wintypes.LONG,)
_to_winerror.restype = wintypes.ULONG

_volume_info = _kernel.GetVolumeInformationByHandleW
_volume_info.argtypes = (
    wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.LPDWORD,
    wintypes.LPDWORD, wintypes.LPDWORD, wintypes.LPWSTR, wintypes.DWORD,
)
_volume_info.restype = wintypes.BOOL


def _require_ntfs(directory: int) -> None:
    filesystem = ctypes.create_unicode_buffer(32)
    if not _volume_info(directory, None, 0, None, None, None, filesystem, len(filesystem)):
        raise ctypes.WinError(ctypes.get_last_error())
    if filesystem.value != "NTFS":
        raise PathSafetyError("Guarded Windows writes require NTFS")


def _discard_temp(handle: int) -> None:
    delete = ctypes.c_ubyte(1)
    _set_info(handle, ctypes.byref(_IoStatus()), ctypes.byref(delete), 1, 13)  # FileDispositionInformation


def _rename_handle(handle: int, directory: int, name: str) -> None:
    encoded = name.encode("utf-16-le")
    size = ctypes.sizeof(_RenameInfo) + len(encoded)
    buffer = ctypes.create_string_buffer(size)
    info = _RenameInfo.from_buffer(buffer)
    info.replace = 1
    info.root = directory
    info.length = len(encoded)
    ctypes.memmove(ctypes.addressof(buffer) + _RenameInfo.name.offset, encoded, len(encoded))
    status = _set_info(handle, ctypes.byref(_IoStatus()), buffer, size, 10)  # FileRenameInformation
    if status < 0:
        raise ctypes.WinError(_to_winerror(status))


def atomic_write_bytes(path: Path, content: bytes, *,
                       allowed_existing_bytes=None) -> None:
    if path.parent == path.parent.parent:
        raise PathSafetyError("Cannot atomically write into the drive root")
    with guarded_directory(path.parent.parent, create=True) as ancestor, ExitStack() as pin, ExitStack() as rename_pin:
        parent = ancestor / _parts(path.parent.name)[0]
        try:
            pinned = _open_component(parent, True, pin)
        except FileNotFoundError:
            parent.mkdir(exist_ok=True)
            pinned = _open_component(parent, True, pin)
        _require_ntfs(pinned)
        target = parent / _parts(path.name)[0]

        def verify_existing() -> None:
            try:
                existing, _ = _open_leaf(target)
            except FileNotFoundError:
                if allowed_existing_bytes is not None and None not in allowed_existing_bytes:
                    raise PathSafetyError(f"Concurrent deletion before atomic replace: {target}") from None
                return
            with os.fdopen(existing, "rb") as source:
                if allowed_existing_bytes is not None and source.read() not in allowed_existing_bytes:
                    raise PathSafetyError(f"Concurrent modification before atomic replace: {target}")

        verify_existing()
        temp = parent / f".brain-{secrets.token_hex(16)}.tmp"
        # GENERIC_WRITE | DELETE; CREATE_NEW; OPEN_REPARSE_POINT.
        handle = _create_file("\\\\?\\" + str(temp), 0x40010000, 0, None, 1, 0x00200000, None)
        if handle == _INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY | os.O_NOINHERIT)
        except BaseException:
            _discard_temp(handle)
            _close(handle)
            raise
        with os.fdopen(fd, "wb") as out:
            try:
                out.write(content)
                out.flush()
                os.fsync(out.fileno())
                verify_existing()
                # NTFS requires write sharing on the destination directory for rename.
                # The no-delete handle still pins it, and the held temp file keeps it
                # nonempty (NTFS rejects setting a reparse point on a nonempty directory).
                directory = _open_component(parent, True, rename_pin, share_write=True)
                pin.close()
                _rename_handle(handle, directory, target.name)
            except BaseException:
                _discard_temp(handle)
                raise
