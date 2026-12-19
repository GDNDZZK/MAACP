# SPDX-License-Identifier: AGPL-3.0-only
"""Click CLI commands `install` and `update` for W9 `cli/main.py` to mount."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import click

from maacp.config import Settings
from maacp.core.install.manager import InstallManager
from maacp.errors import CliExitCode, ErrorCode, MaacpError


def _exit_code_for_error(exc: MaacpError) -> int:
    if exc.code in (
        ErrorCode.NETWORK_ERROR,
        ErrorCode.UPSTREAM_ERROR,
        ErrorCode.UPSTREAM_NOT_FOUND,
        ErrorCode.UPSTREAM_BAD_REQUEST,
        ErrorCode.TIMEOUT,
    ):
        return int(CliExitCode.NETWORK_OR_UPSTREAM)
    if exc.code == ErrorCode.CORE_NOT_INSTALLED:
        return int(CliExitCode.CORE_NOT_INSTALLED)
    if exc.code == ErrorCode.SCHEMA_INVALID:
        return int(CliExitCode.USAGE)
    if exc.code == ErrorCode.DATA_DIR_LOCKED:
        return int(CliExitCode.DATA_DIR_LOCKED)
    return int(CliExitCode.ERROR)


def create_install_manager(settings: Settings) -> InstallManager:
    """Factory hook to create an `InstallManager` (monkeypatchable in tests)."""
    return InstallManager(settings=settings)


def _load_settings(data_dir: Path | None) -> Settings:
    return Settings.load(data_dir=data_dir)


def _emit_error(exc: MaacpError, *, as_json: bool) -> None:
    if as_json:
        click.echo(json.dumps(exc.to_envelope(), ensure_ascii=False, indent=2), err=True)
    else:
        click.echo(f"Error [{exc.code.value}]: {exc.message}", err=True)
        if exc.hint:
            click.echo(f"Hint: {exc.hint}", err=True)


def _format_install_human(result: dict[str, Any]) -> str:
    lines: list[str] = [
        (
            f"MAACP installation completed "
            f"(channel={result.get('channel')}, source={result.get('source')})."
        )
    ]
    installed = result.get("installed", {})
    if "core" in installed:
        core = installed["core"]
        lines.append(f"  Core     : {core.get('tag')} ({core.get('path')})")
    if "resource" in installed:
        res = installed["resource"]
        sha = str(res.get("sha") or "")[:12]
        lines.append(f"  Resource : {sha} (last_updated={res.get('last_updated')})")
    if "activity" in installed:
        act = installed["activity"]
        lines.append(f"  Activity : updated_at={act.get('updated_at')}")
    if "adb" in installed:
        adb = installed["adb"]
        if adb.get("installed"):
            lines.append(f"  ADB      : {adb.get('adb_path')}")
        elif adb.get("hint"):
            lines.append(f"  ADB      : skipped ({adb['hint']})")
    return "\n".join(lines)


def _format_update_human(result: dict[str, Any], *, check: bool, rollback: bool) -> str:
    if rollback:
        return (
            f"Rolled back MAA Core: {result.get('from') or '<none>'} -> {result.get('to')}"
        )
    if check:
        core = result.get("core", {})
        res = result.get("resource", {})
        act = result.get("activity", {})
        lines = [
            f"Core     : current={core.get('current') or '<none>'} "
            f"latest={core.get('latest') or '<unknown>'} "
            f"update_available={core.get('update_available')}",
            f"Resource : current={str(res.get('current_sha') or '<none>')[:12]} "
            f"latest={str(res.get('latest_sha') or '<unknown>')[:12]} "
            f"update_available={res.get('update_available')}",
            f"Activity : updated_at={act.get('updated_at') or '<none>'} "
            f"stale={act.get('stale')}",
        ]
        if result.get("in_progress"):
            lines.append(f"InProgress: {result['in_progress']}")
        return "\n".join(lines)

    updated = result.get("updated", {})
    lines = [f"MAACP update completed (component={result.get('component')})."]
    if "core" in updated:
        lines.append(f"  Core     : {updated['core'].get('tag')}")
    if "resource" in updated:
        lines.append(f"  Resource : {str(updated['resource'].get('sha') or '')[:12]}")
    if "activity" in updated:
        lines.append(f"  Activity : {updated['activity'].get('updated_at')}")
    return "\n".join(lines)


@click.command(name="install")
@click.option(
    "--channel",
    type=click.Choice(["stable", "beta", "alpha"], case_sensitive=False),
    default=None,
    help="Release channel for MAA Core (default from config).",
)
@click.option(
    "--source",
    type=click.Choice(["github", "mirrorchyan"], case_sensitive=False),
    default=None,
    help="Download source (github or mirrorchyan).",
)
@click.option(
    "--with-adb",
    is_flag=True,
    default=False,
    help="Also download Google Android platform-tools (adb).",
)
@click.option(
    "--core-only",
    is_flag=True,
    default=False,
    help="Only install MAA Core (skip MaaResource and activity data).",
)
@click.option(
    "--resource-only",
    is_flag=True,
    default=False,
    help="Only install MaaResource overlay (skip MAA Core).",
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
def install_command(
    channel: str | None,
    source: str | None,
    with_adb: bool,
    core_only: bool,
    resource_only: bool,
    data_dir: Path | None,
    json_output: bool,
) -> None:
    """Download and install MAA Core, MaaResource, activity data, and optional ADB tools."""
    if core_only and resource_only:
        err = MaacpError(
            ErrorCode.SCHEMA_INVALID,
            "--core-only and --resource-only are mutually exclusive",
        )
        _emit_error(err, as_json=json_output)
        raise SystemExit(int(CliExitCode.USAGE))

    try:
        settings = _load_settings(data_dir)
        manager = create_install_manager(settings)
        result = asyncio.run(
            manager.install(
                channel=channel.lower() if channel else None,
                source=source.lower() if source else None,
                with_adb=with_adb,
                core_only=core_only,
                resource_only=resource_only,
            )
        )
    except MaacpError as exc:
        _emit_error(exc, as_json=json_output)
        raise SystemExit(_exit_code_for_error(exc)) from exc

    if json_output:
        click.echo(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        click.echo(_format_install_human(result))


@click.command(name="update")
@click.option(
    "--check",
    is_flag=True,
    default=False,
    help="Only check for available updates without installing.",
)
@click.option(
    "--rollback",
    is_flag=True,
    default=False,
    help="Roll back MAA Core to the previous installed version.",
)
@click.option(
    "--component",
    type=click.Choice(["core", "resource", "activity", "all"], case_sensitive=False),
    default="all",
    show_default=True,
    help="Component to check or update.",
)
@click.option(
    "--channel",
    type=click.Choice(["stable", "beta", "alpha"], case_sensitive=False),
    default=None,
    help="Override release channel.",
)
@click.option(
    "--source",
    type=click.Choice(["github", "mirrorchyan"], case_sensitive=False),
    default=None,
    help="Override download source.",
)
@click.option(
    "--restart-workers",
    is_flag=True,
    default=False,
    help="Automatically restart idle workers after switching versions.",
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
def update_command(
    check: bool,
    rollback: bool,
    component: str,
    channel: str | None,
    source: str | None,
    restart_workers: bool,
    data_dir: Path | None,
    json_output: bool,
) -> None:
    """Check for updates, hot-update Core/Resource/Activity, or roll back Core."""
    if check and rollback:
        err = MaacpError(
            ErrorCode.SCHEMA_INVALID,
            "--check and --rollback are mutually exclusive",
        )
        _emit_error(err, as_json=json_output)
        raise SystemExit(int(CliExitCode.USAGE))

    try:
        settings = _load_settings(data_dir)
        manager = create_install_manager(settings)
        if rollback:
            result = asyncio.run(manager.rollback())
        else:
            result = asyncio.run(
                manager.update(
                    component=component.lower(),
                    check_only=check,
                    channel=channel.lower() if channel else None,
                    source=source.lower() if source else None,
                    restart_workers=restart_workers,
                    wait=not check,
                )
            )
    except MaacpError as exc:
        _emit_error(exc, as_json=json_output)
        raise SystemExit(_exit_code_for_error(exc)) from exc

    if json_output:
        click.echo(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        click.echo(_format_update_human(result, check=check, rollback=rollback))


install = install_command
update = update_command

__all__ = [
    "create_install_manager",
    "install",
    "install_command",
    "update",
    "update_command",
]
