# SPDX-License-Identifier: AGPL-3.0-only
"""Cross-platform daemon spawning, readiness polling, stopping, and restarting.

Implements ARCHITECTURE.md §2.4, §2.5, and §2.6:
- POSIX detached spawn via `start_new_session=True` (`setsid`).
- Windows detached spawn via `CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS |
  CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB` (with automatic fallback without
  `CREATE_BREAKAWAY_FROM_JOB` when nested inside a restricted Job Object).
- Readiness polling against `daemon.json` + `GET /control/health` (`ready: true`).
- Graceful stop via `POST /control/shutdown` -> fallback POSIX `SIGTERM` /
  Windows `SetEvent(win_shutdown_event)` -> optional `--force` process-tree kill.
- Restart preserving `daemon.json.launch_args` merged with explicit CLI overrides.
"""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import psutil

from maacp.config import Settings
from maacp.daemon.client import DaemonControlClient
from maacp.daemon.lifecycle import (
    build_launch_args,
    cleanup_stale_runtime_files,
    is_daemon_alive,
    is_daemon_process_matching,
    is_server_lock_held,
    read_daemon_state,
    resolve_daemon_token,
)
from maacp.daemon.security import is_loopback_host
from maacp.daemon.winevent import signal_named_event
from maacp.errors import ErrorCode, MaacpError
from maacp.paths import Paths

logger = logging.getLogger("maacp.daemon.spawn")

DEFAULT_WAIT_TIMEOUT_S: float = 30.0
POLL_INTERVAL_S: float = 0.15
STARTUP_LOG_TAIL_LINES: int = 40

# Windows process creation flags (numeric values match Win32 API so tests work on POSIX too)
CREATE_NEW_PROCESS_GROUP: int = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
DETACHED_PROCESS: int = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
CREATE_NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
CREATE_BREAKAWAY_FROM_JOB: int = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)


def build_detached_popen_kwargs(
    *, is_windows: bool | None = None, breakaway: bool = True
) -> dict[str, Any]:
    """Return platform-appropriate `subprocess.Popen` detachment kwargs."""
    win = (sys.platform == "win32") if is_windows is None else is_windows
    if win:
        flags = CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS | CREATE_NO_WINDOW
        if breakaway:
            flags |= CREATE_BREAKAWAY_FROM_JOB
        return {"creationflags": flags, "close_fds": True}
    return {"start_new_session": True, "close_fds": True}


def _read_tail_lines(
    path: Path, max_lines: int = STARTUP_LOG_TAIL_LINES, start_offset: int = 0
) -> str:
    if not path.is_file():
        return ""
    try:
        with path.open("rb") as fh:
            if start_offset > 0:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(min(start_offset, size))
            raw = fh.read()
    except OSError:
        return ""
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    return "\n".join(lines[-max_lines:])


def _classify_startup_failure(log_tail: str, exit_code: int | None) -> MaacpError:
    """Inspect child stdout/stderr tail for known domain error codes."""
    if "[PORT_IN_USE]" in log_tail or "PORT_IN_USE" in log_tail:
        return MaacpError(
            ErrorCode.PORT_IN_USE,
            f"Daemon failed to start because the requested port is in use (exit_code={exit_code})",
            details={"exit_code": exit_code, "log_tail": log_tail},
            hint="请改用 `--port 0` 自动选择空闲端口，或指定其他未被占用的端口。",
        )
    if "[DATA_DIR_LOCKED]" in log_tail or "DATA_DIR_LOCKED" in log_tail or exit_code == 4:
        return MaacpError(
            ErrorCode.DATA_DIR_LOCKED,
            f"Daemon failed to start because the data directory is locked (exit_code={exit_code})",
            details={"exit_code": exit_code, "log_tail": log_tail},
            hint="请复用现有 daemon 或通过 --data-dir 指定新的数据目录。",
        )
    if "[SCHEMA_INVALID]" in log_tail or "SCHEMA_INVALID" in log_tail:
        return MaacpError(
            ErrorCode.SCHEMA_INVALID,
            (
                "Daemon failed to start due to invalid configuration/arguments "
                f"(exit_code={exit_code})"
            ),
            details={"exit_code": exit_code, "log_tail": log_tail},
        )
    return MaacpError(
        ErrorCode.DAEMON_UNAVAILABLE,
        f"Daemon process exited prematurely with code {exit_code}",
        details={"exit_code": exit_code, "log_tail": log_tail},
        hint="请查看 logs/daemon.stdout.log 与 logs/daemon.log 获取详细启动错误。",
    )


def _spawn_detached_process(
    cmd: list[str],
    *,
    stdout_log: Path,
    env: dict[str, str] | None = None,
) -> tuple[subprocess.Popen[Any], int]:
    """Spawn a detached daemon subprocess redirecting stdout/stderr to `stdout_log`."""
    stdout_log.parent.mkdir(parents=True, exist_ok=True)
    start_offset = stdout_log.stat().st_size if stdout_log.is_file() else 0

    log_fh = stdout_log.open("ab")
    try:
        kwargs = build_detached_popen_kwargs(breakaway=True)
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=log_fh,
                env=env,
                **kwargs,
            )
        except OSError:
            if sys.platform != "win32":
                raise
            # Retry without CREATE_BREAKAWAY_FROM_JOB on restricted Windows Job Objects
            fallback_kwargs = build_detached_popen_kwargs(breakaway=False)
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=log_fh,
                env=env,
                **fallback_kwargs,
            )
    finally:
        with contextlib.suppress(OSError):
            log_fh.close()

    return proc, start_offset



def _start_reaper_thread(proc: subprocess.Popen[Any]) -> None:
    """Reap a detached daemon subprocess in a background thread to prevent zombies."""

    def _reap() -> None:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            proc.wait()

    threading.Thread(
        target=_reap,
        name=f"maacp-daemon-reaper-{proc.pid}",
        daemon=True,
    ).start()

def parse_launch_args(saved_args: Sequence[str]) -> dict[str, Any]:
    """Parse a saved `launch_args` list from `daemon.json` back into structured options."""
    parsed: dict[str, Any] = {}
    i = 0
    args = list(saved_args)
    while i < len(args):
        tok = args[i]
        if tok == "--host" and i + 1 < len(args):
            parsed["host"] = args[i + 1]
            i += 2
        elif tok == "--port" and i + 1 < len(args):
            with contextlib.suppress(ValueError):
                parsed["port"] = int(args[i + 1])
            i += 2
        elif tok == "--data-dir" and i + 1 < len(args):
            parsed["data_dir"] = Path(args[i + 1])
            i += 2
        elif tok == "--log-level" and i + 1 < len(args):
            parsed["log_level"] = args[i + 1].upper()
            i += 2
        elif tok == "--allow-remote":
            parsed["allow_remote"] = True
            i += 1
        else:
            i += 1
    return parsed


def merge_launch_args(
    saved_args: Sequence[str],
    *,
    host: str | None = None,
    port: int | None = None,
    allow_remote: bool | None = None,
    log_level: str | None = None,
) -> dict[str, Any]:
    """Merge saved `launch_args` with explicit CLI overrides (CLI overrides win)."""
    merged = parse_launch_args(saved_args)
    if host is not None:
        merged["host"] = host
    if port is not None:
        merged["port"] = int(port)
    if allow_remote is not None:
        merged["allow_remote"] = allow_remote
    if log_level is not None:
        merged["log_level"] = log_level.upper()
    return merged


def start_daemon(
    settings: Settings,
    *,
    host: str | None = None,
    port: int | None = None,
    allow_remote: bool | None = None,
    log_level: str | None = None,
    wait_timeout_s: float = DEFAULT_WAIT_TIMEOUT_S,
    replace: bool = False,
    python_executable: str | None = None,
) -> dict[str, Any]:
    """Start the MAACP daemon in background and wait until `/control/health` reports `ready=True`.

    Idempotent when an alive daemon already exists (unless `replace=True`).
    """
    paths = settings.paths
    paths.ensure_base_dirs()

    alive, existing = is_daemon_alive(paths, check_http=True, cleanup_stale=True)
    if alive and existing is not None:
        if replace:
            stop_daemon(paths, timeout_s=settings.daemon.shutdown_timeout_s, force=False)
        else:
            token = resolve_daemon_token(paths, existing)
            if token:
                with DaemonControlClient(existing.control_url, token, timeout_s=5.0) as client:
                    status = client.status()
                status["already_running"] = True
                return status
            return {
                "ok": True,
                "already_running": True,
                "pid": existing.pid,
                "host": existing.host,
                "port": existing.port,
                "mcp_url": existing.mcp_url,
                "control_url": existing.control_url,
                "data_dir": str(paths.home),
                "version": existing.version,
                "started_at": existing.started_at,
                "launch_args": list(existing.launch_args),
            }

    if is_server_lock_held(paths):
        raise MaacpError(
            ErrorCode.DATA_DIR_LOCKED,
            f"Data directory is already locked by another MAACP process: {paths.home}",
            details={"data_dir": str(paths.home), "lock_file": str(paths.server_lock)},
            hint="已有 standalone 或其他 MAACP 进程占用该数据目录，请先关闭它或换用 --data-dir。",
        )

    effective_host = host if host is not None else settings.daemon.host
    effective_port = int(port if port is not None else settings.daemon.port)
    effective_allow_remote = (
        allow_remote if allow_remote is not None else settings.daemon.allow_remote
    )
    effective_log_level = (
        log_level.upper() if log_level is not None else settings.daemon.log_level
    )

    if not is_loopback_host(effective_host) and not effective_allow_remote:
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"Refusing to bind non-loopback host {effective_host!r} without --allow-remote",
            details={"host": effective_host},
            hint="如需监听非回环地址，请显式传入 --allow-remote 并配置 daemon.allowed_hosts。",
        )

    launch_args = build_launch_args(
        host=effective_host,
        port=effective_port,
        data_dir=paths.home,
        allow_remote=effective_allow_remote,
        log_level=effective_log_level,
    )
    exe = python_executable or sys.executable
    cmd = [exe, "-m", "maacp", "daemon", "run", *launch_args]

    proc, start_offset = _spawn_detached_process(cmd, stdout_log=paths.daemon_stdout_log)
    deadline = time.monotonic() + max(1.0, float(wait_timeout_s))

    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            tail = _read_tail_lines(paths.daemon_stdout_log, start_offset=start_offset)
            cleanup_stale_runtime_files(paths)
            raise _classify_startup_failure(tail, rc)

        state = read_daemon_state(paths)
        if state is not None and _pid_matches_spawned(state.pid, proc):
            token = resolve_daemon_token(paths, state)
            if token:
                try:
                    with DaemonControlClient(state.control_url, token, timeout_s=2.0) as client:
                        health = client.health(timeout_s=2.0)
                        if health.get("ready") is True and health.get("pid") == state.pid:
                            status = client.status(timeout_s=3.0)
                            status["already_running"] = False
                            _start_reaper_thread(proc)
                            return status
                except MaacpError:
                    pass

        time.sleep(POLL_INTERVAL_S)

    # Timed out waiting for readiness — terminate spawned process so nothing leaks.
    with contextlib.suppress(Exception):
        _force_kill_process_tree(proc.pid)
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        proc.wait(timeout=2.0)
    cleanup_stale_runtime_files(paths)
    tail = _read_tail_lines(paths.daemon_stdout_log, start_offset=start_offset)
    raise MaacpError(
        ErrorCode.TIMEOUT,
        (
            f"Timed out after {wait_timeout_s:.1f}s waiting for daemon "
            f"(pid={proc.pid}) to become ready"
        ),
        details={"pid": proc.pid, "timeout_s": wait_timeout_s, "log_tail": tail},
        hint="请检查 logs/daemon.stdout.log 与 logs/daemon.log 排查启动阻塞原因。",
    )



def _pid_matches_spawned(candidate_pid: int, proc: subprocess.Popen[Any]) -> bool:
    """Return True if `candidate_pid` is `proc.pid` or its Windows venvlauncher descendant."""
    if candidate_pid == proc.pid:
        return True
    if sys.platform != "win32":
        return False
    try:
        cand = psutil.Process(candidate_pid)
        if cand.ppid() == proc.pid:
            return True
    except (psutil.Error, OSError):
        pass
    try:
        parent = psutil.Process(proc.pid)
        return any(child.pid == candidate_pid for child in parent.children(recursive=True))
    except (psutil.Error, OSError):
        return False

def _force_kill_process_tree(pid: int) -> list[int]:
    """Forcefully kill all descendants first and then the daemon process itself."""
    try:
        parent = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return []

    try:
        children = parent.children(recursive=True)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        children = []

    targets: list[psutil.Process] = [*reversed(children), parent]
    killed_pids: list[int] = []
    for proc in targets:
        try:
            proc.kill()
            killed_pids.append(proc.pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    if targets:
        psutil.wait_procs(targets, timeout=5.0)
    return killed_pids


def _is_process_exited(proc: psutil.Process) -> bool:
    """Return True if `proc` no longer exists or has already exited into a zombie state."""
    try:
        if not proc.is_running():
            return True
        return proc.status() == psutil.STATUS_ZOMBIE
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return True
    except psutil.AccessDenied:
        return False


def _wait_process_exit(proc: psutil.Process, timeout_s: float) -> bool:
    """Wait up to `timeout_s` for `proc` to exit; treats zombie processes as already exited."""
    if _is_process_exited(proc):
        return True
    deadline = time.monotonic() + max(0.1, float(timeout_s))
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _is_process_exited(proc)
        _, alive = psutil.wait_procs([proc], timeout=min(0.1, remaining))
        if not alive or _is_process_exited(proc):
            return True


def stop_daemon(
    paths: Paths,
    *,
    timeout_s: float = 30.0,
    force: bool = False,
) -> dict[str, Any]:
    """Stop the running MAACP daemon per ARCHITECTURE.md §2.5.

    1. Validate `daemon.json` PID + create_time + cmdline (never kills unrelated processes!).
    2. Try `POST /control/shutdown {\"timeout_s\": T}` with Bearer token and wait.
    3. Fallback if HTTP unreachable/alive: POSIX `SIGTERM` / Windows `SetEvent`.
    4. If still alive: kill full process tree when `force=True`, else raise `TIMEOUT`
       (`details.stop_timeout=True` -> CLI exit code 5).
    5. Clean up stale runtime files (`daemon.json`, `daemon.pid`, `token`, IPC sockets).
    """
    state = read_daemon_state(paths)
    if state is None or not is_daemon_process_matching(state):
        cleanup_stale_runtime_files(paths)
        return {
            "ok": True,
            "stopped": False,
            "was_running": False,
            "forced": False,
            "message": "Daemon is not running",
        }

    try:
        proc = psutil.Process(state.pid)
    except psutil.NoSuchProcess:
        cleanup_stale_runtime_files(paths)
        return {
            "ok": True,
            "stopped": False,
            "was_running": False,
            "forced": False,
            "message": "Daemon is not running",
        }

    grace = max(0.5, float(timeout_s))
    http_accepted = False

    # Step 2: HTTP graceful shutdown
    token = resolve_daemon_token(paths, state)
    if token:
        try:
            with DaemonControlClient(state.control_url, token, timeout_s=min(5.0, grace)) as client:
                client.shutdown(timeout_s=grace, http_timeout_s=min(5.0, grace))
            http_accepted = True
        except MaacpError:
            http_accepted = False

    if http_accepted:
        wait_budget = grace + min(5.0, max(1.0, grace * 0.5))
        if _wait_process_exit(proc, wait_budget):
            cleanup_stale_runtime_files(paths)
            return {
                "ok": True,
                "stopped": True,
                "was_running": True,
                "pid": state.pid,
                "forced": False,
                "method": "http",
            }

    # Step 3: OS fallback signal / Windows named event (re-verify PID identity first!)
    if not _is_process_exited(proc) and is_daemon_process_matching(state):
        fallback_wait = min(5.0, max(1.0, grace))
        if sys.platform == "win32":
            if state.win_shutdown_event:
                signal_named_event(state.win_shutdown_event)
        else:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.kill(state.pid, signal.SIGTERM)

        if _wait_process_exit(proc, fallback_wait):
            cleanup_stale_runtime_files(paths)
            return {
                "ok": True,
                "stopped": True,
                "was_running": True,
                "pid": state.pid,
                "forced": False,
                "method": "win_event" if sys.platform == "win32" else "sigterm",
            }

    # Step 4: Still alive -> --force kills entire process tree; otherwise STOP_TIMEOUT (exit 5)
    if not _is_process_exited(proc) and is_daemon_process_matching(state):
        if not force:
            raise MaacpError(
                ErrorCode.TIMEOUT,
                f"Daemon (pid={state.pid}) did not exit within {grace:.1f}s",
                details={"pid": state.pid, "timeout_s": grace, "stop_timeout": True},
                hint="请使用 `maacp daemon stop --force` 强制终止 daemon 及其全部子进程树。",
            )
        killed = _force_kill_process_tree(state.pid)
        cleanup_stale_runtime_files(paths)
        return {
            "ok": True,
            "stopped": True,
            "was_running": True,
            "pid": state.pid,
            "forced": True,
            "killed_pids": killed,
            "method": "force_kill",
        }

    cleanup_stale_runtime_files(paths)
    return {
        "ok": True,
        "stopped": True,
        "was_running": True,
        "pid": state.pid,
        "forced": False,
        "method": "exited",
    }


def restart_daemon(
    settings: Settings,
    *,
    host: str | None = None,
    port: int | None = None,
    allow_remote: bool | None = None,
    log_level: str | None = None,
    timeout_s: float | None = None,
    force: bool = False,
    wait_timeout_s: float = DEFAULT_WAIT_TIMEOUT_S,
    python_executable: str | None = None,
) -> dict[str, Any]:
    """Restart the daemon preserving saved `launch_args` merged with CLI overrides."""
    paths = settings.paths
    existing = read_daemon_state(paths)
    saved_args = existing.launch_args if existing is not None else []
    merged = merge_launch_args(
        saved_args,
        host=host,
        port=port,
        allow_remote=allow_remote,
        log_level=log_level,
    )

    effective_timeout = (
        float(timeout_s) if timeout_s is not None else float(settings.daemon.shutdown_timeout_s)
    )
    stop_daemon(paths, timeout_s=effective_timeout, force=force)

    return start_daemon(
        settings,
        host=merged.get("host"),
        port=merged.get("port"),
        allow_remote=merged.get("allow_remote"),
        log_level=merged.get("log_level"),
        wait_timeout_s=wait_timeout_s,
        replace=False,
        python_executable=python_executable,
    )


__all__ = [
    "CREATE_BREAKAWAY_FROM_JOB",
    "CREATE_NEW_PROCESS_GROUP",
    "CREATE_NO_WINDOW",
    "DEFAULT_WAIT_TIMEOUT_S",
    "DETACHED_PROCESS",
    "POLL_INTERVAL_S",
    "STARTUP_LOG_TAIL_LINES",
    "build_detached_popen_kwargs",
    "merge_launch_args",
    "parse_launch_args",
    "restart_daemon",
    "start_daemon",
    "stop_daemon",
]
