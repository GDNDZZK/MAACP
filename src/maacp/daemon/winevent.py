# SPDX-License-Identifier: AGPL-3.0-only
"""Windows named shutdown event and console control handler via ctypes kernel32.

Implements ARCHITECTURE.md §2.3, §2.5, and §2.7:
- Detached Windows daemon processes have no console, so `CTRL_BREAK_EVENT` is
  unavailable. `maacp daemon run` creates a named Win32 Event object
  (`Local\\maacp-shutdown-<pid>`) and waits on it in a background thread;
  `maacp daemon stop` calls `OpenEventW` + `SetEvent` as the HTTP fallback.
- Foreground Windows daemons additionally register `SetConsoleCtrlHandler` to
  catch `CTRL_C_EVENT`, `CTRL_BREAK_EVENT`, `CTRL_CLOSE_EVENT`, and
  `CTRL_SHUTDOWN_EVENT` and trigger the same graceful shutdown sequence.

On non-Windows platforms all classes/functions operate as safe no-ops unless
explicitly injected with `_is_windows=True` and a mock `_kernel32` for testing.
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import threading
from collections.abc import Callable
from typing import Any

logger = logging.getLogger("maacp.daemon.winevent")

# Win32 constants
EVENT_MODIFY_STATE: int = 0x0002
WAIT_OBJECT_0: int = 0x00000000
WAIT_TIMEOUT: int = 0x00000102
WAIT_FAILED: int = 0xFFFFFFFF

CTRL_C_EVENT: int = 0
CTRL_BREAK_EVENT: int = 1
CTRL_CLOSE_EVENT: int = 2
CTRL_LOGOFF_EVENT: int = 5
CTRL_SHUTDOWN_EVENT: int = 6

SHUTDOWN_CTRL_EVENTS: frozenset[int] = frozenset(
    {
        CTRL_C_EVENT,
        CTRL_BREAK_EVENT,
        CTRL_CLOSE_EVENT,
        CTRL_LOGOFF_EVENT,
        CTRL_SHUTDOWN_EVENT,
    }
)


def make_shutdown_event_name(pid: int | None = None) -> str:
    """Return the canonical Windows named shutdown event name for a daemon PID."""
    effective_pid = os.getpid() if pid is None else int(pid)
    return f"Local\\maacp-shutdown-{effective_pid}"


def _get_win_last_error() -> int:
    get_last_err: Any = getattr(ctypes, "get_last_error", None)
    if get_last_err is None:
        return 0
    return int(get_last_err())


def _load_kernel32(_kernel32: Any = None) -> Any | None:
    if _kernel32 is not None:
        return _kernel32
    win_dll_cls: Any = getattr(ctypes, "WinDLL", None)
    if win_dll_cls is None:
        return None
    kernel32 = win_dll_cls("kernel32", use_last_error=True)

    kernel32.CreateEventW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_wchar_p,
    ]
    kernel32.CreateEventW.restype = ctypes.c_void_p

    kernel32.OpenEventW.argtypes = [
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_wchar_p,
    ]
    kernel32.OpenEventW.restype = ctypes.c_void_p

    kernel32.SetEvent.argtypes = [ctypes.c_void_p]
    kernel32.SetEvent.restype = ctypes.c_int

    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32

    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int

    kernel32.SetConsoleCtrlHandler.argtypes = [ctypes.c_void_p, ctypes.c_int]
    kernel32.SetConsoleCtrlHandler.restype = ctypes.c_int

    return kernel32


class WindowsShutdownEvent:
    """Named Win32 Event waited on by a daemon process to trigger graceful shutdown."""

    def __init__(
        self,
        name: str | None = None,
        *,
        _kernel32: Any = None,
        _is_windows: bool | None = None,
    ) -> None:
        self._name = name or make_shutdown_event_name()
        self._is_windows = (sys.platform == "win32") if _is_windows is None else _is_windows
        self._kernel32: Any = None
        self._handle: Any = None
        self._stop_flag = threading.Event()
        self._watcher_thread: threading.Thread | None = None

        if not self._is_windows:
            return

        self._kernel32 = _load_kernel32(_kernel32)
        if self._kernel32 is None:
            return

        # Manual-reset, initially non-signaled named event
        handle = self._kernel32.CreateEventW(None, 1, 0, self._name)
        if not handle:
            err = _get_win_last_error()
            raise OSError(f"CreateEventW({self._name!r}) failed (winerror={err})")
        self._handle = handle

    @property
    def name(self) -> str:
        """Return the Windows named event identifier."""
        return self._name

    @property
    def active(self) -> bool:
        """Return True when backed by an open Win32 event handle."""
        return self._handle is not None

    @property
    def handle(self) -> Any:
        """Return the underlying Win32 HANDLE or None."""
        return self._handle

    def start_watcher(
        self,
        on_trigger: Callable[[], None],
        *,
        poll_ms: int = 250,
    ) -> None:
        """Start a daemon thread waiting on the Win32 event and calling `on_trigger`."""
        if not self.active or self._watcher_thread is not None:
            return
        self._stop_flag.clear()

        def _watch() -> None:
            interval = max(10, int(poll_ms))
            while not self._stop_flag.is_set() and self._handle is not None:
                result = int(self._kernel32.WaitForSingleObject(self._handle, interval))
                if self._stop_flag.is_set():
                    return
                if result == WAIT_OBJECT_0:
                    logger.info("Windows shutdown event %s signaled", self._name)
                    try:
                        on_trigger()
                    except Exception:
                        logger.exception("Error in Windows shutdown event callback")
                    return
                if result == WAIT_TIMEOUT:
                    continue
                err = _get_win_last_error()
                logger.warning(
                    "WaitForSingleObject(%s) returned 0x%x (winerror=%d)",
                    self._name,
                    result,
                    err,
                )
                return

        self._watcher_thread = threading.Thread(
            target=_watch,
            name="maacp-win-shutdown-event",
            daemon=True,
        )
        self._watcher_thread.start()

    def signal(self) -> bool:
        """Signal the owned Win32 event handle."""
        if not self.active or self._kernel32 is None:
            return False
        return bool(self._kernel32.SetEvent(self._handle))

    def close(self) -> None:
        """Stop the watcher thread and close the Win32 event handle idempotently."""
        self._stop_flag.set()
        thread = self._watcher_thread
        self._watcher_thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)

        handle = self._handle
        self._handle = None
        if handle and self._kernel32 is not None:
            self._kernel32.CloseHandle(handle)

    def __enter__(self) -> WindowsShutdownEvent:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def signal_named_event(
    name: str,
    *,
    _kernel32: Any = None,
    _is_windows: bool | None = None,
) -> bool:
    """Open an existing named Windows event by name and signal it via `SetEvent`.

    Returns `True` if the event was found and signaled, `False` otherwise.
    """
    is_win = (sys.platform == "win32") if _is_windows is None else _is_windows
    if not is_win or not name:
        return False

    kernel32 = _load_kernel32(_kernel32)
    if kernel32 is None:
        return False

    handle = kernel32.OpenEventW(EVENT_MODIFY_STATE, 0, name)
    if not handle:
        err = _get_win_last_error()
        logger.debug("OpenEventW(%s) failed (winerror=%d)", name, err)
        return False

    try:
        ok = bool(kernel32.SetEvent(handle))
        if not ok:
            err = _get_win_last_error()
            logger.warning("SetEvent(%s) failed (winerror=%d)", name, err)
        return ok
    finally:
        kernel32.CloseHandle(handle)


class WindowsConsoleCtrlGuard:
    """Register `SetConsoleCtrlHandler` for foreground Windows daemon shutdown."""

    def __init__(
        self,
        on_trigger: Callable[[int], None],
        *,
        _kernel32: Any = None,
        _is_windows: bool | None = None,
    ) -> None:
        self._on_trigger = on_trigger
        self._is_windows = (sys.platform == "win32") if _is_windows is None else _is_windows
        self._kernel32: Any = None
        self._handler_ref: Any = None
        self._registered = False

        if not self._is_windows:
            return

        self._kernel32 = _load_kernel32(_kernel32)
        if self._kernel32 is None:
            return

        def _ctrl_handler(ctrl_type: int) -> int:
            if ctrl_type in SHUTDOWN_CTRL_EVENTS:
                try:
                    self._on_trigger(int(ctrl_type))
                except Exception:
                    logger.exception("Error in Windows console ctrl handler")
                return 1
            return 0

        winfunc = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
        handler_type = winfunc(ctypes.c_int, ctypes.c_uint32)
        self._handler_ref = handler_type(_ctrl_handler)

        ok = bool(self._kernel32.SetConsoleCtrlHandler(self._handler_ref, 1))
        if ok:
            self._registered = True
        else:
            err = _get_win_last_error()
            logger.warning("SetConsoleCtrlHandler(add=True) failed (winerror=%d)", err)

    @property
    def active(self) -> bool:
        """Return True when the console control handler is currently registered."""
        return self._registered

    def close(self) -> None:
        """Unregister the console control handler idempotently."""
        if self._registered and self._kernel32 is not None and self._handler_ref is not None:
            self._kernel32.SetConsoleCtrlHandler(self._handler_ref, 0)
        self._registered = False
        self._handler_ref = None

    def __enter__(self) -> WindowsConsoleCtrlGuard:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


__all__ = [
    "CTRL_BREAK_EVENT",
    "CTRL_CLOSE_EVENT",
    "CTRL_C_EVENT",
    "CTRL_LOGOFF_EVENT",
    "CTRL_SHUTDOWN_EVENT",
    "EVENT_MODIFY_STATE",
    "SHUTDOWN_CTRL_EVENTS",
    "WAIT_FAILED",
    "WAIT_OBJECT_0",
    "WAIT_TIMEOUT",
    "WindowsConsoleCtrlGuard",
    "WindowsShutdownEvent",
    "make_shutdown_event_name",
    "signal_named_event",
]
