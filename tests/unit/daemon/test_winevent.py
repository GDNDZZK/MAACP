# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for Windows named shutdown events and console ctrl guard."""

from __future__ import annotations

import threading
from typing import Any

import pytest

from maacp.daemon.winevent import (
    CTRL_BREAK_EVENT,
    CTRL_C_EVENT,
    CTRL_CLOSE_EVENT,
    EVENT_MODIFY_STATE,
    WAIT_OBJECT_0,
    WAIT_TIMEOUT,
    WindowsConsoleCtrlGuard,
    WindowsShutdownEvent,
    make_shutdown_event_name,
    signal_named_event,
)


class _FakeKernel32:
    """In-memory mock of kernel32 Event and ConsoleCtrlHandler APIs."""

    def __init__(self) -> None:
        self._next_handle = 100
        self.events: dict[str, threading.Event] = {}
        self.handle_to_name: dict[int, str] = {}
        self.closed_handles: list[int] = []
        self.console_handlers: list[Any] = []
        self.fail_create = False

    def CreateEventW(
        self, _sec: Any, _manual: int, initial: int, name: str
    ) -> int:
        if self.fail_create:
            return 0
        evt = self.events.setdefault(name, threading.Event())
        if initial:
            evt.set()
        h = self._next_handle
        self._next_handle += 1
        self.handle_to_name[h] = name
        return h

    def OpenEventW(self, access: int, _inherit: int, name: str) -> int:
        assert access == EVENT_MODIFY_STATE
        if name not in self.events:
            return 0
        h = self._next_handle
        self._next_handle += 1
        self.handle_to_name[h] = name
        return h

    def SetEvent(self, handle: int) -> int:
        name = self.handle_to_name.get(handle)
        if not name or name not in self.events:
            return 0
        self.events[name].set()
        return 1

    def WaitForSingleObject(self, handle: int, timeout_ms: int) -> int:
        name = self.handle_to_name.get(handle)
        if not name or name not in self.events:
            return 0xFFFFFFFF
        if self.events[name].wait(timeout=timeout_ms / 1000.0):
            return WAIT_OBJECT_0
        return WAIT_TIMEOUT

    def CloseHandle(self, handle: int) -> int:
        self.closed_handles.append(handle)
        self.handle_to_name.pop(handle, None)
        return 1

    def SetConsoleCtrlHandler(self, handler: Any, add: int) -> int:
        if add:
            self.console_handlers.append(handler)
        else:
            if handler in self.console_handlers:
                self.console_handlers.remove(handler)
        return 1


def test_make_shutdown_event_name() -> None:
    assert make_shutdown_event_name(12345) == r"Local\maacp-shutdown-12345"


def test_non_windows_noops() -> None:
    evt = WindowsShutdownEvent("Local\\test-noop", _is_windows=False)
    assert evt.active is False
    assert evt.handle is None
    assert evt.signal() is False
    evt.start_watcher(lambda: None)
    evt.close()

    assert signal_named_event("Local\\test-noop", _is_windows=False) is False

    guard = WindowsConsoleCtrlGuard(lambda _c: None, _is_windows=False)
    assert guard.active is False
    guard.close()


def test_windows_shutdown_event_and_signal_named_event() -> None:
    k32 = _FakeKernel32()
    name = make_shutdown_event_name(9999)
    triggered = threading.Event()

    with WindowsShutdownEvent(name, _kernel32=k32, _is_windows=True) as evt:
        assert evt.active is True
        assert evt.name == name
        evt.start_watcher(triggered.set, poll_ms=20)

        assert signal_named_event("Local\\nonexistent", _kernel32=k32, _is_windows=True) is False
        assert signal_named_event(name, _kernel32=k32, _is_windows=True) is True
        assert triggered.wait(timeout=2.0)

    assert not evt.active
    assert len(k32.closed_handles) >= 2


def test_windows_shutdown_event_create_failure() -> None:
    k32 = _FakeKernel32()
    k32.fail_create = True
    with pytest.raises(OSError, match="CreateEventW"):
        WindowsShutdownEvent("Local\\bad", _kernel32=k32, _is_windows=True)


def test_windows_console_ctrl_guard() -> None:
    k32 = _FakeKernel32()
    received: list[int] = []

    with WindowsConsoleCtrlGuard(received.append, _kernel32=k32, _is_windows=True) as guard:
        assert guard.active is True
        assert len(k32.console_handlers) == 1
        cb = k32.console_handlers[0]
        assert cb(CTRL_C_EVENT) == 1
        assert cb(CTRL_CLOSE_EVENT) == 1
        assert cb(CTRL_BREAK_EVENT) == 1
        assert cb(99) == 0

    assert received == [CTRL_C_EVENT, CTRL_CLOSE_EVENT, CTRL_BREAK_EVENT]
    assert guard.active is False
    assert k32.console_handlers == []
