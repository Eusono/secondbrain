"""Windows pipe readiness and bounded Git process-tree lifetime."""
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import msvcrt
from pathlib import PureWindowsPath
import subprocess
import time

_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_nt = ctypes.WinDLL("ntdll")


def _bind(dll, name, restype, *argtypes):
    fn = getattr(dll, name)
    fn.restype = restype
    fn.argtypes = argtypes
    return fn


_close = _bind(_kernel, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
_create_job = _bind(_kernel, "CreateJobObjectW", wintypes.HANDLE, wintypes.LPVOID, wintypes.LPCWSTR)
_set_job = _bind(_kernel, "SetInformationJobObject", wintypes.BOOL,
                 wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
_assign = _bind(_kernel, "AssignProcessToJobObject", wintypes.BOOL, wintypes.HANDLE, wintypes.HANDLE)
_resume = _bind(_nt, "NtResumeProcess", wintypes.LONG, wintypes.HANDLE)
_peek = _bind(_kernel, "PeekNamedPipe", wintypes.BOOL, wintypes.HANDLE, wintypes.LPVOID,
              wintypes.DWORD, wintypes.LPDWORD, wintypes.LPDWORD, wintypes.LPDWORD)
_query_job = _bind(_kernel, "QueryInformationJobObject", wintypes.BOOL, wintypes.HANDLE,
                   ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, wintypes.LPDWORD)
_open_process = _bind(_kernel, "OpenProcess", wintypes.HANDLE,
                      wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_in_job = _bind(_kernel, "IsProcessInJob", wintypes.BOOL,
                wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL))
_image = _bind(_kernel, "QueryFullProcessImageNameW", wintypes.BOOL,
               wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, wintypes.LPDWORD)
_terminate = _bind(_kernel, "TerminateProcess", wintypes.BOOL, wintypes.HANDLE, wintypes.UINT)


def _stop_hook_children(job: int, git_pid: int) -> None:
    """Stop owned hook processes first, giving Git a chance to unwind its ref locks."""
    capacity = 8
    for _ in range(8):
        class ProcessList(ctypes.Structure):
            _fields_ = [("assigned", wintypes.DWORD), ("count", wintypes.DWORD),
                        ("pids", ctypes.c_size_t * capacity)]

        processes = ProcessList()
        if _query_job(job, 3, ctypes.byref(processes), ctypes.sizeof(processes), None):
            break
        if ctypes.get_last_error() != 234:  # ERROR_MORE_DATA
            return
        capacity = max(2 * capacity, processes.assigned)
    else:
        return

    for pid in processes.pids[:processes.count]:
        if pid == git_pid:
            continue
        child = _open_process(0x1001, False, pid)  # QUERY_LIMITED_INFORMATION | TERMINATE
        if not child:
            continue
        try:
            member = wintypes.BOOL()
            if not _in_job(child, job, ctypes.byref(member)) or not member.value:
                continue
            image = ctypes.create_unicode_buffer(32768)
            length = wintypes.DWORD(len(image))
            if not _image(child, 0, image, ctypes.byref(length)):
                continue
            # The Git for Windows launcher may start the real git.exe as a child.
            if PureWindowsPath(image.value).name.casefold() != "git.exe":
                _terminate(child, 1)
        finally:
            _close(child)


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
        ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
        ("max_working_set", ctypes.c_size_t), ("process_limit", wintypes.DWORD),
        ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [("basic", _BasicLimits), ("io", ctypes.c_uint64 * 6),
                ("memory", ctypes.c_size_t * 4)]


@contextmanager
def owned_process(args, **kwargs):
    """Attach a suspended child to a kill-on-close job before it can run hooks."""
    job = _create_job(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        limits = _ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not _set_job(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        proc = subprocess.Popen(args, creationflags=0x00000004, **kwargs)  # CREATE_SUSPENDED
        try:
            if not _assign(job, int(proc._handle)):
                raise ctypes.WinError(ctypes.get_last_error())
            status = _resume(int(proc._handle))
            if status < 0:
                raise OSError(f"Cannot resume Windows child (NTSTATUS {status:#x})")
            yield proc, lambda: _stop_hook_children(job, proc.pid)
        finally:
            _close(job)
            job = None
            if proc.poll() is None:
                proc.kill()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
            proc.wait(timeout=5)
    finally:
        if job is not None:
            _close(job)


def pipe_ready(fd: int, timeout: float) -> bool:
    """Wait until an anonymous pipe has bytes, reaches EOF, or times out."""
    handle = msvcrt.get_osfhandle(fd)
    deadline = time.monotonic() + timeout
    available = wintypes.DWORD()
    while True:
        if not _peek(handle, None, 0, None, ctypes.byref(available), None):
            error = ctypes.get_last_error()
            if error in (109, 233):  # ERROR_BROKEN_PIPE, ERROR_PIPE_NOT_CONNECTED
                return True
            raise ctypes.WinError(error)
        if available.value:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.01, remaining))
