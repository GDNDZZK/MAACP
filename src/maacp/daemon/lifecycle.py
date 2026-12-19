# SPDX-License-Identifier: AGPL-3.0-only
"""Daemon lifecycle: locking, state files, PID checks, graceful shutdown, and server runner.

Implements ARCHITECTURE.md §2.2, §2.3, §2.4, §2.7, and §2.10.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import os
import signal
import socket
import sys
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import psutil
from filelock import FileLock
from filelock import Timeout as FileLockTimeout

from maacp._version import __version__
from maacp.config import Settings
from maacp.daemon.client import DaemonControlClient
from maacp.daemon.control import DaemonRuntimeState, mount_control_routes
from maacp.daemon.security import (
    DaemonSecurityMiddleware,
    SecurityConfig,
    generate_token,
    is_loopback_host,
    read_token_file,
    write_token_file,
)
from maacp.daemon.services import Services
from maacp.daemon.winevent import (
    WindowsConsoleCtrlGuard,
    WindowsShutdownEvent,
    make_shutdown_event_name,
)
from maacp.errors import ErrorCode, MaacpError
from maacp.logging_setup import setup_logging
from maacp.paths import Paths
from maacp.util.atomic import atomic_write_json, atomic_write_text
from maacp.util.proc import is_pid_matching

if TYPE_CHECKING:
    import uvicorn
    from fastmcp import FastMCP

logger = logging.getLogger("maacp.daemon.lifecycle")

DAEMON_JSON_SCHEMA: int = 1
CMDLINE_MARKER: str = "maacp daemon run"
PID_CMDLINE_MARKERS: tuple[str, ...] = ("maacp", "daemon run")

AppFactory = Callable[..., tuple["FastMCP", Services]]

def _make_managed_uvicorn_server(config: Any) -> Any:
    """Build a `uvicorn.Server` subclass that leaves OS signal handling to MAACP lifecycle."""
    import uvicorn

    class _ManagedUvicornServer(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self) -> Iterator[None]:
            yield

    return _ManagedUvicornServer(config)

def format_url_host(host: str) -> str:
    """Normalize a bind host into a client-connectable URL host component."""
    cleaned = host.strip()
    if cleaned in {"0.0.0.0", ""}:
        return "127.0.0.1"
    if cleaned in {"::", "[::]"}:
        return "[::1]"
    if ":" in cleaned and not (cleaned.startswith("[") and cleaned.endswith("]")):
        return f"[{cleaned}]"
    return cleaned


def build_daemon_urls(host: str, port: int) -> tuple[str, str]:
    """Build `(mcp_url, control_url)` for a bound host and port."""
    url_host = format_url_host(host)
    base = f"http://{url_host}:{int(port)}"
    return f"{base}/mcp", f"{base}/control"


def build_launch_args(
    *,
    host: str,
    port: int,
    data_dir: Path,
    allow_remote: bool = False,
    log_level: str | None = None,
) -> list[str]:
    """Build canonical CLI arguments passed to `maacp daemon run`."""
    args: list[str] = [
        "--host",
        host,
        "--port",
        str(int(port)),
        "--data-dir",
        str(data_dir),
    ]
    if allow_remote:
        args.append("--allow-remote")
    if log_level:
        args.extend(["--log-level", log_level.upper()])
    return args


@dataclass(frozen=True, slots=True)
class DaemonStateFile:
    """Typed representation of `<MAACP_HOME>/run/daemon.json` (ARCHITECTURE.md §2.3)."""

    pid: int
    create_time: float
    exe: str
    host: str
    port: int
    mcp_url: str
    control_url: str
    token_file: str
    started_at: str
    launch_args: list[str] = field(default_factory=list)
    log_file: str = ""
    version: str = __version__
    cmdline_marker: str = CMDLINE_MARKER
    schema: int = DAEMON_JSON_SCHEMA
    win_shutdown_event: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": self.schema,
            "pid": self.pid,
            "create_time": self.create_time,
            "exe": self.exe,
            "cmdline_marker": self.cmdline_marker,
            "version": self.version,
            "host": self.host,
            "port": self.port,
            "mcp_url": self.mcp_url,
            "control_url": self.control_url,
            "token_file": self.token_file,
            "started_at": self.started_at,
            "launch_args": list(self.launch_args),
            "log_file": self.log_file,
        }
        if self.win_shutdown_event:
            payload["win_shutdown_event"] = self.win_shutdown_event
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DaemonStateFile | None:
        try:
            pid = int(data["pid"])
            create_time = float(data["create_time"])
            port = int(data["port"])
            host = str(data["host"])
            mcp_url = str(data["mcp_url"])
            control_url = str(data["control_url"])
            token_file = str(data["token_file"])
            started_at = str(data["started_at"])
        except (KeyError, TypeError, ValueError):
            return None

        raw_args = data.get("launch_args", [])
        launch_args = [str(a) for a in raw_args] if isinstance(raw_args, list) else []
        win_event = data.get("win_shutdown_event")
        return cls(
            schema=int(data.get("schema", DAEMON_JSON_SCHEMA)),
            pid=pid,
            create_time=create_time,
            exe=str(data.get("exe", "")),
            cmdline_marker=str(data.get("cmdline_marker", CMDLINE_MARKER)),
            version=str(data.get("version", "")),
            host=host,
            port=port,
            mcp_url=mcp_url,
            control_url=control_url,
            token_file=token_file,
            started_at=started_at,
            launch_args=launch_args,
            log_file=str(data.get("log_file", "")),
            win_shutdown_event=str(win_event) if win_event else None,
        )


def read_daemon_state(paths: Paths) -> DaemonStateFile | None:
    """Read and parse `run/daemon.json`, returning `None` if absent or malformed."""
    if not paths.daemon_json.is_file():
        return None
    try:
        raw = json.loads(paths.daemon_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    return DaemonStateFile.from_dict(raw)


def write_daemon_state(paths: Paths, state: DaemonStateFile) -> None:
    """Atomically write `run/daemon.json` and `run/daemon.pid`."""
    atomic_write_json(paths.daemon_json, state.to_dict())
    atomic_write_text(paths.daemon_pid, f"{state.pid}\n")


def acquire_server_lock(paths: Paths) -> FileLock:
    """Acquire non-blocking exclusive lock on `run/server.lock` or raise `DATA_DIR_LOCKED`."""
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(paths.server_lock))
    try:
        lock.acquire(timeout=0)
    except FileLockTimeout as exc:
        raise MaacpError(
            ErrorCode.DATA_DIR_LOCKED,
            f"Data directory is already locked by another MAACP process: {paths.home}",
            details={"data_dir": str(paths.home), "lock_file": str(paths.server_lock)},
            hint=(
                "已有 daemon 或 standalone 实例占用该数据目录；"
                "请复用已有 daemon，停止它，或通过 --data-dir / MAACP_HOME 指定其他目录。"
            ),
        ) from exc
    return lock


def is_server_lock_held(paths: Paths) -> bool:
    """Return True if another process currently holds `run/server.lock`."""
    if not paths.server_lock.exists():
        return False
    lock = FileLock(str(paths.server_lock))
    try:
        lock.acquire(timeout=0)
    except FileLockTimeout:
        return True
    else:
        lock.release()
        return False


def cleanup_ipc_sockets(paths: Paths) -> int:
    """Remove stale `.sock` files inside `run/ipc/`, returning count removed."""
    removed = 0
    if not paths.ipc_dir.is_dir():
        return 0
    for entry in paths.ipc_dir.iterdir():
        if entry.suffix == ".sock" or entry.name.startswith("w-"):
            try:
                entry.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
    return removed


def remove_runtime_files(paths: Paths, *, remove_ipc: bool = True) -> None:
    """Unlink `daemon.json`, `daemon.pid`, `token`, and optionally stale IPC sockets.

    Never deletes `server.lock` itself (ARCHITECTURE.md §2.2).
    """
    for target in (paths.daemon_json, paths.daemon_pid, paths.token_file):
        with contextlib.suppress(OSError):
            target.unlink(missing_ok=True)
    if remove_ipc:
        cleanup_ipc_sockets(paths)


def cleanup_stale_runtime_files(paths: Paths, *, remove_ipc: bool = True) -> bool:
    """Safely remove stale runtime files ONLY after proving `server.lock` is not held.

    Per ARCHITECTURE.md §2.3, acquires `server.lock` non-blockingly before removing
    files so a live daemon's state files are never deleted.
    Returns `True` if lock was acquired and cleanup ran, `False` if lock is held.
    """
    if not paths.run_dir.is_dir():
        return False
    lock = FileLock(str(paths.server_lock))
    try:
        lock.acquire(timeout=0)
    except FileLockTimeout:
        return False
    try:
        remove_runtime_files(paths, remove_ipc=remove_ipc)
        return True
    finally:
        with contextlib.suppress(Exception):
            lock.release()


def is_daemon_process_matching(
    state: DaemonStateFile,
    *,
    cmdline_markers: Sequence[str] = PID_CMDLINE_MARKERS,
) -> bool:
    """Verify `state.pid` is alive and matches `create_time` + cmdline markers.

    Guards against killing unrelated processes after OS PID reuse.
    """
    return is_pid_matching(
        state.pid,
        expected_create_time=state.create_time,
        cmdline_contains=cmdline_markers,
        tolerance_s=1.0,
    )


def resolve_daemon_token(paths: Paths, state: DaemonStateFile | None = None) -> str | None:
    """Read the daemon Bearer token using `state.token_file` or `paths.token_file`."""
    candidates: list[Path] = []
    if state is not None and state.token_file:
        candidates.append(Path(state.token_file))
    candidates.append(paths.token_file)
    for path in candidates:
        token = read_token_file(path)
        if token:
            return token
    return None


def is_daemon_alive(
    paths: Paths,
    *,
    check_http: bool = True,
    http_timeout_s: float = 2.0,
    cleanup_stale: bool = False,
) -> tuple[bool, DaemonStateFile | None]:
    """Determine whether the daemon for `paths` is alive (ARCHITECTURE.md §2.3).

    Checks in order:
    1. `run/daemon.json` exists and parses cleanly
    2. `psutil.pid_exists(pid)` + `create_time` within 1s + cmdline contains `maacp` & `daemon run`
    3. (when `check_http=True`) `GET /control/health` with Bearer token returns `pid == state.pid`

    If any step fails and `cleanup_stale=True`, safely removes stale runtime files
    (only if `server.lock` is not held).
    """
    state = read_daemon_state(paths)
    if state is None:
        if cleanup_stale:
            cleanup_stale_runtime_files(paths)
        return False, None

    if not is_daemon_process_matching(state):
        if cleanup_stale:
            cleanup_stale_runtime_files(paths)
        return False, None

    if check_http:
        token = resolve_daemon_token(paths, state)
        if not token:
            if cleanup_stale:
                cleanup_stale_runtime_files(paths)
            return False, None
        try:
            with DaemonControlClient(state.control_url, token, timeout_s=http_timeout_s) as client:
                health = client.health(timeout_s=http_timeout_s)
        except MaacpError:
            if cleanup_stale:
                cleanup_stale_runtime_files(paths)
            return False, None
        if health.get("pid") != state.pid:
            if cleanup_stale:
                cleanup_stale_runtime_files(paths)
            return False, None

    return True, state


def _socket_family_for_host(host: str) -> int:
    cleaned = host.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    try:
        addr = ipaddress.ip_address(cleaned)
        return socket.AF_INET6 if addr.version == 6 else socket.AF_INET
    except ValueError:
        return socket.AF_INET


def bind_listen_socket(host: str, port: int) -> tuple[socket.socket, int]:
    """Bind a TCP listening socket on `(host, port)` and return `(sock, actual_port)`.

    Raises `MaacpError(ErrorCode.PORT_IN_USE)` if binding fails.
    """
    bind_host = host.strip()
    if bind_host.startswith("[") and bind_host.endswith("]"):
        bind_host = bind_host[1:-1]

    family = _socket_family_for_host(bind_host)
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if os.name == "posix":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((bind_host, int(port)))
        sock.listen(2048)
        sock.setblocking(False)
        actual_port = int(sock.getsockname()[1])
        return sock, actual_port
    except OSError as exc:
        with contextlib.suppress(OSError):
            sock.close()
        raise MaacpError(
            ErrorCode.PORT_IN_USE,
            f"Unable to bind {host}:{port}: {exc}",
            details={"host": host, "port": int(port), "os_error": str(exc)},
            hint=(
                f"端口 {port} 已被占用或无权监听；请释放该端口，或改用 "
                "`maacp daemon start --port 0` 自动选择空闲端口。"
            ),
        ) from exc


async def perform_graceful_shutdown(
    services: Services,
    state: DaemonRuntimeState,
    server: uvicorn.Server | None = None,
    *,
    timeout_s: float | None = None,
) -> None:
    """Execute the daemon graceful shutdown sequence per ARCHITECTURE.md §2.7.

    1. Mark `shutting_down = True` so new MCP calls return `DAEMON_SHUTTING_DOWN`.
    2. Stop all running tasks concurrently (up to `0.5 * T`) and destroy/reap all workers.
    3. Close `PrtsClient` and flush/close SQLite via `services.aclose()`.
    4. Signal uvicorn to stop (`server.should_exit = True`).
    """
    budget = float(
        timeout_s
        if timeout_s is not None
        else (state.shutdown_timeout_s or services.settings.daemon.shutdown_timeout_s)
    )
    budget = max(1.0, budget)

    services.shutting_down = True
    state.shutting_down = True
    state.ready = False

    logger.info("Beginning graceful daemon shutdown (timeout_s=%.1f)", budget)

    inst_mgr = services.instance_manager
    run_mgr = services.run_manager

    if inst_mgr is not None:
        # Ensure active runs are recorded as stopped even if instance_manager has no run_stopper.
        if run_mgr is not None and getattr(inst_mgr, "_run_stopper", None) is None:
            stop_budget = max(1.0, budget * 0.5)
            stop_coros = []
            for info in inst_mgr.list_instances():
                if info.run is not None:
                    stop_coros.append(run_mgr.stop(info.run.run_id, timeout_s=stop_budget))
            if stop_coros:
                await asyncio.gather(*stop_coros, return_exceptions=True)

        try:
            await inst_mgr.shutdown_all(timeout_s=budget)
        except Exception:
            logger.exception("Error while shutting down instances/workers")

    try:
        await services.aclose()
    except Exception:
        logger.exception("Error while closing services")

    if server is not None:
        server.should_exit = True

    logger.info("Graceful daemon shutdown complete")


async def _serve_daemon_async(
    *,
    settings: Settings,
    paths: Paths,
    host: str,
    requested_port: int,
    allow_remote: bool,
    sock: socket.socket,
    actual_port: int,
    token: str,
    launch_args: list[str],
    app_factory: AppFactory,
    install_console_handler: bool,
) -> int:
    import uvicorn
    from starlette.middleware import Middleware

    mcp, services = app_factory(settings, mode="daemon")
    mcp_url, control_url = build_daemon_urls(host, actual_port)

    security_cfg = SecurityConfig(
        token=token,
        bind_host=host,
        port=actual_port,
        allow_remote=allow_remote,
        allowed_hosts=list(settings.daemon.allowed_hosts),
        shutting_down_fn=lambda: services.shutting_down,
    )

    asgi_app = mcp.http_app(
        path="/mcp",
        middleware=[Middleware(DaemonSecurityMiddleware, config=security_cfg)],
        stateless_http=True,
        transport="streamable-http",
    )

    runtime_state = DaemonRuntimeState(
        services=services,
        host=host,
        port=actual_port,
        mcp_url=mcp_url,
        control_url=control_url,
        launch_args=list(launch_args),
        log_file=str(paths.daemon_log),
        shutdown_timeout_s=float(settings.daemon.shutdown_timeout_s),
    )
    loop = asyncio.get_running_loop()
    runtime_state.bind_loop(loop)
    mount_control_routes(asgi_app, runtime_state)

    win_event_name = make_shutdown_event_name(os.getpid()) if sys.platform == "win32" else None
    win_event: WindowsShutdownEvent | None = None
    win_console: WindowsConsoleCtrlGuard | None = None

    if sys.platform == "win32" and win_event_name:
        try:
            win_event = WindowsShutdownEvent(win_event_name)
            win_event.start_watcher(
                lambda: runtime_state.request_shutdown(reason="win_event"),
            )
        except OSError as exc:
            logger.warning("Failed to create Windows shutdown event %s: %s", win_event_name, exc)
            win_event_name = None

        if install_console_handler:
            win_console = WindowsConsoleCtrlGuard(
                lambda ctrl_type: runtime_state.request_shutdown(
                    reason=f"win_console_ctrl_{ctrl_type}"
                )
            )

    proc_create_time = psutil.Process(os.getpid()).create_time()
    state_file = DaemonStateFile(
        pid=os.getpid(),
        create_time=proc_create_time,
        exe=sys.executable,
        host=host,
        port=actual_port,
        mcp_url=mcp_url,
        control_url=control_url,
        token_file=str(paths.token_file),
        started_at=runtime_state.started_at,
        launch_args=list(launch_args),
        log_file=str(paths.daemon_log),
        win_shutdown_event=win_event_name,
    )
    write_daemon_state(paths, state_file)

    uvicorn_cfg = uvicorn.Config(
        app=asgi_app,
        host=host,
        port=actual_port,
        log_config=None,
        access_log=False,
        lifespan="on",
    )
    server = _make_managed_uvicorn_server(uvicorn_cfg)
    # Install POSIX signal handlers (ARCHITECTURE.md §2.7)
    installed_loop_signals: list[int] = []
    prev_sighup: Any = None
    if os.name == "posix":
        if hasattr(signal, "SIGHUP"):
            with contextlib.suppress(OSError, ValueError):
                prev_sighup = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(
                    sig,
                    runtime_state.request_shutdown,
                )
                installed_loop_signals.append(sig)
            except (NotImplementedError, RuntimeError):
                # Fallback if not main thread or unsupported loop
                with contextlib.suppress(OSError, ValueError):
                    signal.signal(
                        sig,
                        lambda _s, _f: runtime_state.request_shutdown(reason="signal"),
                    )

    shutdown_done = False

    async def _watch_readiness() -> None:
        while not server.started and not server.should_exit:
            await asyncio.sleep(0.02)
        if server.started and not runtime_state.shutting_down:
            runtime_state.ready = True
            logger.info(
                "MAACP daemon ready (pid=%d, mcp_url=%s, requested_port=%d, bound_port=%d)",
                runtime_state.pid,
                mcp_url,
                requested_port,
                actual_port,
            )

    async def _watch_shutdown() -> None:
        nonlocal shutdown_done
        assert runtime_state.shutdown_event is not None
        await runtime_state.shutdown_event.wait()
        if not shutdown_done:
            shutdown_done = True
            await perform_graceful_shutdown(
                services,
                runtime_state,
                server,
                timeout_s=runtime_state.shutdown_timeout_s,
            )

    readiness_task = asyncio.create_task(_watch_readiness(), name="maacp-daemon-readiness")
    shutdown_task = asyncio.create_task(_watch_shutdown(), name="maacp-daemon-shutdown")

    try:
        await server.serve(sockets=[sock])
    finally:
        readiness_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await readiness_task

        if not shutdown_done:
            shutdown_done = True
            await perform_graceful_shutdown(
                services,
                runtime_state,
                server,
                timeout_s=runtime_state.shutdown_timeout_s,
            )

        shutdown_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await shutdown_task

        for sig in installed_loop_signals:
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.remove_signal_handler(sig)
        if prev_sighup is not None and hasattr(signal, "SIGHUP"):
            with contextlib.suppress(OSError, ValueError):
                signal.signal(signal.SIGHUP, prev_sighup)

        if win_console is not None:
            win_console.close()
        if win_event is not None:
            win_event.close()

    return 0


def run_daemon(
    settings: Settings,
    *,
    host: str | None = None,
    port: int | None = None,
    allow_remote: bool | None = None,
    log_level: str | None = None,
    launch_args: list[str] | None = None,
    log_to_stderr: bool = False,
    install_console_handler: bool = True,
    app_factory: AppFactory | None = None,
) -> int:
    """Run the MAACP daemon synchronously in the current process (`daemon run` / `--foreground`).

    Follows ARCHITECTURE.md §2.4 startup order:
    lock -> dirs -> logging -> token (0o600) -> bind port -> build app -> write daemon.json
    -> signal handlers -> uvicorn serve -> graceful shutdown -> cleanup -> release lock.
    """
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

    paths = settings.paths
    paths.ensure_base_dirs()

    lock = acquire_server_lock(paths)
    sock: socket.socket | None = None
    try:
        cleanup_ipc_sockets(paths)
        setup_logging(
            paths.daemon_log,
            level=effective_log_level,
            also_stderr=log_to_stderr,
        )

        if not is_loopback_host(effective_host) and effective_allow_remote:
            logger.warning(
                "MAACP daemon binding to non-loopback host %s (--allow-remote enabled); "
                "ensure trusted network and daemon.allowed_hosts are configured",
                effective_host,
            )

        token = generate_token()
        write_token_file(paths.token_file, token)

        sock, actual_port = bind_listen_socket(effective_host, effective_port)

        effective_launch_args = (
            list(launch_args)
            if launch_args is not None
            else build_launch_args(
                host=effective_host,
                port=effective_port,
                data_dir=paths.home,
                allow_remote=effective_allow_remote,
                log_level=effective_log_level,
            )
        )

        if app_factory is None:
            from maacp.daemon.app import build_app

            effective_factory: AppFactory = build_app
        else:
            effective_factory = app_factory

        return asyncio.run(
            _serve_daemon_async(
                settings=settings,
                paths=paths,
                host=effective_host,
                requested_port=effective_port,
                allow_remote=effective_allow_remote,
                sock=sock,
                actual_port=actual_port,
                token=token,
                launch_args=effective_launch_args,
                app_factory=effective_factory,
                install_console_handler=install_console_handler,
            )
        )
    finally:
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.close()
        remove_runtime_files(paths, remove_ipc=True)
        with contextlib.suppress(Exception):
            lock.release()


def mode_for_tests_stub() -> Literal["daemon", "standalone"]:  # pragma: no cover
    return "daemon"


__all__ = [
    "CMDLINE_MARKER",
    "DAEMON_JSON_SCHEMA",
    "PID_CMDLINE_MARKERS",
    "AppFactory",
    "DaemonStateFile",
    "acquire_server_lock",
    "bind_listen_socket",
    "build_daemon_urls",
    "build_launch_args",
    "cleanup_ipc_sockets",
    "cleanup_stale_runtime_files",
    "format_url_host",
    "is_daemon_alive",
    "is_daemon_process_matching",
    "is_server_lock_held",
    "perform_graceful_shutdown",
    "read_daemon_state",
    "remove_runtime_files",
    "resolve_daemon_token",
    "run_daemon",
    "write_daemon_state",
]
