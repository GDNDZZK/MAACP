# SPDX-License-Identifier: AGPL-3.0-only
"""Worker orphan protection lifelines (ARCHITECTURE.md §2.8).

Implements:
- Linux `prctl(PR_SET_PDEATHSIG, SIGKILL)` with post-prctl `getppid()` race check
- Cross-platform stdin EOF lifeline daemon thread
- macOS (and optional fallback) parent PID polling watcher
"""

from __future__ import annotations

import ctypes
import logging
import os
import signal
import sys
import threading
from collections.abc import Callable
from typing import Any, BinaryIO

logger = logging.getLogger(__name__)

PR_SET_PDEATHSIG: int = 1
LIFELINE_EXIT_CODE: int = 70


def _default_parent_dead() -> None:
    os._exit(LIFELINE_EXIT_CODE)


def install_linux_pdeathsig(
    expected_ppid: int | None = None,
    *,
    on_parent_dead: Callable[[], None] | None = None,
    sig: int | None = None,
) -> bool:
    """Install Linux `PR_SET_PDEATHSIG(SIGKILL)` and guard against parent-exit race.

    Returns `True` if `prctl` succeeded on Linux, or `False` on non-Linux platforms
    or if `prctl` is unavailable.
    """
    if not sys.platform.startswith("linux"):
        return False

    target_sig = int(signal.SIGKILL if sig is None else sig)
    callback = on_parent_dead or _default_parent_dead

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        prctl = libc.prctl
        prctl.argtypes = [
            ctypes.c_int,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
        ]
        prctl.restype = ctypes.c_int
        rc = int(prctl(PR_SET_PDEATHSIG, target_sig, 0, 0, 0))
    except (OSError, AttributeError) as exc:
        logger.warning("Failed to invoke prctl(PR_SET_PDEATHSIG): %s", exc)
        return False

    if rc != 0:
        err = ctypes.get_errno()
        logger.warning("prctl(PR_SET_PDEATHSIG) returned %d (errno=%d)", rc, err)
        return False

    # Close the race window where the parent already died before prctl ran.
    current_ppid = os.getppid()
    if expected_ppid is not None and current_ppid != expected_ppid:
        logger.warning(
            "Parent PID changed before PR_SET_PDEATHSIG (%d -> %d); exiting",
            expected_ppid,
            current_ppid,
        )
        callback()
    elif expected_ppid is None and current_ppid == 1:
        logger.warning("Worker reparented to PID 1 before PR_SET_PDEATHSIG; exiting")
        callback()

    return True


class StdinLifeline:
    """Daemon thread blocking on stdin until EOF (parent process exit/crash)."""

    def __init__(
        self,
        *,
        on_parent_dead: Callable[[], None] | None = None,
        fd: int | None = None,
        stream: BinaryIO | None = None,
    ) -> None:
        self._on_parent_dead: Callable[[], None] = on_parent_dead or _default_parent_dead
        self._fd = fd
        self._stream = stream
        self._stop_event = threading.Event()
        self._triggered = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def triggered(self) -> bool:
        return self._triggered.is_set()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._watch,
            name="maacp-worker-stdin-lifeline",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Disable the parent-dead callback for normal worker shutdown."""
        self._stop_event.set()

    def _read_chunk(self) -> bytes:
        if self._stream is not None:
            return self._stream.read(1)
        if self._fd is not None:
            return os.read(self._fd, 1)
        if sys.stdin is None:
            return b""
        # Prefer raw os.read(fd, 1) over sys.stdin.buffer.read(1) so the daemon
        # thread never holds io.BufferedReader's lock during interpreter shutdown.
        try:
            stdin_fd = sys.stdin.fileno()
        except (OSError, ValueError, AttributeError):
            stdin_fd = None
        if stdin_fd is not None:
            return os.read(stdin_fd, 1)
        buf = getattr(sys.stdin, "buffer", None)
        if buf is not None:
            return buf.read(1)
        data = sys.stdin.read(1)
        return data.encode("utf-8") if isinstance(data, str) else bytes(data)

    def _watch(self) -> None:
        while not self._stop_event.is_set():
            try:
                chunk = self._read_chunk()
            except (OSError, ValueError):
                chunk = b""

            if not chunk:
                if self._stop_event.is_set():
                    return
                self._triggered.set()
                logger.warning("Worker stdin reached EOF; parent process appears dead")
                self._on_parent_dead()
                return


class PpidWatcher:
    """Daemon thread polling parent PID changes (used on macOS per ARCHITECTURE.md §2.8)."""

    def __init__(
        self,
        expected_ppid: int | None = None,
        *,
        poll_interval_s: float = 1.0,
        on_parent_dead: Callable[[], None] | None = None,
        getppid_fn: Callable[[], int] | None = None,
    ) -> None:
        self._getppid: Callable[[], int] = getppid_fn or os.getppid
        self._expected_ppid: int = (
            int(expected_ppid) if expected_ppid is not None else int(self._getppid())
        )
        self._poll_interval_s = max(0.01, float(poll_interval_s))
        self._on_parent_dead: Callable[[], None] = on_parent_dead or _default_parent_dead
        self._stop_event = threading.Event()
        self._triggered = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def expected_ppid(self) -> int:
        return self._expected_ppid

    @property
    def triggered(self) -> bool:
        return self._triggered.is_set()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._watch,
            name="maacp-worker-ppid-watcher",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=min(1.0, self._poll_interval_s * 2.0))

    def _watch(self) -> None:
        while not self._stop_event.wait(timeout=self._poll_interval_s):
            current = int(self._getppid())
            if current != self._expected_ppid or current <= 1:
                if self._stop_event.is_set():
                    return
                self._triggered.set()
                logger.warning(
                    "Worker parent PID changed (%d -> %d); exiting",
                    self._expected_ppid,
                    current,
                )
                self._on_parent_dead()
                return


class LifelineGuard:
    """Composite handle managing active orphan-protection lifelines."""

    def __init__(
        self,
        *,
        pdeathsig_installed: bool = False,
        stdin_lifeline: StdinLifeline | None = None,
        ppid_watcher: PpidWatcher | None = None,
    ) -> None:
        self.pdeathsig_installed = pdeathsig_installed
        self.stdin_lifeline = stdin_lifeline
        self.ppid_watcher = ppid_watcher

    def stop(self) -> None:
        """Disarm all active lifeline threads during orderly worker shutdown."""
        if self.stdin_lifeline is not None:
            self.stdin_lifeline.stop()
        if self.ppid_watcher is not None:
            self.ppid_watcher.stop()


def install_lifelines(
    *,
    expected_ppid: int | None = None,
    on_parent_dead: Callable[[], None] | None = None,
    enable_stdin: bool = True,
    enable_pdeathsig: bool = True,
    enable_ppid_poll: bool | None = None,
    ppid_poll_interval_s: float = 1.0,
    stdin_fd: int | None = None,
    stdin_stream: Any = None,
) -> LifelineGuard:
    """Activate platform-appropriate orphan protection mechanisms for a worker."""
    callback = on_parent_dead or _default_parent_dead

    pdeathsig_installed = False
    if enable_pdeathsig and sys.platform.startswith("linux"):
        pdeathsig_installed = install_linux_pdeathsig(
            expected_ppid=expected_ppid,
            on_parent_dead=callback,
        )

    stdin_lifeline: StdinLifeline | None = None
    if enable_stdin:
        stdin_lifeline = StdinLifeline(
            on_parent_dead=callback,
            fd=stdin_fd,
            stream=stdin_stream,
        )
        stdin_lifeline.start()

    should_poll_ppid = (sys.platform == "darwin") if enable_ppid_poll is None else enable_ppid_poll
    ppid_watcher: PpidWatcher | None = None
    if should_poll_ppid:
        ppid_watcher = PpidWatcher(
            expected_ppid=expected_ppid,
            poll_interval_s=ppid_poll_interval_s,
            on_parent_dead=callback,
        )
        ppid_watcher.start()

    return LifelineGuard(
        pdeathsig_installed=pdeathsig_installed,
        stdin_lifeline=stdin_lifeline,
        ppid_watcher=ppid_watcher,
    )


__all__ = [
    "LIFELINE_EXIT_CODE",
    "PR_SET_PDEATHSIG",
    "LifelineGuard",
    "PpidWatcher",
    "StdinLifeline",
    "install_lifelines",
    "install_linux_pdeathsig",
]
