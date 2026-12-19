# SPDX-License-Identifier: AGPL-3.0-only
"""Click CLI command `maacp serve` supporting `auto`, `proxy`, and `standalone` modes.

Implements ARCHITECTURE.md §2.9:
- `auto` (default): proxy to running daemon; if not running and `autostart_daemon=true`
  (and `--no-autostart` not given), auto-start daemon then proxy; otherwise fall back
  to `standalone`.
- `proxy`: strictly proxy to an existing running daemon; fail if unavailable.
- `standalone`: load full MCP App in-process (acquires `run/server.lock`; returns
  `DATA_DIR_LOCKED` / exit code 4 if a daemon or another standalone holds the lock).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import click

from maacp.config import Settings
from maacp.daemon.lifecycle import (
    AppFactory,
    acquire_server_lock,
    cleanup_ipc_sockets,
    is_daemon_alive,
)
from maacp.daemon.services import Services
from maacp.daemon.spawn import start_daemon
from maacp.errors import CliExitCode, ErrorCode, MaacpError
from maacp.logging_setup import setup_logging

if TYPE_CHECKING:
    from fastmcp import FastMCP

logger = logging.getLogger("maacp.cli.serve")

ServeModeChoice = Literal["auto", "proxy", "standalone"]


def _emit_serve_error(exc: MaacpError) -> None:
    click.echo(f"Error [{exc.code.value}]: {exc.message}", err=True)
    if exc.hint:
        click.echo(f"Hint: {exc.hint}", err=True)


def _exit_code_for_serve_error(exc: MaacpError) -> int:
    if exc.code == ErrorCode.DATA_DIR_LOCKED:
        return int(CliExitCode.DATA_DIR_LOCKED)
    if exc.code == ErrorCode.DAEMON_UNAVAILABLE:
        return int(CliExitCode.DAEMON_NOT_RUNNING)
    if exc.code == ErrorCode.SCHEMA_INVALID:
        return int(CliExitCode.USAGE)
    return int(CliExitCode.ERROR)


async def _run_standalone_async(
    mcp: FastMCP,
    services: Services,
    shutdown_timeout_s: float,
) -> None:
    """Serve FastMCP over stdio and execute graceful shutdown when stdin closes or signaled."""
    loop = asyncio.get_running_loop()
    stdio_task = asyncio.create_task(
        mcp.run_stdio_async(show_banner=False),
        name="maacp-standalone-stdio",
    )

    installed_signals: list[int] = []
    if os.name == "posix":
        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, stdio_task.cancel)
                installed_signals.append(sig)

    try:
        await stdio_task
    except asyncio.CancelledError:
        pass
    finally:
        for sig in installed_signals:
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.remove_signal_handler(sig)

        services.shutting_down = True
        if services.instance_manager is not None:
            with contextlib.suppress(Exception):
                await services.instance_manager.shutdown_all(timeout_s=shutdown_timeout_s)
        with contextlib.suppress(Exception):
            await services.aclose()


def run_standalone(
    settings: Settings,
    *,
    app_factory: AppFactory | None = None,
) -> int:
    """Run full MAACP MCP server in-process over stdio holding `run/server.lock`."""
    from maacp.daemon.app import build_app

    factory = app_factory or build_app
    paths = settings.paths
    paths.ensure_base_dirs()
    lock = acquire_server_lock(paths)
    try:
        cleanup_ipc_sockets(paths)
        # Log exclusively to file so stdout remains strictly reserved for MCP JSON-RPC frames.
        setup_logging(
            paths.daemon_log,
            level=settings.daemon.log_level,
            also_stderr=False,
        )
        mcp, services = factory(settings, mode="standalone")
        asyncio.run(
            _run_standalone_async(
                mcp,
                services,
                shutdown_timeout_s=float(settings.daemon.shutdown_timeout_s),
            )
        )
        return 0
    finally:
        with contextlib.suppress(Exception):
            lock.release()


def run_proxy(
    settings: Settings,
    *,
    autostart: bool,
    host: str | None = None,
    port: int | None = None,
) -> int:
    """Run stdio proxy forwarding MCP sessions to the running daemon."""
    from maacp.daemon.proxy import create_daemon_proxy

    proxy = create_daemon_proxy(
        settings,
        autostart=autostart,
        host_override=host,
        port_override=port,
    )
    proxy.run(transport="stdio", show_banner=False)
    return 0

def resolve_serve_mode(
    settings: Settings,
    *,
    mode: str | None,
    standalone: bool,
) -> ServeModeChoice:
    """Validate and resolve the effective serve mode."""
    if standalone and mode is not None and mode.lower() != "standalone":
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"--standalone cannot be combined with --mode {mode}",
        )
    if standalone:
        return "standalone"
    effective = (mode or settings.serve.mode).lower()
    if effective not in {"auto", "proxy", "standalone"}:
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"Unsupported serve mode: {effective!r}",
            details={"mode": effective, "allowed": ["auto", "proxy", "standalone"]},
        )
    return effective  # type: ignore[return-value]


def execute_serve(
    settings: Settings,
    *,
    mode: ServeModeChoice,
    no_autostart: bool = False,
    host: str | None = None,
    port: int | None = None,
    app_factory: AppFactory | None = None,
    start_daemon_fn: Any = start_daemon,
    run_proxy_fn: Any = run_proxy,
    run_standalone_fn: Any = run_standalone,
) -> int:
    paths = settings.paths
    paths.ensure_base_dirs()

    if mode == "standalone":
        return int(run_standalone_fn(settings, app_factory=app_factory))

    alive, _state = is_daemon_alive(paths, check_http=True, cleanup_stale=True)

    if mode == "proxy":
        if not alive:
            raise MaacpError(
                ErrorCode.DAEMON_UNAVAILABLE,
                "MAACP daemon is not running and --mode proxy forbids auto-starting",
                details={"data_dir": str(paths.home), "mode": "proxy"},
                hint="请先运行 `maacp daemon start`，或改用 `maacp serve --mode auto`。",
            )
        return int(run_proxy_fn(settings, autostart=False, host=host, port=port))

    # mode == "auto"
    autostart_enabled = bool(settings.serve.autostart_daemon) and (not no_autostart)
    if alive:
        return int(run_proxy_fn(settings, autostart=autostart_enabled, host=host, port=port))

    if autostart_enabled:
        start_daemon_fn(settings, host=host, port=port)
        return int(run_proxy_fn(settings, autostart=True, host=host, port=port))

    # autostart disabled and no running daemon -> fall back to standalone (ARCHITECTURE §2.9)
    return int(run_standalone_fn(settings, app_factory=app_factory))


@click.command(name="serve")
@click.option(
    "--mode",
    type=click.Choice(["auto", "proxy", "standalone"], case_sensitive=False),
    default=None,
    help="Serve mode: auto (default), proxy, or standalone.",
)
@click.option(
    "--standalone",
    is_flag=True,
    default=False,
    help="Shorthand for `--mode standalone` (run full MCP server in-process).",
)
@click.option(
    "--no-autostart",
    is_flag=True,
    default=False,
    help="Disable auto-starting daemon in `auto` mode (falls back to standalone).",
)
@click.option(
    "--host",
    type=str,
    default=None,
    help="Host to use if auto-starting daemon.",
)
@click.option(
    "--port",
    type=int,
    default=None,
    help="Port to use if auto-starting daemon (0 = ephemeral).",
)
@click.option(
    "--data-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Override MAACP_HOME data directory.",
)
def serve_command(
    mode: str | None,
    standalone: bool,
    no_autostart: bool,
    host: str | None,
    port: int | None,
    data_dir: Path | None,
) -> None:
    """Serve MAACP over stdio for MCP clients (Claude Desktop, Cursor, Codex, etc.)."""
    try:
        settings = Settings.load(data_dir=data_dir)
        effective_mode = resolve_serve_mode(settings, mode=mode, standalone=standalone)
        rc = execute_serve(
            settings,
            mode=effective_mode,
            no_autostart=no_autostart,
            host=host,
            port=port,
        )
        if rc != 0:
            raise SystemExit(rc)
    except MaacpError as exc:
        _emit_serve_error(exc)
        raise SystemExit(_exit_code_for_serve_error(exc)) from exc


serve = serve_command

__all__ = [
    "ServeModeChoice",
    "execute_serve",
    "resolve_serve_mode",
    "run_proxy",
    "run_standalone",
    "serve",
    "serve_command",
]
