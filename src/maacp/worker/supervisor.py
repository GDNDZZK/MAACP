# SPDX-License-Identifier: AGPL-3.0-only
"""Daemon-side WorkerHandle and WorkerSupervisor for MaaCore worker subprocesses.

Strictly aligned with ARCHITECTURE.md §2.8, §4.1, §4.2, and §4.4:
- Cross-platform IPC via `multiprocessing.connection.Listener` (POSIX `AF_UNIX`
  under `Paths.ipc_dir` / `Paths.run_dir`; Windows named pipe `\\\\.\\pipe\\maacp-...`)
- 32-byte random `authkey` passed strictly via `MAACP_IPC_AUTHKEY` environment variable
- Subprocess spawned as `python -m maacp.worker.main --instance <id>` with:
  - `stdin=PIPE` lifeline (never written to)
  - `stdout`/`stderr` redirected to `logs/worker-<id>.log` (never polluting IPC)
  - Platform shared library search paths (`LD_LIBRARY_PATH`, `DYLD_FALLBACK_LIBRARY_PATH`, `PATH`)
  - Windows `CREATE_NO_WINDOW` and `WindowsJobObject` (`KILL_ON_JOB_CLOSE`) assignment
- Async request/response correlation by frame `id`, ordered event frame dispatch,
  background heartbeat loop (default 5s × 3 consecutive timeouts), crash classification,
  and guaranteed `reap_popen` + Unix socket cleanup (zero zombies, zero leaked sockets)
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import secrets
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from multiprocessing.connection import Connection, Listener
from pathlib import Path
from typing import Any

import psutil

from maacp.errors import ErrorCode, MaacpError
from maacp.paths import Paths
from maacp.util.proc import reap_popen, subprocess_no_window_kwargs, terminate_process_tree
from maacp.worker.jobobject import WindowsJobObject
from maacp.worker.main import (
    ENV_CORE_BACKEND,
    ENV_CORE_DIR,
    ENV_IPC_ADDRESS,
    ENV_IPC_AUTHKEY,
    ENV_WORKER_LOG_LEVEL,
    ENV_WORKER_PPID,
    ipc_family_for_address,
)
from maacp.worker.protocol import (
    ConnectArgs,
    ConnectResult,
    EventFrame,
    HelloResult,
    InitArgs,
    RequestFrame,
    ResponseFrame,
    RunResult,
    ScreencapResult,
    StatusResult,
    WorkerOp,
    recv_frame,
    send_frame,
)

logger = logging.getLogger("maacp.worker.supervisor")

DEFAULT_HEARTBEAT_INTERVAL_S: float = 5.0
DEFAULT_HEARTBEAT_TIMEOUT_S: float = 5.0
DEFAULT_HEARTBEAT_MAX_FAILURES: int = 3
DEFAULT_START_TIMEOUT_S: float = 15.0
DEFAULT_REQUEST_TIMEOUT_S: float = 30.0
DEFAULT_DESTROY_TIMEOUT_S: float = 5.0

# Conservative AF_UNIX path limit (macOS sun_path is 104 bytes, Linux is 108 bytes).
_MAX_UNIX_SOCKET_PATH_BYTES: int = 94


class CrashReason(StrEnum):
    """Classified reason for an unexpected worker termination."""

    PROCESS_EXITED = "process_exited"
    HEARTBEAT_TIMEOUT = "heartbeat_timeout"
    IPC_DISCONNECTED = "ipc_disconnected"


@dataclass(frozen=True, slots=True)
class WorkerCrashInfo:
    """Structured details emitted when a managed worker crashes or hangs."""

    instance_id: str
    reason: CrashReason
    error_code: ErrorCode = ErrorCode.CORE_CRASHED
    exit_code: int | None = None
    message: str = ""
    pid: int | None = None


WorkerEventCallback = Callable[[EventFrame], Any]
WorkerCrashCallback = Callable[[WorkerCrashInfo], Any]


def _prepend_env_path(env: dict[str, str], var_name: str, directory: str) -> None:
    """Prepend `directory` to a path-list environment variable."""
    existing = env.get(var_name, "")
    if not existing:
        env[var_name] = directory
    else:
        env[var_name] = f"{directory}{os.pathsep}{existing}"


def _build_ipc_address(paths: Paths, instance_id: str) -> tuple[str, str, Path | None]:
    """Build `(address, family, unix_socket_path)` for daemon <-> worker IPC.

    On POSIX, prefers `paths.ipc_dir` (inside `Paths.run_dir`), falling back to
    `paths.run_dir` or the system temp directory only if the path would exceed
    the kernel's `sockaddr_un.sun_path` limit.
    """
    rand = secrets.token_hex(6)
    if sys.platform == "win32":
        safe_id = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in instance_id)[:24]
        pipe_name = rf"\\.\pipe\maacp-{os.getpid()}-{safe_id}-{rand}"
        return pipe_name, "AF_PIPE", None

    paths.ipc_dir.mkdir(parents=True, exist_ok=True)
    safe_id = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in instance_id)[:16]
    candidates = [
        paths.ipc_dir / f"w-{safe_id}-{rand}.sock",
        paths.ipc_dir / f"w-{rand}.sock",
        paths.run_dir / f"w-{rand}.sock",
        Path(tempfile.gettempdir()) / f"maacp-{os.getpid()}-{rand}.sock",
        Path("/tmp") / f"maacp-{rand}.sock",
    ]
    chosen = candidates[-1]
    for candidate in candidates:
        if len(str(candidate).encode("utf-8")) <= _MAX_UNIX_SOCKET_PATH_BYTES:
            chosen = candidate
            break

    chosen.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        chosen.unlink()
    return str(chosen), "AF_UNIX", chosen


def _build_worker_env(
    *,
    ipc_address: str,
    authkey_hex: str,
    core_lib_dir: str | Path | None = None,
    backend: str | None = None,
    log_level: str = "INFO",
    base_env: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Assemble child worker environment variables without putting secrets in argv."""
    env: dict[str, str] = dict(os.environ if base_env is None else base_env)
    env[ENV_IPC_ADDRESS] = ipc_address
    env[ENV_IPC_AUTHKEY] = authkey_hex
    env[ENV_WORKER_PPID] = str(os.getpid())
    env[ENV_WORKER_LOG_LEVEL] = log_level

    if core_lib_dir is not None and str(core_lib_dir).strip():
        lib_dir_str = str(Path(core_lib_dir).expanduser().resolve())
        env[ENV_CORE_DIR] = lib_dir_str
        if sys.platform.startswith("linux"):
            _prepend_env_path(env, "LD_LIBRARY_PATH", lib_dir_str)
        elif sys.platform == "darwin":
            _prepend_env_path(env, "DYLD_FALLBACK_LIBRARY_PATH", lib_dir_str)
            _prepend_env_path(env, "DYLD_LIBRARY_PATH", lib_dir_str)
        elif sys.platform == "win32":
            _prepend_env_path(env, "PATH", lib_dir_str)

    if backend is not None and backend.strip():
        env[ENV_CORE_BACKEND] = backend.strip()

    if extra_env:
        env.update({str(k): str(v) for k, v in extra_env.items()})

    return env


def _error_from_response(frame: ResponseFrame) -> MaacpError:
    """Reconstruct a typed `MaacpError` from a failed worker `ResponseFrame`."""
    err = frame.error or {}
    raw_code = str(err.get("code", ErrorCode.INTERNAL.value))
    try:
        code = ErrorCode(raw_code)
    except ValueError:
        code = ErrorCode.INTERNAL
    message = str(err.get("message", "Worker operation failed"))
    raw_details = err.get("details")
    details = dict(raw_details) if isinstance(raw_details, dict) else None
    raw_hint = err.get("hint")
    hint = str(raw_hint) if raw_hint is not None else None
    return MaacpError(code, message, details=details, hint=hint)



def _resolve_real_worker_pid(proc: subprocess.Popen[Any], instance_id: str) -> int:
    """Resolve the actual worker Python PID (unwrapping Windows venvlauncher shims)."""
    if sys.platform != "win32":
        return proc.pid
    try:
        parent = psutil.Process(proc.pid)
        children = parent.children(recursive=True)
    except (psutil.Error, OSError):
        return proc.pid
    if not children:
        return proc.pid

    matched: list[psutil.Process] = []
    for child in children:
        try:
            cmdline = " ".join(child.cmdline())
        except (psutil.Error, OSError):
            continue
        if "maacp.worker.main" in cmdline and instance_id in cmdline:
            return child.pid
        if "maacp.worker.main" in cmdline:
            matched.append(child)
    if matched:
        return matched[0].pid
    if len(children) == 1:
        return children[0].pid
    return proc.pid

class WorkerHandle:
    """Supervises a single MaaCore worker subprocess and its authenticated IPC channel."""

    def __init__(
        self,
        instance_id: str,
        *,
        paths: Paths,
        core_lib_dir: str | Path | None = None,
        backend: str | None = None,
        log_level: str = "INFO",
        extra_env: Mapping[str, str] | None = None,
        job_object: WindowsJobObject | None = None,
        on_event: WorkerEventCallback | None = None,
        on_crash: WorkerCrashCallback | None = None,
        heartbeat_interval_s: float = DEFAULT_HEARTBEAT_INTERVAL_S,
        heartbeat_timeout_s: float = DEFAULT_HEARTBEAT_TIMEOUT_S,
        heartbeat_max_failures: int = DEFAULT_HEARTBEAT_MAX_FAILURES,
        enable_heartbeat: bool = True,
        python_executable: str | None = None,
    ) -> None:
        self._instance_id = instance_id
        self._paths = paths
        self._core_lib_dir = Path(core_lib_dir) if core_lib_dir is not None else None
        self._backend = backend
        self._log_level = log_level
        self._extra_env = dict(extra_env) if extra_env else None
        self._job_object = job_object
        self._on_event = on_event
        self._on_crash = on_crash
        self._heartbeat_interval_s = max(0.05, float(heartbeat_interval_s))
        self._heartbeat_timeout_s = max(0.05, float(heartbeat_timeout_s))
        self._heartbeat_max_failures = max(1, int(heartbeat_max_failures))
        self._enable_heartbeat = enable_heartbeat
        self._python_executable = python_executable or sys.executable

        self._loop: asyncio.AbstractEventLoop | None = None
        self._listener: Listener | None = None
        self._conn: Connection | None = None
        self._proc: subprocess.Popen[Any] | None = None
        self._ipc_address: str | None = None
        self._socket_path: Path | None = None
        self._log_path: Path = paths.worker_log(instance_id)

        self._send_lock = threading.Lock()
        self._next_req_id = 0
        self._pending: dict[int, asyncio.Future[ResponseFrame]] = {}

        self._reader_thread: threading.Thread | None = None
        self._reaper_thread: threading.Thread | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._event_dispatch_task: asyncio.Task[None] | None = None
        self._event_queue: asyncio.Queue[EventFrame | None] | None = None

        self._started = False
        self._closing = False
        self._closed = False
        self._crash_reported = False
        self._crash_info: WorkerCrashInfo | None = None
        self._exit_code: int | None = None
        self._exit_event = threading.Event()
        self._stop_threads = threading.Event()
        self._crash_tasks: set[asyncio.Task[None]] = set()
        self._resolved_pid: int | None = None

    # -- Properties ---------------------------------------------------------

    @property
    def instance_id(self) -> str:
        return self._instance_id

    @property
    def pid(self) -> int | None:
        if self._resolved_pid is not None:
            return self._resolved_pid
        return self._proc.pid if self._proc is not None else None
    @property
    def exit_code(self) -> int | None:
        if self._exit_code is not None:
            return self._exit_code
        if self._proc is not None:
            return self._proc.poll()
        return None

    @property
    def is_alive(self) -> bool:
        return (
            self._started
            and not self._closing
            and not self._closed
            and not self._crash_reported
            and self._proc is not None
            and self._proc.poll() is None
            and self._conn is not None
        )

    @property
    def ipc_address(self) -> str | None:
        return self._ipc_address

    @property
    def socket_path(self) -> Path | None:
        return self._socket_path

    @property
    def log_path(self) -> Path:
        return self._log_path

    @property
    def crash_info(self) -> WorkerCrashInfo | None:
        return self._crash_info

    def set_event_callback(self, callback: WorkerEventCallback | None) -> None:
        self._on_event = callback

    def set_crash_callback(self, callback: WorkerCrashCallback | None) -> None:
        self._on_crash = callback

    # -- Lifecycle: start / shutdown ----------------------------------------

    async def start(self, *, connect_timeout_s: float = DEFAULT_START_TIMEOUT_S) -> None:
        """Bind IPC listener, spawn worker subprocess, and accept IPC connection."""
        if self._started:
            return

        self._loop = asyncio.get_running_loop()
        self._closing = False
        self._closed = False
        self._crash_reported = False
        self._crash_info = None
        self._exit_code = None
        self._exit_event.clear()
        self._stop_threads.clear()

        address, family, socket_path = _build_ipc_address(self._paths, self._instance_id)
        authkey = secrets.token_bytes(32)
        self._ipc_address = address
        self._socket_path = socket_path

        listener = Listener(address, family=ipc_family_for_address(address), authkey=authkey)
        self._listener = listener

        env = _build_worker_env(
            ipc_address=address,
            authkey_hex=authkey.hex(),
            core_lib_dir=self._core_lib_dir,
            backend=self._backend,
            log_level=self._log_level,
            extra_env=self._extra_env,
        )

        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            self._python_executable,
            "-m",
            "maacp.worker.main",
            "--instance",
            self._instance_id,
        ]

        log_fh = self._log_path.open("ab")
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=log_fh,
                stderr=log_fh,
                env=env,
                close_fds=True,
                **subprocess_no_window_kwargs(),
            )
        except Exception as exc:
            log_fh.close()
            self._close_listener()
            self._cleanup_socket_file()
            raise MaacpError(
                ErrorCode.CORE_CRASHED,
                f"Failed to spawn worker process for instance {self._instance_id!r}: {exc}",
                details={"instance_id": self._instance_id, "cmd": cmd},
            ) from exc
        finally:
            # Child process owns duplicated fd; close parent handle immediately.
            with contextlib.suppress(OSError):
                log_fh.close()

        self._proc = proc
        if self._job_object is not None:
            self._job_object.assign_popen(proc)

        # Start reaper immediately so even a startup failure never leaves a zombie.
        self._reaper_thread = threading.Thread(
            target=self._reaper_loop,
            args=(proc,),
            name=f"maacp-worker-reaper-{self._instance_id}",
            daemon=True,
        )
        self._reaper_thread.start()

        try:
            conn = await self._accept_connection(listener, proc, timeout_s=connect_timeout_s)
        except Exception:
            await self.shutdown(graceful=False, wait_timeout_s=2.0)
            raise

        self._conn = conn
        self._close_listener()
        self._resolved_pid = _resolve_real_worker_pid(proc, self._instance_id)
        self._event_queue = asyncio.Queue()
        self._event_dispatch_task = self._loop.create_task(
            self._event_dispatch_loop(),
            name=f"maacp-worker-events-{self._instance_id}",
        )

        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            args=(conn,),
            name=f"maacp-worker-ipc-reader-{self._instance_id}",
            daemon=True,
        )
        self._reader_thread.start()

        self._started = True
        if self._enable_heartbeat:
            self._heartbeat_task = self._loop.create_task(
                self._heartbeat_loop(),
                name=f"maacp-worker-heartbeat-{self._instance_id}",
            )

        logger.info(
            "Worker started for instance %s (pid=%s, family=%s)",
            self._instance_id,
            proc.pid,
            family,
        )

    async def _accept_connection(
        self,
        listener: Listener,
        proc: subprocess.Popen[Any],
        *,
        timeout_s: float,
    ) -> Connection:
        """Accept the worker IPC connection without blocking the asyncio loop."""
        cancel_accept = threading.Event()

        def _accept_blocking() -> Connection:
            # Configure a short accept timeout on POSIX AF_UNIX sockets so we can
            # notice early child death or caller timeout promptly.
            raw_inner = getattr(listener, "_listener", None)
            raw_sock = getattr(raw_inner, "_socket", None)
            if raw_sock is not None and hasattr(raw_sock, "settimeout"):
                raw_sock.settimeout(0.2)

            while not cancel_accept.is_set():
                if proc.poll() is not None:
                    raise MaacpError(
                        ErrorCode.CORE_CRASHED,
                        f"Worker for instance {self._instance_id!r} exited before IPC handshake "
                        f"(exit_code={proc.returncode})",
                        details={
                            "instance_id": self._instance_id,
                            "exit_code": proc.returncode,
                            "log_file": str(self._log_path),
                        },
                    )
                try:
                    return listener.accept()
                except TimeoutError:
                    continue
                except OSError as exc:
                    if cancel_accept.is_set():
                        raise TimeoutError("IPC accept cancelled") from exc
                    raise MaacpError(
                        ErrorCode.CORE_CRASHED,
                        f"IPC accept failed for instance {self._instance_id!r}: {exc}",
                        details={"instance_id": self._instance_id},
                    ) from exc

            raise TimeoutError("IPC accept cancelled")

        try:
            return await asyncio.wait_for(
                asyncio.to_thread(_accept_blocking),
                timeout=timeout_s,
            )
        except TimeoutError as exc:
            cancel_accept.set()
            self._close_listener()
            rc = proc.poll()
            if rc is not None:
                raise MaacpError(
                    ErrorCode.CORE_CRASHED,
                    f"Worker for instance {self._instance_id!r} exited before IPC handshake "
                    f"(exit_code={rc})",
                    details={
                        "instance_id": self._instance_id,
                        "exit_code": rc,
                        "log_file": str(self._log_path),
                    },
                ) from exc
            raise MaacpError(
                ErrorCode.TIMEOUT,
                f"Timed out waiting {timeout_s:.1f}s for worker IPC handshake "
                f"(instance={self._instance_id!r})",
                details={
                    "instance_id": self._instance_id,
                    "timeout_s": timeout_s,
                    "log_file": str(self._log_path),
                },
            ) from exc

    async def shutdown(
        self,
        *,
        graceful: bool = True,
        destroy_timeout_s: float = DEFAULT_DESTROY_TIMEOUT_S,
        wait_timeout_s: float = DEFAULT_DESTROY_TIMEOUT_S,
    ) -> int | None:
        """Stop the worker cleanly (destroy -> close stdin -> reap_popen -> cleanup socket)."""
        if self._closed:
            return self.exit_code

        self._closing = True

        # 1. Cancel heartbeat task first so it cannot interfere with shutdown.
        hb = self._heartbeat_task
        self._heartbeat_task = None
        if hb is not None and not hb.done() and hb is not asyncio.current_task():
            hb.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await hb

        # 2. Send graceful destroy op while IPC reader is still active.
        if (
            graceful
            and self._conn is not None
            and self._proc is not None
            and self._proc.poll() is None
        ):
            with contextlib.suppress(Exception):
                await self._send_request_unlocked(
                    WorkerOp.DESTROY,
                    {},
                    timeout_s=destroy_timeout_s,
                    allow_while_closing=True,
                )

        self._stop_threads.set()

        # 3. Fail any remaining in-flight futures.
        self._fail_pending_requests(
            MaacpError(
                ErrorCode.CORE_CRASHED,
                f"Worker for instance {self._instance_id!r} has been shut down",
                details={"instance_id": self._instance_id},
            )
        )

        # 4. Close IPC connection and listener.
        self._close_connection()
        self._close_listener()

        # 5. Close stdin lifeline pipe (signals EOF if worker is still alive).
        proc = self._proc
        if proc is not None and proc.stdin is not None:
            with contextlib.suppress(OSError):
                proc.stdin.close()

        # 6. Wait -> terminate -> kill -> reap via `reap_popen` (guarantees zero zombies).
        exit_code: int | None = self._exit_code
        if proc is not None:
            if not graceful and proc.poll() is None:
                await asyncio.to_thread(
                    terminate_process_tree,
                    proc.pid,
                    grace_timeout_s=min(1.0, wait_timeout_s),
                )
                if (
                    self._resolved_pid is not None
                    and self._resolved_pid != proc.pid
                    and psutil.pid_exists(self._resolved_pid)
                ):
                    await asyncio.to_thread(
                        terminate_process_tree,
                        self._resolved_pid,
                        grace_timeout_s=0.5,
                    )
                exit_code = await asyncio.to_thread(
                    reap_popen,
                    proc,
                    timeout_s=min(1.0, wait_timeout_s),
                )
            else:
                exit_code = await asyncio.to_thread(
                    reap_popen,
                    proc,
                    timeout_s=wait_timeout_s,
                )
                if (
                    self._resolved_pid is not None
                    and self._resolved_pid != proc.pid
                    and psutil.pid_exists(self._resolved_pid)
                ):
                    await asyncio.to_thread(
                        terminate_process_tree,
                        self._resolved_pid,
                        grace_timeout_s=0.5,
                    )
            if exit_code is not None:
                self._exit_code = exit_code
        # 7. Stop event dispatcher and join helper threads briefly.
        await self._stop_event_dispatcher()
        if self._reader_thread is not None and self._reader_thread.is_alive():
            await asyncio.to_thread(self._reader_thread.join, 1.0)
        if self._reaper_thread is not None and self._reaper_thread.is_alive():
            await asyncio.to_thread(self._reaper_thread.join, 1.0)

        # 8. Remove AF_UNIX socket file if still present.
        self._cleanup_socket_file()
        self._closed = True
        self._started = False
        return self.exit_code

    def _close_connection(self) -> None:
        conn = self._conn
        self._conn = None
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()

    def _close_listener(self) -> None:
        listener = self._listener
        self._listener = None
        if listener is not None:
            with contextlib.suppress(Exception):
                listener.close()

    def _cleanup_socket_file(self) -> None:
        sock_path = self._socket_path
        if sock_path is not None:
            with contextlib.suppress(OSError):
                if sock_path.exists():
                    sock_path.unlink()

    async def _stop_event_dispatcher(self) -> None:
        task = self._event_dispatch_task
        queue = self._event_queue
        self._event_dispatch_task = None
        self._event_queue = None
        if queue is not None:
            with contextlib.suppress(Exception):
                queue.put_nowait(None)
        if task is not None and not task.done() and task is not asyncio.current_task():
            try:
                await asyncio.wait_for(task, timeout=1.0)
            except (TimeoutError, asyncio.CancelledError):
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    # -- Background loops (threads & asyncio tasks) -------------------------

    def _reaper_loop(self, proc: subprocess.Popen[Any]) -> None:
        """Dedicated thread that always reaps `proc` via `Popen.wait()`."""
        try:
            rc = proc.wait()
        except Exception:
            rc = proc.poll()
        self._exit_code = rc
        self._exit_event.set()

        if self._closing or self._closed:
            return

        loop = self._loop
        if loop is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._schedule_crash_handling, CrashReason.PROCESS_EXITED)

    def _reader_loop(self, conn: Connection) -> None:
        """Blocking IPC reader thread routing ResponseFrames and EventFrames to asyncio."""
        while not self._stop_threads.is_set():
            try:
                frame = recv_frame(conn)
            except (EOFError, BrokenPipeError, OSError):
                break
            except ValueError as exc:
                logger.warning(
                    "Ignoring malformed IPC frame from worker %s: %s",
                    self._instance_id,
                    exc,
                )
                continue
            except Exception:
                logger.exception(
                    "Unexpected error reading IPC frame from worker %s",
                    self._instance_id,
                )
                break

            loop = self._loop
            if loop is None or loop.is_closed():
                break

            if isinstance(frame, ResponseFrame):
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(self._deliver_response, frame)
            elif isinstance(frame, EventFrame):
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(self._enqueue_event, frame)
            else:
                logger.warning(
                    "Unexpected frame type from worker %s: %r",
                    self._instance_id,
                    type(frame),
                )

        if self._closing or self._closed or self._stop_threads.is_set():
            return

        # Wait briefly for the process to exit so we can capture the true exit_code
        # (e.g., 139 on crash_after) rather than reporting exit_code=None.
        self._exit_event.wait(timeout=0.5)
        reason = (
            CrashReason.PROCESS_EXITED
            if self._exit_event.is_set()
            else CrashReason.IPC_DISCONNECTED
        )
        loop = self._loop
        if loop is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._schedule_crash_handling, reason)

    def _deliver_response(self, frame: ResponseFrame) -> None:
        fut = self._pending.pop(frame.id, None)
        if fut is not None and not fut.done():
            fut.set_result(frame)

    def _enqueue_event(self, frame: EventFrame) -> None:
        queue = self._event_queue
        if queue is not None:
            queue.put_nowait(frame)

    async def _event_dispatch_loop(self) -> None:
        """Sequentially invoke `on_event` callbacks preserving strict event ordering."""
        queue = self._event_queue
        if queue is None:
            return
        while True:
            frame = await queue.get()
            if frame is None:
                return
            cb = self._on_event
            if cb is None:
                continue
            try:
                res = cb(frame)
                if inspect.isawaitable(res):
                    await res
            except Exception:
                logger.exception(
                    "Error in event callback for instance %s (seq=%d msg=%d)",
                    self._instance_id,
                    frame.seq,
                    frame.msg,
                )

    async def _heartbeat_loop(self) -> None:
        """Periodically ping the worker; force-kill after `heartbeat_max_failures` timeouts."""
        consecutive_failures = 0
        try:
            while not self._closing and not self._closed and not self._crash_reported:
                await asyncio.sleep(self._heartbeat_interval_s)
                if self._closing or self._closed or self._crash_reported:
                    return
                try:
                    await self.ping(timeout_s=self._heartbeat_timeout_s)
                    consecutive_failures = 0
                except MaacpError as exc:
                    if exc.code == ErrorCode.TIMEOUT:
                        consecutive_failures += 1
                        logger.warning(
                            "Worker heartbeat timeout %d/%d for instance %s (pid=%s)",
                            consecutive_failures,
                            self._heartbeat_max_failures,
                            self._instance_id,
                            self.pid,
                        )
                        if consecutive_failures >= self._heartbeat_max_failures:
                            await self._handle_crash(CrashReason.HEARTBEAT_TIMEOUT)
                            return
                    elif exc.code == ErrorCode.CORE_CRASHED:
                        # Transport already broke; crash handling runs via reader/reaper.
                        return
                    else:
                        consecutive_failures += 1
                        if consecutive_failures >= self._heartbeat_max_failures:
                            await self._handle_crash(CrashReason.HEARTBEAT_TIMEOUT)
                            return
        except asyncio.CancelledError:
            return

    def _schedule_crash_handling(self, reason: CrashReason) -> None:
        if self._closing or self._closed or self._crash_reported:
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        task = loop.create_task(
            self._handle_crash(reason),
            name=f"maacp-worker-crash-{self._instance_id}",
        )
        self._crash_tasks.add(task)
        task.add_done_callback(self._crash_tasks.discard)

    async def _handle_crash(self, reason: CrashReason) -> None:
        if self._closing or self._closed or self._crash_reported:
            return
        self._crash_reported = True
        self._stop_threads.set()

        pid = self.pid
        # Cancel heartbeat if crash came from elsewhere.
        hb = self._heartbeat_task
        self._heartbeat_task = None
        if hb is not None and not hb.done() and hb is not asyncio.current_task():
            hb.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await hb

        # On heartbeat timeout or IPC disconnect, ensure hung process is killed and reaped.
        proc = self._proc
        self._close_connection()
        self._close_listener()
        if proc is not None and proc.stdin is not None:
            with contextlib.suppress(OSError):
                proc.stdin.close()

        if proc is not None and proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.terminate()
            rc = await asyncio.to_thread(reap_popen, proc, timeout_s=1.0)
            if rc is not None:
                self._exit_code = rc
        elif proc is not None and self._exit_code is None:
            self._exit_code = proc.poll()

        self._cleanup_socket_file()

        exit_code = self.exit_code
        if reason is CrashReason.HEARTBEAT_TIMEOUT:
            message = (
                f"Worker for instance {self._instance_id!r} unresponsive after "
                f"{self._heartbeat_max_failures} heartbeat timeouts (killed)"
            )
        elif reason is CrashReason.IPC_DISCONNECTED:
            message = (
                f"Worker IPC disconnected unexpectedly for instance {self._instance_id!r} "
                f"(exit_code={exit_code})"
            )
        else:
            message = (
                f"Worker process exited unexpectedly for instance {self._instance_id!r} "
                f"(exit_code={exit_code})"
            )

        info = WorkerCrashInfo(
            instance_id=self._instance_id,
            reason=reason,
            error_code=ErrorCode.CORE_CRASHED,
            exit_code=exit_code,
            message=message,
            pid=pid,
        )
        self._crash_info = info
        self._closed = True
        self._started = False

        crash_err = MaacpError(
            ErrorCode.CORE_CRASHED,
            message,
            details={
                "instance_id": self._instance_id,
                "exit_code": exit_code,
                "reason": reason.value,
                "pid": pid,
            },
        )
        self._fail_pending_requests(crash_err)

        # Drain any events queued prior to crash before signalling crash callback.
        await self._stop_event_dispatcher()

        logger.error("Worker crash detected: %s", message)
        cb = self._on_crash
        if cb is not None:
            try:
                res = cb(info)
                if inspect.isawaitable(res):
                    await res
            except Exception:
                logger.exception(
                    "Error in crash callback for instance %s",
                    self._instance_id,
                )

    def _fail_pending_requests(self, exc: MaacpError) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(exc)

    # -- Request / Response IPC API -----------------------------------------

    async def send_request(
        self,
        op: WorkerOp | str,
        args: dict[str, Any] | None = None,
        *,
        timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
    ) -> ResponseFrame:
        """Send an IPC request frame and await its correlated `ResponseFrame`."""
        return await self._send_request_unlocked(
            op,
            args or {},
            timeout_s=timeout_s,
            allow_while_closing=False,
        )

    async def _send_request_unlocked(
        self,
        op: WorkerOp | str,
        args: dict[str, Any],
        *,
        timeout_s: float,
        allow_while_closing: bool,
    ) -> ResponseFrame:
        worker_op = op if isinstance(op, WorkerOp) else WorkerOp(op)
        conn = self._conn
        if (
            conn is None
            or self._closed
            or self._crash_reported
            or (self._closing and not allow_while_closing)
        ):
            raise MaacpError(
                ErrorCode.CORE_CRASHED,
                f"Worker IPC for instance {self._instance_id!r} is not connected",
                details={
                    "instance_id": self._instance_id,
                    "op": worker_op.value,
                    "exit_code": self.exit_code,
                },
            )

        loop = asyncio.get_running_loop()
        self._next_req_id += 1
        req_id = self._next_req_id
        frame = RequestFrame(id=req_id, op=worker_op, args=dict(args))

        fut: asyncio.Future[ResponseFrame] = loop.create_future()
        self._pending[req_id] = fut

        def _send_blocking() -> None:
            with self._send_lock:
                send_frame(conn, frame)

        try:
            await asyncio.to_thread(_send_blocking)
        except (BrokenPipeError, EOFError, OSError) as exc:
            self._pending.pop(req_id, None)
            if not allow_while_closing:
                self._schedule_crash_handling(CrashReason.IPC_DISCONNECTED)
            raise MaacpError(
                ErrorCode.CORE_CRASHED,
                f"Failed to send {worker_op.value!r} to worker {self._instance_id!r}: {exc}",
                details={
                    "instance_id": self._instance_id,
                    "op": worker_op.value,
                    "exit_code": self.exit_code,
                },
            ) from exc

        try:
            return await asyncio.wait_for(fut, timeout=timeout_s)
        except TimeoutError as exc:
            self._pending.pop(req_id, None)
            raise MaacpError(
                ErrorCode.TIMEOUT,
                f"Worker op {worker_op.value!r} timed out after {timeout_s:.1f}s "
                f"(instance={self._instance_id!r})",
                details={
                    "instance_id": self._instance_id,
                    "op": worker_op.value,
                    "timeout_s": timeout_s,
                },
            ) from exc

    async def call(
        self,
        op: WorkerOp | str,
        args: dict[str, Any] | None = None,
        *,
        timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
    ) -> tuple[dict[str, Any], bytes | None]:
        """Execute a worker op, raising `MaacpError` on failure and returning `(result, blob)`."""
        res = await self.send_request(op, args, timeout_s=timeout_s)
        if not res.ok:
            raise _error_from_response(res)
        return (res.result or {}, res.blob_data)

    # -- Typed convenience wrappers for all 15 WorkerOps --------------------

    async def hello(self, *, timeout_s: float = 10.0) -> HelloResult:
        result, _ = await self.call(WorkerOp.HELLO, {}, timeout_s=timeout_s)
        parsed = HelloResult.from_dict(result)
        if parsed.pid > 0:
            self._resolved_pid = parsed.pid
        return parsed
    async def init(self, args: InitArgs, *, timeout_s: float = 30.0) -> dict[str, Any]:
        result, _ = await self.call(WorkerOp.INIT, args.to_dict(), timeout_s=timeout_s)
        return result

    async def create(self, *, timeout_s: float = 15.0) -> dict[str, Any]:
        result, _ = await self.call(WorkerOp.CREATE, {}, timeout_s=timeout_s)
        return result

    async def set_instance_options(
        self,
        options: Mapping[str, str],
        *,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        result, _ = await self.call(
            WorkerOp.SET_INSTANCE_OPTIONS,
            {"options": {str(k): str(v) for k, v in options.items()}},
            timeout_s=timeout_s,
        )
        return result

    async def connect(
        self,
        args: ConnectArgs,
        *,
        timeout_s: float | None = None,
    ) -> ConnectResult:
        ipc_timeout = timeout_s if timeout_s is not None else max(args.timeout_s + 5.0, 10.0)
        result, _ = await self.call(WorkerOp.CONNECT, args.to_dict(), timeout_s=ipc_timeout)
        return ConnectResult.from_dict(result)

    async def run(
        self,
        task_type: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout_s: float = 30.0,
    ) -> RunResult:
        result, _ = await self.call(
            WorkerOp.RUN,
            {"type": task_type, "params": dict(params or {})},
            timeout_s=timeout_s,
        )
        return RunResult.from_dict(result)

    async def set_params(
        self,
        task_id: int,
        params: Mapping[str, Any],
        *,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        result, _ = await self.call(
            WorkerOp.SET_PARAMS,
            {"task_id": int(task_id), "params": dict(params)},
            timeout_s=timeout_s,
        )
        return result

    async def stop(self, *, timeout_s: float = 15.0) -> dict[str, Any]:
        result, _ = await self.call(WorkerOp.STOP, {}, timeout_s=timeout_s)
        return result

    async def status(self, *, timeout_s: float = 15.0) -> StatusResult:
        result, _ = await self.call(WorkerOp.STATUS, {}, timeout_s=timeout_s)
        return StatusResult.from_dict(result)

    async def screencap(
        self,
        *,
        fresh: bool = True,
        timeout_s: float = 30.0,
    ) -> tuple[ScreencapResult, bytes]:
        result, blob = await self.call(
            WorkerOp.SCREENCAP,
            {"fresh": bool(fresh)},
            timeout_s=timeout_s,
        )
        if blob is None:
            raise MaacpError(
                ErrorCode.INTERNAL,
                f"Worker screencap returned no image blob for instance {self._instance_id!r}",
            )
        return ScreencapResult.from_dict(result), blob

    async def click(self, x: int, y: int, *, timeout_s: float = 15.0) -> dict[str, Any]:
        result, _ = await self.call(
            WorkerOp.CLICK,
            {"x": int(x), "y": int(y)},
            timeout_s=timeout_s,
        )
        return result

    async def back_to_home(self, *, timeout_s: float = 15.0) -> dict[str, Any]:
        result, _ = await self.call(WorkerOp.BACK_TO_HOME, {}, timeout_s=timeout_s)
        return result

    async def log(
        self,
        level: str,
        message: str,
        *,
        timeout_s: float = 10.0,
    ) -> dict[str, Any]:
        result, _ = await self.call(
            WorkerOp.LOG,
            {"level": str(level), "message": str(message)},
            timeout_s=timeout_s,
        )
        return result

    async def destroy(self, *, timeout_s: float = DEFAULT_DESTROY_TIMEOUT_S) -> dict[str, Any]:
        result, _ = await self.call(WorkerOp.DESTROY, {}, timeout_s=timeout_s)
        return result

    async def ping(self, *, timeout_s: float = DEFAULT_HEARTBEAT_TIMEOUT_S) -> dict[str, Any]:
        result, _ = await self.call(WorkerOp.PING, {}, timeout_s=timeout_s)
        return result


class WorkerSupervisor:
    """Manages active `WorkerHandle` instances, shared Windows Job Object, and IPC cleanup."""

    def __init__(
        self,
        paths: Paths,
        *,
        log_level: str = "INFO",
        default_backend: str | None = None,
        heartbeat_interval_s: float = DEFAULT_HEARTBEAT_INTERVAL_S,
        heartbeat_timeout_s: float = DEFAULT_HEARTBEAT_TIMEOUT_S,
        heartbeat_max_failures: int = DEFAULT_HEARTBEAT_MAX_FAILURES,
        start_timeout_s: float = DEFAULT_START_TIMEOUT_S,
        enable_heartbeat: bool = True,
        cleanup_stale_ipc: bool = True,
    ) -> None:
        self._paths = paths
        self._log_level = log_level
        self._default_backend = default_backend
        self._heartbeat_interval_s = heartbeat_interval_s
        self._heartbeat_timeout_s = heartbeat_timeout_s
        self._heartbeat_max_failures = heartbeat_max_failures
        self._start_timeout_s = start_timeout_s
        self._enable_heartbeat = enable_heartbeat

        self._job_object = WindowsJobObject()
        self._handles: dict[str, WorkerHandle] = {}

        if cleanup_stale_ipc:
            self.cleanup_stale_sockets()

    @property
    def paths(self) -> Paths:
        return self._paths

    @property
    def job_object(self) -> WindowsJobObject:
        return self._job_object

    def cleanup_stale_sockets(self) -> int:
        """Remove leftover AF_UNIX `.sock` files under `paths.ipc_dir`."""
        removed = 0
        ipc_dir = self._paths.ipc_dir
        if not ipc_dir.is_dir():
            return 0
        active_paths = {
            h.socket_path.resolve()
            for h in self._handles.values()
            if h.socket_path is not None and h.is_alive
        }
        for entry in ipc_dir.glob("*.sock"):
            with contextlib.suppress(OSError):
                if entry.resolve() in active_paths:
                    continue
                entry.unlink()
                removed += 1
        return removed

    def get(self, instance_id: str) -> WorkerHandle | None:
        return self._handles.get(instance_id)

    def list_handles(self) -> list[WorkerHandle]:
        return list(self._handles.values())

    def unregister(self, instance_id: str, handle: WorkerHandle | None = None) -> None:
        """Remove a tracked worker handle without shutting it down."""
        if handle is None or self._handles.get(instance_id) is handle:
            self._handles.pop(instance_id, None)

    async def spawn(
        self,
        instance_id: str,
        *,
        core_lib_dir: str | Path | None = None,
        backend: str | None = None,
        extra_env: Mapping[str, str] | None = None,
        on_event: WorkerEventCallback | None = None,
        on_crash: WorkerCrashCallback | None = None,
        connect_timeout_s: float | None = None,
        heartbeat_interval_s: float | None = None,
        heartbeat_timeout_s: float | None = None,
        heartbeat_max_failures: int | None = None,
        enable_heartbeat: bool | None = None,
    ) -> WorkerHandle:
        """Spawn and start a new `WorkerHandle` for `instance_id`."""
        existing = self._handles.pop(instance_id, None)
        if existing is not None:
            await existing.shutdown(graceful=False, wait_timeout_s=2.0)

        eff_backend = backend if backend is not None else self._default_backend
        handle = WorkerHandle(
            instance_id,
            paths=self._paths,
            core_lib_dir=core_lib_dir,
            backend=eff_backend,
            log_level=self._log_level,
            extra_env=extra_env,
            job_object=self._job_object,
            on_event=on_event,
            on_crash=on_crash,
            heartbeat_interval_s=(
                self._heartbeat_interval_s
                if heartbeat_interval_s is None
                else heartbeat_interval_s
            ),
            heartbeat_timeout_s=(
                self._heartbeat_timeout_s
                if heartbeat_timeout_s is None
                else heartbeat_timeout_s
            ),
            heartbeat_max_failures=(
                self._heartbeat_max_failures
                if heartbeat_max_failures is None
                else heartbeat_max_failures
            ),
            enable_heartbeat=(
                self._enable_heartbeat if enable_heartbeat is None else enable_heartbeat
            ),
        )
        await handle.start(
            connect_timeout_s=(
                self._start_timeout_s if connect_timeout_s is None else connect_timeout_s
            )
        )
        self._handles[instance_id] = handle
        return handle

    async def stop(
        self,
        instance_id: str,
        *,
        graceful: bool = True,
        destroy_timeout_s: float = DEFAULT_DESTROY_TIMEOUT_S,
        wait_timeout_s: float = DEFAULT_DESTROY_TIMEOUT_S,
    ) -> int | None:
        """Shut down and unregister the worker for `instance_id`."""
        handle = self._handles.pop(instance_id, None)
        if handle is None:
            return None
        return await handle.shutdown(
            graceful=graceful,
            destroy_timeout_s=destroy_timeout_s,
            wait_timeout_s=wait_timeout_s,
        )

    async def shutdown_all(
        self,
        *,
        graceful: bool = True,
        timeout_s: float = 10.0,
    ) -> None:
        """Concurrently shut down all active workers and close the Job Object."""
        handles = list(self._handles.values())
        self._handles.clear()
        if handles:
            per_worker = max(1.0, min(5.0, float(timeout_s)))
            await asyncio.gather(
                *(
                    h.shutdown(
                        graceful=graceful,
                        destroy_timeout_s=per_worker,
                        wait_timeout_s=per_worker,
                    )
                    for h in handles
                ),
                return_exceptions=True,
            )
        self.cleanup_stale_sockets()
        self._job_object.close()


__all__ = [
    "DEFAULT_DESTROY_TIMEOUT_S",
    "DEFAULT_HEARTBEAT_INTERVAL_S",
    "DEFAULT_HEARTBEAT_MAX_FAILURES",
    "DEFAULT_HEARTBEAT_TIMEOUT_S",
    "DEFAULT_START_TIMEOUT_S",
    "CrashReason",
    "WorkerCrashCallback",
    "WorkerCrashInfo",
    "WorkerEventCallback",
    "WorkerHandle",
    "WorkerSupervisor",
]
