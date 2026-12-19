# SPDX-License-Identifier: AGPL-3.0-only
"""Lifecycle test for orphan worker protection on `SIGKILL` / `TerminateProcess` of daemon."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import psutil
import pytest

from maacp.errors import CliExitCode
from maacp.paths import Paths
from maacp.util.proc import terminate_process_tree

pytestmark = pytest.mark.lifecycle


def _wait_until(predicate: Any, *, timeout_s: float = 15.0, interval_s: float = 0.05) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval_s)
    raise AssertionError(f"Condition not met within {timeout_s}s")


def test_sigkill_daemon_kills_real_worker_within_3s_and_status_cleans_stale(
    tmp_path: Path,
) -> None:
    """`kill -9` daemon -> real worker exits within 3s -> next `status` cleans stale files."""
    data_dir = tmp_path / "orphan_home"
    data_dir.mkdir(parents=True, exist_ok=True)
    paths = Paths.resolve(data_dir=data_dir, env={})

    worker_info_file = tmp_path / "worker_info.json"
    helper = tmp_path / "daemon_with_worker.py"
    helper.write_text(
        f"""\
import asyncio
import json
from pathlib import Path

from maacp.config import Settings
from maacp.daemon.app import build_app
from maacp.daemon.lifecycle import run_daemon
from maacp.instance.manager import InstanceManager

DATA_DIR = Path({str(data_dir)!r})
WORKER_INFO = Path({str(worker_info_file)!r})


def app_factory(settings: Settings, *, mode: str = "daemon"):
    mcp, services = build_app(settings, mode=mode)
    im = InstanceManager(
        settings,
        services.paths,
        backend="fake:default",
        enable_heartbeat=False,
    )
    services.instance_manager = im

    async def _spawn_worker():
        await asyncio.sleep(0.1)
        conn = await im.connect("127.0.0.1:16384", instance_id="orphan-inst")
        handle = im.get_worker("orphan-inst")
        WORKER_INFO.write_text(
            json.dumps({{
                "worker_pid": conn["worker_pid"],
                "socket_path": str(handle.socket_path) if handle.socket_path else None,
            }}),
            encoding="utf-8",
        )

    asyncio.get_running_loop().create_task(_spawn_worker())
    return mcp, services


settings = Settings.load(data_dir=DATA_DIR, env={{}})
raise SystemExit(
    run_daemon(settings, host="127.0.0.1", port=0, app_factory=app_factory)
)
""",
        encoding="utf-8",
    )

    daemon_proc = subprocess.Popen(
        [sys.executable, str(helper), "maacp", "daemon", "run"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    worker_pid: int | None = None
    try:
        _wait_until(worker_info_file.is_file, timeout_s=15.0)
        info = json.loads(worker_info_file.read_text(encoding="utf-8"))
        worker_pid = int(info["worker_pid"])
        assert psutil.pid_exists(daemon_proc.pid)
        assert psutil.pid_exists(worker_pid)
        assert paths.daemon_json.is_file()
        assert paths.token_file.is_file()

        # Hard-kill daemon (`kill -9` on POSIX, TerminateProcess on Windows)
        t0 = time.monotonic()
        if os.name == "posix":
            os.kill(daemon_proc.pid, signal.SIGKILL)
        else:
            daemon_proc.kill()
        daemon_proc.wait(timeout=5.0)

        # Real worker subprocess MUST self-terminate within 3s via PDEATHSIG / Job / stdin lifeline
        _wait_until(lambda: not psutil.pid_exists(worker_pid), timeout_s=3.0, interval_s=0.05)
        elapsed = time.monotonic() - t0
        assert elapsed <= 3.0, f"Worker took too long to exit after daemon SIGKILL: {elapsed:.2f}s"

        # Stale state files still exist right after SIGKILL
        assert paths.daemon_json.is_file()

        # Next `maacp daemon status` detects stale daemon, cleans files, and exits with code 3
        env = dict(os.environ)
        env["MAACP_HOME"] = str(data_dir)
        r_status = subprocess.run(
            [sys.executable, "-m", "maacp", "daemon", "status", "--data-dir", str(data_dir)],
            capture_output=True,
            text=True,
            timeout=15.0,
            env=env,
            check=False,
        )
        assert r_status.returncode == int(CliExitCode.DAEMON_NOT_RUNNING)
        assert not paths.daemon_json.exists()
        assert not paths.daemon_pid.exists()
        assert not paths.token_file.exists()
        assert list(paths.ipc_dir.glob("*.sock")) == []
    finally:
        if daemon_proc.poll() is None:
            terminate_process_tree(daemon_proc.pid, grace_timeout_s=1.0)
            with contextlib.suppress(subprocess.TimeoutExpired):
                daemon_proc.wait(timeout=3.0)
        if worker_pid and psutil.pid_exists(worker_pid):
            terminate_process_tree(worker_pid, grace_timeout_s=1.0)
