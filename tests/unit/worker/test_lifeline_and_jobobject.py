# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for `maacp.worker.lifeline` and `maacp.worker.jobobject`."""

from __future__ import annotations

import ctypes
import os
import sys
import threading
from typing import Any

from maacp.worker.jobobject import (
    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
    PROCESS_ASSIGN_JOB_ACCESS,
    WindowsJobObject,
)
from maacp.worker.lifeline import (
    PpidWatcher,
    StdinLifeline,
    install_linux_pdeathsig,
)


def test_stdin_lifeline_fires_on_pipe_eof() -> None:
    r_fd, w_fd = os.pipe()
    triggered = threading.Event()
    lifeline = StdinLifeline(on_parent_dead=triggered.set, fd=r_fd)
    try:
        lifeline.start()
        assert not triggered.wait(timeout=0.05)
        os.close(w_fd)
        w_fd = -1
        assert triggered.wait(timeout=2.0)
        assert lifeline.triggered is True
    finally:
        lifeline.stop()
        if w_fd >= 0:
            os.close(w_fd)
        os.close(r_fd)


def test_stdin_lifeline_does_not_fire_after_stop() -> None:
    r_fd, w_fd = os.pipe()
    triggered = threading.Event()
    lifeline = StdinLifeline(on_parent_dead=triggered.set, fd=r_fd)
    try:
        lifeline.start()
        lifeline.stop()
        os.close(w_fd)
        w_fd = -1
        assert not triggered.wait(timeout=0.1)
        assert lifeline.triggered is False
    finally:
        if w_fd >= 0:
            os.close(w_fd)
        os.close(r_fd)


def test_ppid_watcher_detects_parent_change() -> None:
    current_ppid = [5000]
    triggered = threading.Event()
    watcher = PpidWatcher(
        expected_ppid=5000,
        poll_interval_s=0.02,
        on_parent_dead=triggered.set,
        getppid_fn=lambda: current_ppid[0],
    )
    try:
        watcher.start()
        assert not triggered.wait(timeout=0.05)
        current_ppid[0] = 1
        assert triggered.wait(timeout=2.0)
        assert watcher.triggered is True
    finally:
        watcher.stop()


def test_linux_pdeathsig_and_ppid_mismatch_guard() -> None:
    if not sys.platform.startswith("linux"):
        assert install_linux_pdeathsig() is False
        return

    # Matching ppid succeeds without firing callback
    called = [False]
    ok = install_linux_pdeathsig(
        expected_ppid=os.getppid(),
        on_parent_dead=lambda: called.__setitem__(0, True),
        sig=0,  # sig=0 clears death signal safely in test process
    )
    assert ok is True
    assert called[0] is False

    # Mismatched ppid triggers race guard callback immediately
    race_called = [False]
    ok2 = install_linux_pdeathsig(
        expected_ppid=os.getppid() + 999999,
        on_parent_dead=lambda: race_called.__setitem__(0, True),
        sig=0,
    )
    assert ok2 is True
    assert race_called[0] is True


def test_windows_job_object_noop_on_non_windows() -> None:
    with WindowsJobObject(_is_windows=False) as job:
        assert job.active is False
        assert job.handle is None
        assert job.assign_pid(1234) is False


def test_windows_job_object_mocked_kernel32_calls() -> None:
    calls: list[tuple[str, Any]] = []

    class _MockKernel32:
        def CreateJobObjectW(self, sec: Any, name: str | None) -> int:
            calls.append(("CreateJobObjectW", (sec, name)))
            return 0x1001

        def SetInformationJobObject(
            self,
            handle: int,
            info_class: int,
            info_ptr: Any,
            info_len: int,
        ) -> int:
            # Verify LimitFlags contains JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            struct_obj = ctypes.cast(
                info_ptr,
                ctypes.POINTER(JOBOBJECT_EXTENDED_LIMIT_INFORMATION),
            ).contents
            calls.append(
                (
                    "SetInformationJobObject",
                    (
                        handle,
                        info_class,
                        struct_obj.BasicLimitInformation.LimitFlags,
                        info_len,
                    ),
                )
            )
            return 1

        def OpenProcess(self, access: int, inherit: int, pid: int) -> int:
            calls.append(("OpenProcess", (access, inherit, pid)))
            return 0x2002

        def AssignProcessToJobObject(self, job_handle: int, proc_handle: int) -> int:
            calls.append(("AssignProcessToJobObject", (job_handle, proc_handle)))
            return 1

        def CloseHandle(self, handle: int) -> int:
            calls.append(("CloseHandle", handle))
            return 1

    with WindowsJobObject(name="test-job", _kernel32=_MockKernel32(), _is_windows=True) as job:
        assert job.active is True
        assert job.handle == 0x1001
        assert job.assign_pid(4242) is True

    assert job.active is False
    assert calls[0] == ("CreateJobObjectW", (None, "test-job"))
    assert calls[1][0] == "SetInformationJobObject"
    assert calls[1][1][0] == 0x1001
    assert calls[1][1][1] == JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS
    assert calls[1][1][2] == JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    assert calls[1][1][3] == ctypes.sizeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION)
    assert calls[2] == ("OpenProcess", (PROCESS_ASSIGN_JOB_ACCESS, 0, 4242))
    assert calls[3] == ("AssignProcessToJobObject", (0x1001, 0x2002))
    assert calls[4] == ("CloseHandle", 0x2002)
    assert calls[5] == ("CloseHandle", 0x1001)
