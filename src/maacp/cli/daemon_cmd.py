# SPDX-License-Identifier: AGPL-3.0-only
"""Click CLI commands under `maacp daemon` (`start/stop/restart/status/logs/run`).

Implements ARCHITECTURE.md §2.4–§2.7 and §10.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import click

from maacp.config import Settings
from maacp.daemon.client import DaemonControlClient
from maacp.daemon.lifecycle import (
    is_daemon_alive,
    resolve_daemon_token,
    run_daemon,
)
from maacp.daemon.spawn import (
    DEFAULT_WAIT_TIMEOUT_S,
    restart_daemon,
    start_daemon,
    stop_daemon,
)
from maacp.errors import CliExitCode, ErrorCode, MaacpError

LOG_LEVEL_CHOICES = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
_LEVEL_RANK: dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "WARN": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


def exit_code_for_error(exc: MaacpError) -> int:
    """Map a `MaacpError` to the canonical `CliExitCode` (ARCHITECTURE.md §10)."""
    if exc.code == ErrorCode.DATA_DIR_LOCKED:
        return int(CliExitCode.DATA_DIR_LOCKED)
    if exc.code == ErrorCode.TIMEOUT and exc.details and exc.details.get("stop_timeout"):
        return int(CliExitCode.STOP_TIMEOUT)
    if exc.code == ErrorCode.CORE_NOT_INSTALLED:
        return int(CliExitCode.CORE_NOT_INSTALLED)
    if exc.code == ErrorCode.SCHEMA_INVALID:
        return int(CliExitCode.USAGE)
    if exc.code in (
        ErrorCode.NETWORK_ERROR,
        ErrorCode.UPSTREAM_ERROR,
        ErrorCode.UPSTREAM_NOT_FOUND,
        ErrorCode.UPSTREAM_BAD_REQUEST,
    ):
        return int(CliExitCode.NETWORK_OR_UPSTREAM)
    return int(CliExitCode.ERROR)


def _emit_error(exc: MaacpError, *, as_json: bool) -> None:
    if as_json:
        click.echo(json.dumps(exc.to_envelope(), ensure_ascii=False, indent=2), err=True)
    else:
        click.echo(f"Error [{exc.code.value}]: {exc.message}", err=True)
        if exc.details and exc.details.get("log_tail"):
            click.echo("--- daemon stdout/stderr tail ---", err=True)
            click.echo(str(exc.details["log_tail"]), err=True)
        if exc.hint:
            click.echo(f"Hint: {exc.hint}", err=True)


def _format_uptime(seconds: float) -> str:
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours or parts:
        parts.append(f"{hours}h")
    if mins or parts:
        parts.append(f"{mins}m")
    parts.append(f"{secs}s")
    return " ".join(parts)


def format_status_human(
    status: dict[str, Any],
    *,
    show_token: bool = False,
    token: str | None = None,
) -> str:
    """Format `/control/status` payload into a concise human-readable report."""
    lines: list[str] = []
    already = status.get("already_running")
    header = "MAACP daemon is running"
    if already is True:
        header = "MAACP daemon is already running"
    lines.append(f"{header} (pid={status.get('pid')})")
    lines.append(f"  Version    : {status.get('version')}")
    if status.get("uptime_s") is not None:
        lines.append(f"  Uptime     : {_format_uptime(float(status['uptime_s']))}")
    lines.append(f"  Listen     : {status.get('host')}:{status.get('port')}")
    lines.append(f"  MCP URL    : {status.get('mcp_url')}")
    lines.append(f"  Data Dir   : {status.get('data_dir')}")

    core = status.get("core") or {}
    core_ver = core.get("version") or "<not installed>"
    core_path = core.get("path") or "-"
    lines.append(f"  Core       : {core_ver} ({core_path})")

    res = status.get("resource") or {}
    res_sha = str(res.get("sha") or "")[:12] or "<none>"
    res_upd = res.get("last_updated") or "-"
    lines.append(f"  Resource   : {res_sha} (last_updated={res_upd})")

    act = status.get("activity") or {}
    act_upd = act.get("updated_at") or "<none>"
    lines.append(f"  Activity   : updated_at={act_upd}")

    instances = status.get("instances") or []
    lines.append(f"  Instances  : {len(instances)}")
    for inst in instances:
        inst_id = inst.get("instance_id")
        st = inst.get("state")
        addr = inst.get("address")
        uuid = inst.get("uuid") or "-"
        worker_pid = (inst.get("worker") or {}).get("pid")
        run = inst.get("run") or {}
        run_desc = (
            f" run={run.get('run_id')}({run.get('type')})" if run.get("run_id") else ""
        )
        lines.append(
            f"    - {inst_id}: state={st} addr={addr} worker_pid={worker_pid} uuid={uuid}{run_desc}"
        )

    if show_token and token:
        lines.append("")
        lines.append(f"  Token      : {token}")
        mcp_snippet = {
            "mcpServers": {
                "maacp": {
                    "url": status.get("mcp_url"),
                    "headers": {"Authorization": f"Bearer {token}"},
                }
            }
        }
        lines.append("  HTTP MCP Client Config:")
        for cfg_line in json.dumps(mcp_snippet, ensure_ascii=False, indent=2).splitlines():
            lines.append(f"    {cfg_line}")

    return "\n".join(lines)


def _line_matches_level(line: str, min_rank: int | None) -> bool:
    if min_rank is None:
        return True
    stripped = line.strip()
    if not stripped:
        return False
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict) and "level" in parsed:
                lvl = str(parsed["level"]).upper()
                return _LEVEL_RANK.get(lvl, logging.INFO) >= min_rank
        except json.JSONDecodeError:
            pass
    upper = stripped.upper()
    for name, rank in _LEVEL_RANK.items():
        if f"[{name}]" in upper or f" {name} " in upper or upper.startswith(f"{name} "):
            return rank >= min_rank
    return True


def tail_log_lines(
    path: Path,
    *,
    tail: int = 200,
    level: str | None = None,
) -> tuple[list[str], int, tuple[int, int] | None]:
    """Read up to the last `tail` lines from `path`, returning `(lines, byte_offset, file_id)`."""
    min_rank = _LEVEL_RANK.get(level.upper()) if level else None
    if not path.is_file():
        return [], 0, None
    try:
        st = path.stat()
        file_id = (st.st_dev, st.st_ino)
        raw = path.read_bytes()
    except OSError:
        return [], 0, None

    text = raw.decode("utf-8", errors="replace")
    all_lines = text.splitlines()
    filtered = [ln for ln in all_lines if _line_matches_level(ln, min_rank)]
    selected = filtered[-tail:] if tail > 0 else []
    return selected, len(raw), file_id


def follow_log_file(
    path: Path,
    *,
    tail: int = 200,
    level: str | None = None,
    poll_interval_s: float = 0.25,
    output_fn: Callable[[str], None] = click.echo,
    stop_event: threading.Event | None = None,
) -> None:
    """Tail and follow a log file across platforms without holding an open file handle.

    Tracks only `(file_id, byte_offset)` between polls and opens/seeks/reads/closes
    briefly on each update so Windows log rotation (`os.rename`) never fails with
    `PermissionError: [WinError 32]`.
    """
    min_rank = _LEVEL_RANK.get(level.upper()) if level else None
    initial_lines, offset, file_id = tail_log_lines(path, tail=tail, level=level)
    for ln in initial_lines:
        output_fn(ln)

    pending = b""
    interval = max(0.02, float(poll_interval_s))

    def _flush_pending() -> None:
        nonlocal pending
        if not pending:
            return
        trailing = pending.decode("utf-8", errors="replace").rstrip("\r")
        pending = b""
        if _line_matches_level(trailing, min_rank):
            output_fn(trailing)

    def _poll_once() -> None:
        nonlocal offset, file_id, pending
        try:
            st = path.stat()
        except FileNotFoundError:
            _flush_pending()
            file_id = None
            offset = 0
            return
        except OSError:
            return

        new_id = (st.st_dev, st.st_ino)
        rotated = file_id is not None and new_id != file_id
        truncated = st.st_size < offset

        if rotated or truncated:
            _flush_pending()
            offset = 0
            file_id = new_id
        elif file_id is None:
            file_id = new_id
            offset = 0

        if st.st_size <= offset:
            return

        try:
            with path.open("rb") as fh:
                fst = os.fstat(fh.fileno())
                opened_id = (fst.st_dev, fst.st_ino)
                if file_id is not None and opened_id != file_id:
                    _flush_pending()
                    offset = 0
                    file_id = opened_id
                elif fst.st_size < offset:
                    _flush_pending()
                    offset = 0
                fh.seek(offset)
                chunk = fh.read()
                offset = fh.tell()
        except OSError:
            return

        if not chunk:
            return

        pending += chunk
        while b"\n" in pending:
            raw_line, pending = pending.split(b"\n", 1)
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r")
            if _line_matches_level(line, min_rank):
                output_fn(line)

    try:
        while stop_event is None or not stop_event.is_set():
            _poll_once()
            if stop_event is not None:
                if stop_event.wait(timeout=interval):
                    break
            else:
                time.sleep(interval)
    except KeyboardInterrupt:
        return


@click.group(name="daemon")
def daemon_group() -> None:
    """Manage the persistent MAACP background daemon."""


@daemon_group.command(name="start")
@click.option("--host", type=str, default=None, help="Bind host (default from config: 127.0.0.1).")
@click.option(
    "--port",
    type=int,
    default=None,
    help="Bind port (default from config: 52790; pass 0 for ephemeral free port).",
)
@click.option(
    "--allow-remote/--no-allow-remote",
    default=None,
    help="Allow binding a non-loopback address (use with daemon.allowed_hosts).",
)
@click.option(
    "--foreground",
    is_flag=True,
    default=False,
    help="Run daemon in the foreground instead of detaching.",
)
@click.option(
    "--replace",
    is_flag=True,
    default=False,
    help="If a daemon is already running, stop it first and start a fresh one.",
)
@click.option(
    "--wait-timeout",
    type=float,
    default=DEFAULT_WAIT_TIMEOUT_S,
    show_default=True,
    help="Seconds to wait for the background daemon to become ready.",
)
@click.option(
    "--log-level",
    type=click.Choice(LOG_LEVEL_CHOICES, case_sensitive=False),
    default=None,
    help="Override daemon log level.",
)
@click.option(
    "--data-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Override MAACP_HOME data directory.",
)
@click.option(
    "--json",
    "json_output",
    is_flag=True,
    default=False,
    help="Emit machine-readable JSON output.",
)
def daemon_start_cmd(
    host: str | None,
    port: int | None,
    allow_remote: bool | None,
    foreground: bool,
    replace: bool,
    wait_timeout: float,
    log_level: str | None,
    data_dir: Path | None,
    json_output: bool,
) -> None:
    """Start the MAACP daemon (idempotent unless `--replace` is passed)."""
    try:
        settings = Settings.load(data_dir=data_dir)
        if foreground:
            rc = run_daemon(
                settings,
                host=host,
                port=port,
                allow_remote=allow_remote,
                log_level=log_level,
                log_to_stderr=True,
                install_console_handler=True,
            )
            raise SystemExit(rc)

        status = start_daemon(
            settings,
            host=host,
            port=port,
            allow_remote=allow_remote,
            log_level=log_level,
            wait_timeout_s=wait_timeout,
            replace=replace,
        )
    except MaacpError as exc:
        _emit_error(exc, as_json=json_output)
        raise SystemExit(exit_code_for_error(exc)) from exc

    if json_output:
        click.echo(json.dumps(status, ensure_ascii=False, indent=2))
    else:
        click.echo(format_status_human(status))


@daemon_group.command(name="stop")
@click.option(
    "--timeout",
    type=float,
    default=None,
    help="Graceful shutdown timeout in seconds (default from config: 30).",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Force-kill daemon and entire worker process tree if graceful shutdown times out.",
)
@click.option(
    "--data-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Override MAACP_HOME data directory.",
)
@click.option(
    "--json",
    "json_output",
    is_flag=True,
    default=False,
    help="Emit machine-readable JSON output.",
)
def daemon_stop_cmd(
    timeout: float | None,
    force: bool,
    data_dir: Path | None,
    json_output: bool,
) -> None:
    """Gracefully stop the running MAACP daemon."""
    try:
        settings = Settings.load(data_dir=data_dir)
        effective_timeout = (
            float(timeout) if timeout is not None else float(settings.daemon.shutdown_timeout_s)
        )
        result = stop_daemon(settings.paths, timeout_s=effective_timeout, force=force)
    except MaacpError as exc:
        _emit_error(exc, as_json=json_output)
        raise SystemExit(exit_code_for_error(exc)) from exc

    if json_output:
        click.echo(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        if not result.get("was_running"):
            click.echo("MAACP daemon is not running.")
        elif result.get("forced"):
            click.echo(f"MAACP daemon (pid={result.get('pid')}) force-killed.")
        else:
            click.echo(f"MAACP daemon (pid={result.get('pid')}) stopped.")


@daemon_group.command(name="restart")
@click.option("--host", type=str, default=None, help="Override bind host.")
@click.option("--port", type=int, default=None, help="Override bind port (0 = ephemeral).")
@click.option(
    "--allow-remote/--no-allow-remote",
    default=None,
    help="Override allow-remote flag.",
)
@click.option(
    "--log-level",
    type=click.Choice(LOG_LEVEL_CHOICES, case_sensitive=False),
    default=None,
    help="Override daemon log level.",
)
@click.option(
    "--timeout",
    type=float,
    default=None,
    help="Graceful shutdown timeout in seconds before starting new daemon.",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Force-kill if graceful stop times out.",
)
@click.option(
    "--wait-timeout",
    type=float,
    default=DEFAULT_WAIT_TIMEOUT_S,
    show_default=True,
    help="Seconds to wait for the restarted daemon to become ready.",
)
@click.option(
    "--data-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Override MAACP_HOME data directory.",
)
@click.option(
    "--json",
    "json_output",
    is_flag=True,
    default=False,
    help="Emit machine-readable JSON output.",
)
def daemon_restart_cmd(
    host: str | None,
    port: int | None,
    allow_remote: bool | None,
    log_level: str | None,
    timeout: float | None,
    force: bool,
    wait_timeout: float,
    data_dir: Path | None,
    json_output: bool,
) -> None:
    """Restart the MAACP daemon preserving previous `launch_args` unless overridden."""
    try:
        settings = Settings.load(data_dir=data_dir)
        status = restart_daemon(
            settings,
            host=host,
            port=port,
            allow_remote=allow_remote,
            log_level=log_level,
            timeout_s=timeout,
            force=force,
            wait_timeout_s=wait_timeout,
        )
    except MaacpError as exc:
        _emit_error(exc, as_json=json_output)
        raise SystemExit(exit_code_for_error(exc)) from exc

    if json_output:
        click.echo(json.dumps(status, ensure_ascii=False, indent=2))
    else:
        click.echo(format_status_human(status))


@daemon_group.command(name="status")
@click.option(
    "--data-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Override MAACP_HOME data directory.",
)
@click.option(
    "--json",
    "json_output",
    is_flag=True,
    default=False,
    help="Emit machine-readable JSON output.",
)
@click.option(
    "--show-token",
    is_flag=True,
    default=False,
    help="Display Bearer token and ready-to-paste HTTP MCP client configuration.",
)
def daemon_status_cmd(
    data_dir: Path | None,
    json_output: bool,
    show_token: bool,
) -> None:
    """Show MAACP daemon runtime status, versions, and active instances."""
    try:
        settings = Settings.load(data_dir=data_dir)
        paths = settings.paths
        alive, state = is_daemon_alive(paths, check_http=True, cleanup_stale=True)
        if not alive or state is None:
            if json_output:
                click.echo(
                    json.dumps(
                        {
                            "ok": False,
                            "running": False,
                            "data_dir": str(paths.home),
                            "message": "MAACP daemon is not running",
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                click.echo("MAACP daemon is not running.")
            raise SystemExit(int(CliExitCode.DAEMON_NOT_RUNNING))

        token = resolve_daemon_token(paths, state)
        if not token:
            raise MaacpError(
                ErrorCode.AUTH_FAILED,
                "Daemon token file is missing or unreadable",
                details={"token_file": state.token_file},
            )
        with DaemonControlClient(state.control_url, token, timeout_s=5.0) as client:
            status = client.status()
    except MaacpError as exc:
        _emit_error(exc, as_json=json_output)
        raise SystemExit(exit_code_for_error(exc)) from exc

    status["running"] = True
    if show_token:
        status["token"] = token
        status["http_mcp_config"] = {
            "mcpServers": {
                "maacp": {
                    "url": status.get("mcp_url"),
                    "headers": {"Authorization": f"Bearer {token}"},
                }
            }
        }

    if json_output:
        click.echo(json.dumps(status, ensure_ascii=False, indent=2))
    else:
        click.echo(format_status_human(status, show_token=show_token, token=token))


@daemon_group.command(name="logs")
@click.option(
    "--tail",
    type=int,
    default=200,
    show_default=True,
    help="Number of trailing lines to show.",
)
@click.option(
    "--follow",
    "-f",
    is_flag=True,
    default=False,
    help="Continuously follow log output (survives rotation).",
)
@click.option(
    "--worker",
    "worker_id",
    type=str,
    default=None,
    help="Read `logs/worker-<instance_id>.log` instead of `daemon.log`.",
)
@click.option(
    "--core",
    "core_id",
    type=str,
    default=None,
    help="Read MaaCore `core-user/<instance_id>/debug/asst.log`.",
)
@click.option(
    "--level",
    type=click.Choice(LOG_LEVEL_CHOICES, case_sensitive=False),
    default=None,
    help="Minimum log level filter.",
)
@click.option(
    "--data-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Override MAACP_HOME data directory.",
)
def daemon_logs_cmd(
    tail: int,
    follow: bool,
    worker_id: str | None,
    core_id: str | None,
    level: str | None,
    data_dir: Path | None,
) -> None:
    """View or follow MAACP daemon, worker, or MaaCore logs."""
    if worker_id and core_id:
        err = MaacpError(
            ErrorCode.SCHEMA_INVALID,
            "--worker and --core are mutually exclusive",
        )
        _emit_error(err, as_json=False)
        raise SystemExit(int(CliExitCode.USAGE))

    if tail < 0:
        err = MaacpError(ErrorCode.SCHEMA_INVALID, "--tail must be >= 0")
        _emit_error(err, as_json=False)
        raise SystemExit(int(CliExitCode.USAGE))

    try:
        settings = Settings.load(data_dir=data_dir)
    except MaacpError as exc:
        _emit_error(exc, as_json=False)
        raise SystemExit(exit_code_for_error(exc)) from exc

    paths = settings.paths
    if worker_id:
        log_path = paths.worker_log(worker_id)
    elif core_id:
        log_path = paths.core_asst_log(core_id)
    else:
        log_path = paths.daemon_log

    if follow:
        follow_log_file(log_path, tail=tail, level=level, output_fn=click.echo)
        return

    if not log_path.is_file():
        click.echo(f"Log file does not exist yet: {log_path}", err=True)
        return

    lines, _, _ = tail_log_lines(log_path, tail=tail, level=level)
    for ln in lines:
        click.echo(ln)


@daemon_group.command(name="run", hidden=True)
@click.option("--host", type=str, default=None, help="Bind host.")
@click.option("--port", type=int, default=None, help="Bind port (0 = ephemeral).")
@click.option("--allow-remote", is_flag=True, default=None, help="Allow non-loopback bind.")
@click.option(
    "--log-level",
    type=click.Choice(LOG_LEVEL_CHOICES, case_sensitive=False),
    default=None,
    help="Override log level.",
)
@click.option(
    "--data-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Override MAACP_HOME data directory.",
)
def daemon_run_cmd(
    host: str | None,
    port: int | None,
    allow_remote: bool | None,
    log_level: str | None,
    data_dir: Path | None,
) -> None:
    """Internal foreground daemon runner invoked by `maacp daemon start`."""
    try:
        settings = Settings.load(data_dir=data_dir)
        rc = run_daemon(
            settings,
            host=host,
            port=port,
            allow_remote=allow_remote,
            log_level=log_level,
            log_to_stderr=False,
            install_console_handler=False,
        )
        raise SystemExit(rc)
    except MaacpError as exc:
        _emit_error(exc, as_json=False)
        raise SystemExit(exit_code_for_error(exc)) from exc


daemon = daemon_group

__all__ = [
    "daemon",
    "daemon_group",
    "daemon_logs_cmd",
    "daemon_restart_cmd",
    "daemon_run_cmd",
    "daemon_start_cmd",
    "daemon_status_cmd",
    "daemon_stop_cmd",
    "exit_code_for_error",
    "follow_log_file",
    "format_status_human",
    "tail_log_lines",
]
