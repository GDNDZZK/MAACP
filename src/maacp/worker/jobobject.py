# SPDX-License-Identifier: AGPL-3.0-only
"""Windows Job Object (`KILL_ON_JOB_CLOSE`) wrapper with safe non-Windows no-op.

Implements ARCHITECTURE.md §2.8: when the daemon process is forcefully terminated
on Windows, the kernel closes its Job Object handle and immediately terminates all
assigned worker subprocesses.
"""

from __future__ import annotations

import ctypes
import logging
import subprocess
import sys
from typing import Any

logger = logging.getLogger(__name__)

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: int = 0x00002000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS: int = 9
PROCESS_TERMINATE: int = 0x0001
PROCESS_SET_QUOTA: int = 0x0100
PROCESS_ASSIGN_JOB_ACCESS: int = PROCESS_SET_QUOTA | PROCESS_TERMINATE


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    """Win32 `JOBOBJECT_BASIC_LIMIT_INFORMATION` struct."""

    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class IO_COUNTERS(ctypes.Structure):
    """Win32 `IO_COUNTERS` struct."""

    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    """Win32 `JOBOBJECT_EXTENDED_LIMIT_INFORMATION` struct."""

    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _configure_kernel32(kernel32: Any) -> Any:
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p

    kernel32.SetInformationJobObject.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    kernel32.SetInformationJobObject.restype = ctypes.c_int

    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p

    kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel32.AssignProcessToJobObject.restype = ctypes.c_int

    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    return kernel32

def _get_win_last_error() -> int:
    get_last_err: Any = getattr(ctypes, "get_last_error", None)
    if get_last_err is None:
        return 0
    return int(get_last_err())
class WindowsJobObject:
    """Manages a Windows Job Object configured with `KILL_ON_JOB_CLOSE`.

    On non-Windows platforms (Linux / macOS), all methods are safe no-ops and
    `active` is `False`.
    """

    def __init__(
        self,
        name: str | None = None,
        *,
        _kernel32: Any = None,
        _is_windows: bool | None = None,
    ) -> None:
        self._name = name
        self._is_windows = (sys.platform == "win32") if _is_windows is None else _is_windows
        self._kernel32: Any = None
        self._handle: Any = None

        if not self._is_windows:
            return

        if _kernel32 is not None:
            self._kernel32 = _kernel32
        else:
            win_dll_cls = getattr(ctypes, "WinDLL", None)
            if win_dll_cls is None:
                return
            self._kernel32 = _configure_kernel32(win_dll_cls("kernel32", use_last_error=True))

        self._create_and_configure()

    def _create_and_configure(self) -> None:
        assert self._kernel32 is not None
        handle = self._kernel32.CreateJobObjectW(None, self._name)
        if not handle:
            err = _get_win_last_error()
            raise OSError(f"CreateJobObjectW failed (winerror={err})")

        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE

        ok = self._kernel32.SetInformationJobObject(
            handle,
            JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            err = _get_win_last_error()
            self._kernel32.CloseHandle(handle)
            raise OSError(f"SetInformationJobObject(KILL_ON_JOB_CLOSE) failed (winerror={err})")

        self._handle = handle
    @property
    def active(self) -> bool:
        """Return True when backed by an open Windows Job Object handle."""
        return self._handle is not None

    @property
    def handle(self) -> Any:
        """Return the raw Windows HANDLE value or `None`."""
        return self._handle

    def assign_pid(self, pid: int) -> bool:
        """Assign an existing child process by PID into the Job Object.

        Returns `True` on success on Windows, or `False` on non-Windows / closed handle.
        """
        if not self._handle or self._kernel32 is None:
            return False

        proc_handle = self._kernel32.OpenProcess(PROCESS_ASSIGN_JOB_ACCESS, 0, int(pid))
        if not proc_handle:
            err = _get_win_last_error()
            logger.warning("OpenProcess(pid=%d) failed for Job Object (winerror=%d)", pid, err)
            return False

        try:
            ok = bool(self._kernel32.AssignProcessToJobObject(self._handle, proc_handle))
            if not ok:
                err = _get_win_last_error()
                logger.warning(
                    "AssignProcessToJobObject(pid=%d) failed (winerror=%d)", pid, err
                )
            return ok
        finally:
            self._kernel32.CloseHandle(proc_handle)
    def assign_popen(self, proc: subprocess.Popen[Any]) -> bool:
        """Assign a `subprocess.Popen` child process into the Job Object."""
        return self.assign_pid(proc.pid)

    def close(self) -> None:
        """Close the Job Object handle idempotently (terminating assigned children on Windows)."""
        handle = self._handle
        self._handle = None
        if handle and self._kernel32 is not None:
            self._kernel32.CloseHandle(handle)

    def __enter__(self) -> WindowsJobObject:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


__all__ = [
    "IO_COUNTERS",
    "JOBOBJECT_BASIC_LIMIT_INFORMATION",
    "JOBOBJECT_EXTENDED_LIMIT_INFORMATION",
    "JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS",
    "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE",
    "PROCESS_ASSIGN_JOB_ACCESS",
    "PROCESS_SET_QUOTA",
    "PROCESS_TERMINATE",
    "WindowsJobObject",
]
