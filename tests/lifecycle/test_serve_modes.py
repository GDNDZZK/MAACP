# SPDX-License-Identifier: AGPL-3.0-only
"""Lifecycle tests for `maacp serve` (`auto`, `proxy`, `standalone`) and proxy reconnect."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import psutil
import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport

from maacp.config import Settings
from maacp.daemon.lifecycle import read_daemon_state
from maacp.daemon.proxy import create_daemon_proxy
from maacp.daemon.spawn import restart_daemon, start_daemon, stop_daemon
from maacp.errors import CliExitCode
from maacp.paths import Paths
from maacp.util.proc import terminate_process_tree

pytestmark = pytest.mark.lifecycle


@pytest.fixture
def serve_data_dir(tmp_path: Path) -> Iterator[Path]:
    data_dir = tmp_path / "serve_home"
    data_dir.mkdir(parents=True, exist_ok=True)
    paths = Paths.resolve(data_dir=data_dir, env={})
    try:
        yield data_dir
    finally:
        state = read_daemon_state(paths)
        with contextlib.suppress(Exception):
            stop_daemon(paths, timeout_s=5.0, force=True)
        if state is not None and psutil.pid_exists(state.pid):
            with contextlib.suppress(Exception):
                terminate_process_tree(state.pid, grace_timeout_s=1.0)


@pytest.mark.asyncio
async def test_serve_auto_autostarts_daemon_and_proxies_mcp(serve_data_dir: Path) -> None:
    """`maacp serve --mode auto` starts daemon automatically and serves MCP resources over stdio."""
    paths = Paths.resolve(data_dir=serve_data_dir, env={})
    assert not paths.daemon_json.exists()

    env = dict(os.environ)
    env["MAACP_HOME"] = str(serve_data_dir)
    transport = StdioTransport(
        command=sys.executable,
        args=[
            "-m",
            "maacp",
            "serve",
            "--mode",
            "auto",
            "--port",
            "0",
            "--data-dir",
            str(serve_data_dir),
        ],
        env=env,
    )

    async with Client(transport) as client:
        resources = await client.list_resources()
        uris = {str(r.uri) for r in resources}
        assert "maa://about" in uris
        assert "maa://policy" in uris

        about_contents = await client.read_resource("maa://about")
        assert any("AGPL-3.0-only" in str(getattr(c, "text", "")) for c in about_contents)

    # Daemon should still be running after stdio client disconnects (persistent daemon!)
    state = read_daemon_state(paths)
    assert state is not None
    assert psutil.pid_exists(state.pid)
    assert state.port > 0


@pytest.mark.asyncio
async def test_proxy_reconnects_automatically_after_daemon_restart(serve_data_dir: Path) -> None:
    """When the daemon restarts on a new port/token, the proxy transparently reconnects."""
    settings = Settings.load(
        data_dir=serve_data_dir,
        env={},
        cli_overrides={"daemon.port": 0},
    )
    first_status = start_daemon(settings, port=0)
    first_pid = first_status["pid"]

    proxy = create_daemon_proxy(settings, autostart=True)
    async with Client(proxy) as client:
        res1 = await client.list_resources()
        assert any(str(r.uri) == "maa://about" for r in res1)

        # Restart daemon mid-session (new PID, new ephemeral port, new Bearer token)
        second_status = restart_daemon(settings)
        assert second_status["pid"] != first_pid

        # Next call through the SAME proxy succeeds against the restarted daemon
        res2 = await client.read_resource("maa://policy")
        assert len(res2) >= 1


def test_serve_standalone_conflicts_with_running_daemon_data_dir_locked(
    serve_data_dir: Path,
) -> None:
    """`maacp serve --standalone` while daemon is running exits 4 with `DATA_DIR_LOCKED`."""
    settings = Settings.load(data_dir=serve_data_dir, env={}, cli_overrides={"daemon.port": 0})
    start_daemon(settings, port=0)

    env = dict(os.environ)
    env["MAACP_HOME"] = str(serve_data_dir)
    res = subprocess.run(
        [
            sys.executable,
            "-m",
            "maacp",
            "serve",
            "--standalone",
            "--data-dir",
            str(serve_data_dir),
        ],
        capture_output=True,
        text=True,
        timeout=15.0,
        env=env,
        check=False,
    )
    assert res.returncode == int(CliExitCode.DATA_DIR_LOCKED)
    assert "DATA_DIR_LOCKED" in res.stderr


def test_serve_proxy_fails_when_daemon_not_running(serve_data_dir: Path) -> None:
    """`maacp serve --mode proxy` fails cleanly without auto-starting when daemon is stopped."""
    paths = Paths.resolve(data_dir=serve_data_dir, env={})
    env = dict(os.environ)
    env["MAACP_HOME"] = str(serve_data_dir)
    res = subprocess.run(
        [
            sys.executable,
            "-m",
            "maacp",
            "serve",
            "--mode",
            "proxy",
            "--data-dir",
            str(serve_data_dir),
        ],
        capture_output=True,
        text=True,
        timeout=15.0,
        env=env,
        check=False,
    )
    assert res.returncode == int(CliExitCode.DAEMON_NOT_RUNNING)
    assert "DAEMON_UNAVAILABLE" in res.stderr
    assert not paths.daemon_json.exists()


@pytest.mark.asyncio
async def test_serve_standalone_works_when_no_daemon_running(serve_data_dir: Path) -> None:
    """`maacp serve --standalone` serves MCP in-process over stdio and releases lock on exit."""
    paths = Paths.resolve(data_dir=serve_data_dir, env={})
    env = dict(os.environ)
    env["MAACP_HOME"] = str(serve_data_dir)
    transport = StdioTransport(
        command=sys.executable,
        args=[
            "-m",
            "maacp",
            "serve",
            "--standalone",
            "--data-dir",
            str(serve_data_dir),
        ],
        env=env,
    )

    async with Client(transport) as client:
        resources = await client.list_resources()
        uris = {str(r.uri) for r in resources}
        assert "maa://about" in uris

    # Standalone never writes daemon.json and releases lock after exiting
    assert not paths.daemon_json.exists()
    r_status = subprocess.run(
        [
            sys.executable,
            "-m",
            "maacp",
            "daemon",
            "status",
            "--data-dir",
            str(serve_data_dir),
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert r_status.returncode == int(CliExitCode.DAEMON_NOT_RUNNING)
    assert json.loads(r_status.stdout)["running"] is False
