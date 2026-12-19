# SPDX-License-Identifier: AGPL-3.0-only
"""Root Click CLI entry point `maacp` mounting all subcommands.

Implements ARCHITECTURE.md §1.1, §2.10 (AGPL §13 version notice), and §10.
"""

from __future__ import annotations

import contextlib
import sys
from typing import Any

import click

from maacp._version import LICENSE_SPDX, PROJECT_NAME, PROJECT_URL, __version__
from maacp.cli.config_cmd import config_group
from maacp.cli.daemon_cmd import daemon_group
from maacp.cli.doctor_cmd import doctor_command
from maacp.cli.install_cmd import install_command, update_command
from maacp.cli.serve_cmd import serve_command
from maacp.cli.skills_cmd import skills_group

VERSION_MESSAGE = f"{PROJECT_NAME} {__version__} ({LICENSE_SPDX}) — {PROJECT_URL}"


def _ensure_utf8_stdio() -> None:
    """Reconfigure console stdout/stderr to UTF-8 on legacy Windows codepages (e.g. cp1252)."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(Exception):
                reconfigure(encoding="utf-8", errors="replace")


class _Utf8Group(click.Group):
    """Click root group that configures UTF-8 stdio before dispatching options/subcommands."""

    def main(self, *args: Any, **kwargs: Any) -> Any:  # pyright: ignore[reportIncompatibleMethodOverride]
        _ensure_utf8_stdio()
        return super().main(*args, **kwargs)

@click.group(
    cls=_Utf8Group,
    name="maacp",
    context_settings={"help_option_names": ["-h", "--help"]},
)
@click.version_option(
    version=__version__,
    prog_name=PROJECT_NAME,
    message=VERSION_MESSAGE,
)
def main() -> None:
    """MAACP — Atomic MAA (MaaAssistantArknights) + prts.plus MCP Server."""

main.add_command(daemon_group, name="daemon")
main.add_command(serve_command, name="serve")
main.add_command(install_command, name="install")
main.add_command(update_command, name="update")
main.add_command(doctor_command, name="doctor")
main.add_command(config_group, name="config")
main.add_command(skills_group, name="skills")

cli = main

__all__ = ["VERSION_MESSAGE", "cli", "main"]
