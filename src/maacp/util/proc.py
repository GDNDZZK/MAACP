# SPDX-License-Identifier: AGPL-3.0-only
"""Cross-platform process inspection, reaping, and tree termination helpers."""

from __future__ import annotations

import contextlib
import os
import subprocess
from collections.abc import Sequence
from typing import Any

import psutil


def is_pid_matching(
    pid: int,
    *,
    expected_create_time: float | None = None,
    cmdline_contains: Sequence[str] = (),
    tolerance_s: float = 1.0,
) -> bool:
    """Verify whether `pid` is alive and matches create_time + cmdline markers.

    Used by daemon liveness detection (ARCHITECTURE.md §2.3) to guard against
    stale PID files after OS PID reuse.
    """
    if pid <= 0 or not psutil.pid_exists(pid):
        return False
    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return False
        if expected_create_time is not None:
            actual_ct = proc.create_time()
            if abs(actual_ct - expected_create_time) >= tolerance_s:
                return False
        if cmdline_contains:
            cmdline = " ".join(proc.cmdline())
            for marker in cmdline_contains:
                if marker not in cmdline:
                    return False
        return True
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return False


def terminate_process_tree(
    pid: int,
    *,
    grace_timeout_s: float = 5.0,
    include_parent: bool = True,
) -> list[int]:
    """Terminate children first and then the parent process, returning killed PIDs.

    Sends SIGTERM / TerminateProcess gracefully first, waits up to `grace_timeout_s`,
    and forcefully kills any survivors. Always reaps processes via `psutil.wait_procs`.
    """
    try:
        parent = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return []

    try:
        children = parent.children(recursive=True)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        children = []

    targets: list[psutil.Process] = list(reversed(children))
    if include_parent:
        targets.append(parent)

    terminated_pids: list[int] = []
    for proc in targets:
        try:
            proc.terminate()
            terminated_pids.append(proc.pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    _, alive = psutil.wait_procs(targets, timeout=grace_timeout_s)
    for proc in alive:
        with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            proc.kill()

    if alive:
        psutil.wait_procs(alive, timeout=2.0)

    return terminated_pids


def reap_popen(proc: subprocess.Popen[Any], *, timeout_s: float = 5.0) -> int | None:
    """Wait for a `subprocess.Popen` to exit, escalating terminate -> kill if needed."""
    if proc.poll() is not None:
        return proc.returncode
    try:
        return proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            proc.terminate()
    try:
        return proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            proc.kill()
    try:
        return proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        return proc.poll()


def subprocess_no_window_kwargs() -> dict[str, Any]:
    """Return Windows-specific `creationflags` to suppress console windows."""
    if os.name == "nt":
        create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return {"creationflags": create_no_window}
    return {}


__all__ = [
    "is_pid_matching",
    "reap_popen",
    "subprocess_no_window_kwargs",
    "terminate_process_tree",
]
