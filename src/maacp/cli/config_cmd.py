# SPDX-License-Identifier: AGPL-3.0-only
"""Click CLI commands under `maacp config` (`path`, `show`, `get`, `set`).

Implements ARCHITECTURE.md §6.2:
- `config path`: display the resolved `config.toml` file path.
- `config show`: display effective configuration with secrets redacted (`***`).
- `config get <key>`: retrieve a setting by dotted path (sensitive keys redacted unless `--raw`).
- `config set <key> <value>`: validate and atomically persist a setting to `config.toml`
  without baking transient environment secrets into disk.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import click
import tomli_w

from maacp.config import SENSITIVE_CONFIG_PATHS, Settings, _parse_env_value
from maacp.errors import CliExitCode, ErrorCode, MaacpError
from maacp.logging_setup import REDACTED


def _emit_config_error(exc: MaacpError, *, as_json: bool) -> None:
    if as_json:
        click.echo(json.dumps(exc.to_envelope(), ensure_ascii=False, indent=2), err=True)
    else:
        click.echo(f"Error [{exc.code.value}]: {exc.message}", err=True)
        if exc.hint:
            click.echo(f"Hint: {exc.hint}", err=True)


def _exit_code_for_config_error(exc: MaacpError) -> int:
    if exc.code == ErrorCode.SCHEMA_INVALID:
        return int(CliExitCode.USAGE)
    return int(CliExitCode.ERROR)


def _parse_cli_config_value(key: str, raw_value: str) -> Any:
    """Parse a CLI string value using the same key-aware coercion rules as env vars."""
    return _parse_env_value(raw_value, key_path=key)


@click.group(name="config")
def config_group() -> None:
    """Inspect and update MAACP configuration (`config.toml`)."""


@config_group.command(name="path")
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
def config_path_cmd(data_dir: Path | None, json_output: bool) -> None:
    """Print the resolved `config.toml` path."""
    try:
        settings = Settings.load(data_dir=data_dir)
    except MaacpError as exc:
        _emit_config_error(exc, as_json=json_output)
        raise SystemExit(_exit_code_for_config_error(exc)) from exc

    cfg_path = settings.paths.config_file
    if json_output:
        click.echo(
            json.dumps(
                {
                    "ok": True,
                    "path": str(cfg_path),
                    "exists": cfg_path.is_file(),
                    "data_dir": str(settings.paths.home),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        click.echo(str(cfg_path))


@config_group.command(name="show")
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
def config_show_cmd(data_dir: Path | None, json_output: bool) -> None:
    """Show effective MAACP configuration with sensitive fields redacted."""
    try:
        settings = Settings.load(data_dir=data_dir)
    except MaacpError as exc:
        _emit_config_error(exc, as_json=json_output)
        raise SystemExit(_exit_code_for_config_error(exc)) from exc

    redacted = settings.to_redacted_dict()
    if json_output:
        click.echo(json.dumps(redacted, ensure_ascii=False, indent=2))
    else:
        click.echo(tomli_w.dumps(redacted), nl=False)


@config_group.command(name="get")
@click.argument("key", type=str)
@click.option(
    "--raw",
    is_flag=True,
    default=False,
    help="Do not redact sensitive values (such as mirrorchyan.cdk).",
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
def config_get_cmd(
    key: str,
    raw: bool,
    data_dir: Path | None,
    json_output: bool,
) -> None:
    """Read a configuration key using dotted notation (e.g. `daemon.port`)."""
    try:
        settings = Settings.load(data_dir=data_dir)
        value = settings.get_value(key)
    except MaacpError as exc:
        _emit_config_error(exc, as_json=json_output)
        raise SystemExit(_exit_code_for_config_error(exc)) from exc

    if not raw and key in SENSITIVE_CONFIG_PATHS and value:
        value = REDACTED

    if json_output:
        click.echo(
            json.dumps({"ok": True, "key": key, "value": value}, ensure_ascii=False, indent=2)
        )
    elif isinstance(value, (dict, list)):
        click.echo(json.dumps(value, ensure_ascii=False))
    elif isinstance(value, bool):
        click.echo("true" if value else "false")
    else:
        click.echo(str(value))


@config_group.command(name="set")
@click.argument("key", type=str)
@click.argument("value", type=str)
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
def config_set_cmd(
    key: str,
    value: str,
    data_dir: Path | None,
    json_output: bool,
) -> None:
    """Validate and persist a setting into `config.toml`."""
    try:
        # Resolve effective data_dir first (respecting MAACP_HOME), then load file-only
        # settings (env={}) so transient env secrets are never written to config.toml.
        resolved_settings = Settings.load(data_dir=data_dir)
        file_only = Settings.load(data_dir=resolved_settings.paths.home, env={})
        # Verify the target key exists before updating.
        file_only.get_value(key)
        parsed_value = _parse_cli_config_value(key, value)
        updated = file_only.with_updated_value(key, parsed_value)
        saved_path = updated.save_toml()
        stored_value = updated.get_value(key)
    except MaacpError as exc:
        _emit_config_error(exc, as_json=json_output)
        raise SystemExit(_exit_code_for_config_error(exc)) from exc

    display_value = REDACTED if (key in SENSITIVE_CONFIG_PATHS and stored_value) else stored_value
    if json_output:
        click.echo(
            json.dumps(
                {
                    "ok": True,
                    "key": key,
                    "value": display_value,
                    "path": str(saved_path),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        click.echo(f"Updated {key} = {display_value!r} in {saved_path}")


config = config_group

__all__ = [
    "config",
    "config_get_cmd",
    "config_group",
    "config_path_cmd",
    "config_set_cmd",
    "config_show_cmd",
]
