# SPDX-License-Identifier: AGPL-3.0-only
"""Lifecycle tests for `maacp daemon start/stop/restart/status/logs` (IMPLEMENTATION_PLAN §5.4)."""

from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psutil
import pytest

from maacp.cli.daemon_cmd import follow_log_file
from maacp.config import Settings
from maacp.daemon.lifecycle import (
    DaemonStateFile,
    read_daemon_state,
    write_daemon_state,
)
from maacp.daemon.security import write_token_file
from maacp.daemon.spawn import _wait_process_exit, start_daemon, stop_daemon
from maacp.errors import CliExitCode
from maacp.paths import Paths
from maacp.util.proc import terminate_process_tree

pytestmark = pytest.mark.lifecycle


def _run_cli(
    args: list[str], *, data_dir: Path, timeout: float = 30.0
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["MAACP_HOME"] = str(data_dir)
    return subprocess.run(
        [sys.executable, "-m", "maacp", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        check=False,
    )


def _wait_until(predicate: Any, *, timeout_s: float = 15.0, interval_s: float = 0.05) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval_s)
    raise AssertionError(f"Condition not met within {timeout_s}s")


@pytest.fixture
def isolated_data_dir(tmp_path: Path) -> Iterator[Path]:
    """Provide an isolated `MAACP_HOME` and guarantee zero residual daemon processes."""
    data_dir = tmp_path / "maacp_daemon_home"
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


def test_daemon_start_status_stop_and_idempotent_start(isolated_data_dir: Path) -> None:
    paths = Paths.resolve(data_dir=isolated_data_dir, env={})

    # 1. Start with ephemeral port 0
    r_start = _run_cli(
        ["daemon", "start", "--port", "0", "--data-dir", str(isolated_data_dir), "--json"],
        data_dir=isolated_data_dir,
    )
    assert r_start.returncode == 0, f"stdout={r_start.stdout}\nstderr={r_start.stderr}"
    start_data = json.loads(r_start.stdout)
    pid = start_data["pid"]
    bound_port = start_data["port"]
    assert pid > 0
    assert bound_port > 0
    assert start_data["mcp_url"] == f"http://127.0.0.1:{bound_port}/mcp"
    assert start_data["already_running"] is False

    # Verify daemon.json recorded the actual bound port (not 0) and launch_args
    state = read_daemon_state(paths)
    assert state is not None
    assert state.pid == pid
    assert state.port == bound_port
    assert "--port" in state.launch_args
    assert paths.daemon_pid.is_file()
    assert paths.token_file.is_file()

    # 2. Duplicate start is idempotent (returns same PID, already_running=True)
    r_start2 = _run_cli(
        ["daemon", "start", "--port", "0", "--data-dir", str(isolated_data_dir), "--json"],
        data_dir=isolated_data_dir,
    )
    assert r_start2.returncode == 0, r_start2.stderr
    start_data2 = json.loads(r_start2.stdout)
    assert start_data2["pid"] == pid
    assert start_data2["port"] == bound_port
    assert start_data2["already_running"] is True

    # 3. Status (--json --show-token)
    r_status = _run_cli(
        ["daemon", "status", "--data-dir", str(isolated_data_dir), "--json", "--show-token"],
        data_dir=isolated_data_dir,
    )
    assert r_status.returncode == 0, r_status.stderr
    st_data = json.loads(r_status.stdout)
    assert st_data["running"] is True
    assert st_data["pid"] == pid
    assert st_data["port"] == bound_port
    assert st_data["token"] == paths.token_file.read_text(encoding="utf-8").strip()
    assert "http_mcp_config" in st_data

    # 4. Stop
    r_stop = _run_cli(
        ["daemon", "stop", "--data-dir", str(isolated_data_dir), "--json"],
        data_dir=isolated_data_dir,
    )
    assert r_stop.returncode == 0, r_stop.stderr
    stop_data = json.loads(r_stop.stdout)
    assert stop_data["stopped"] is True
    assert stop_data["pid"] == pid

    # Verify zero residual process, files, or sockets
    _wait_until(lambda: not psutil.pid_exists(pid), timeout_s=5.0)
    assert not paths.daemon_json.exists()
    assert not paths.daemon_pid.exists()
    assert not paths.token_file.exists()
    assert list(paths.ipc_dir.glob("*.sock")) == []

    # 5. Status after stop -> exit code 3 (DAEMON_NOT_RUNNING)
    r_status_dead = _run_cli(
        ["daemon", "status", "--data-dir", str(isolated_data_dir)],
        data_dir=isolated_data_dir,
    )
    assert r_status_dead.returncode == int(CliExitCode.DAEMON_NOT_RUNNING)


def test_daemon_port_in_use_leaves_no_stale_files(isolated_data_dir: Path) -> None:
    paths = Paths.resolve(data_dir=isolated_data_dir, env={})

    # Hold a TCP port exclusively
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        busy_port = blocker.getsockname()[1]

        r_start = _run_cli(
            [
                "daemon",
                "start",
                "--host",
                "127.0.0.1",
                "--port",
                str(busy_port),
                "--data-dir",
                str(isolated_data_dir),
                "--json",
            ],
            data_dir=isolated_data_dir,
        )
        assert r_start.returncode == int(CliExitCode.ERROR)
        json_start = r_start.stderr.index("{")
        err_payload = json.loads(r_start.stderr[json_start:])
        assert err_payload["ok"] is False
        assert err_payload["error"]["code"] == "PORT_IN_USE"
        # Zero leftover runtime files
        assert not paths.daemon_json.exists()
        assert not paths.daemon_pid.exists()
        assert not paths.token_file.exists()
    finally:
        blocker.close()


def test_stale_pid_pointing_to_unrelated_process_is_never_killed(isolated_data_dir: Path) -> None:
    paths = Paths.resolve(data_dir=isolated_data_dir, env={})
    paths.ensure_base_dirs()

    # Spawn a completely unrelated Python process
    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        proc = psutil.Process(unrelated.pid)
        fake_state = DaemonStateFile(
            pid=unrelated.pid,
            create_time=proc.create_time(),
            exe=sys.executable,
            host="127.0.0.1",
            port=59999,
            mcp_url="http://127.0.0.1:59999/mcp",
            control_url="http://127.0.0.1:59999/control",
            token_file=str(paths.token_file),
            started_at="2026-12-19T10:00:00Z",
        )
        write_daemon_state(paths, fake_state)
        write_token_file(paths.token_file, "fake-token")

        # `daemon stop` must recognize it as stale (cmdline lacks `maacp daemon run`),
        # clean up stale files, and NOT touch the unrelated process!
        r_stop = _run_cli(
            ["daemon", "stop", "--force", "--data-dir", str(isolated_data_dir), "--json"],
            data_dir=isolated_data_dir,
        )
        assert r_stop.returncode == 0
        assert json.loads(r_stop.stdout)["was_running"] is False
        assert unrelated.poll() is None, "Unrelated process was mistakenly killed!"
        assert not paths.daemon_json.exists()
        assert not paths.daemon_pid.exists()
        assert not paths.token_file.exists()
    finally:
        unrelated.kill()
        unrelated.wait(timeout=5.0)


def test_daemon_restart_preserves_launch_args_and_changes_pid(isolated_data_dir: Path) -> None:
    r1 = _run_cli(
        [
            "daemon",
            "start",
            "--port",
            "0",
            "--log-level",
            "DEBUG",
            "--data-dir",
            str(isolated_data_dir),
            "--json",
        ],
        data_dir=isolated_data_dir,
    )
    assert r1.returncode == 0, r1.stderr
    d1 = json.loads(r1.stdout)
    pid1 = d1["pid"]
    assert "--log-level" in d1["launch_args"]
    assert "DEBUG" in d1["launch_args"]

    r2 = _run_cli(
        ["daemon", "restart", "--data-dir", str(isolated_data_dir), "--json"],
        data_dir=isolated_data_dir,
    )
    assert r2.returncode == 0, r2.stderr
    d2 = json.loads(r2.stdout)
    pid2 = d2["pid"]
    assert pid2 != pid1
    assert "--log-level" in d2["launch_args"]
    assert "DEBUG" in d2["launch_args"]
    assert "--port" in d2["launch_args"]
    _wait_until(lambda: not psutil.pid_exists(pid1), timeout_s=5.0)

    # Explicit override wins over saved launch_args
    r3 = _run_cli(
        [
            "daemon",
            "restart",
            "--log-level",
            "WARNING",
            "--data-dir",
            str(isolated_data_dir),
            "--json",
        ],
        data_dir=isolated_data_dir,
    )
    assert r3.returncode == 0, r3.stderr
    d3 = json.loads(r3.stdout)
    assert d3["pid"] != pid2
    assert "WARNING" in d3["launch_args"]


def test_daemon_logs_tail_and_rotation_follow(isolated_data_dir: Path) -> None:
    paths = Paths.resolve(data_dir=isolated_data_dir, env={})

    r_start = _run_cli(
        ["daemon", "start", "--port", "0", "--data-dir", str(isolated_data_dir), "--json"],
        data_dir=isolated_data_dir,
    )
    assert r_start.returncode == 0, r_start.stderr

    # `daemon logs --tail 20` reads real JSON lines produced by daemon startup
    r_logs = _run_cli(
        ["daemon", "logs", "--tail", "20", "--data-dir", str(isolated_data_dir)],
        data_dir=isolated_data_dir,
    )
    assert r_logs.returncode == 0
    assert "MAACP daemon ready" in r_logs.stdout

    # Follow survives real log rotation on daemon.log
    collected: list[str] = []
    stop_evt = threading.Event()
    t = threading.Thread(
        target=follow_log_file,
        kwargs={
            "path": paths.daemon_log,
            "tail": 5,
            "poll_interval_s": 0.03,
            "output_fn": collected.append,
            "stop_event": stop_evt,
        },
        daemon=True,
    )
    t.start()
    try:
        _wait_until(lambda: any("MAACP daemon ready" in ln for ln in collected), timeout_s=3.0)
        if sys.platform == "win32":
            # On Windows, the daemon's RotatingFileHandler holds an exclusive rename lock on
            # daemon.log while running; stop the daemon first before simulating external rename.
            r_stop = _run_cli(
                ["daemon", "stop", "--data-dir", str(isolated_data_dir), "--json"],
                data_dir=isolated_data_dir,
            )
            assert r_stop.returncode == 0, r_stop.stderr
        rotated = paths.logs_dir / "daemon.log.1"
        paths.daemon_log.rename(rotated)
        paths.daemon_log.write_text(
            json.dumps({"ts": "2026-12-19T10:00:00Z", "level": "INFO", "msg": "post-rotation-ok"})
            + "\n",
            encoding="utf-8",
        )
        _wait_until(lambda: any("post-rotation-ok" in ln for ln in collected), timeout_s=3.0)
    finally:
        stop_evt.set()
        t.join(timeout=2.0)


def test_graceful_stop_with_running_fake_task_and_worker(
    isolated_data_dir: Path,
    tmp_path: Path,
) -> None:
    """Stop with running fake task & real worker: run becomes stopped and worker exits."""
    paths = Paths.resolve(data_dir=isolated_data_dir, env={})
    paths.ensure_base_dirs()

    # Slow scenario so the task is still Running when `daemon stop` arrives.
    scenario_file = tmp_path / "slow_fight.jsonl"
    scenario_lines = [
        {"msg": 10001, "details": {"taskchain": "Fight", "taskid": 1}, "delay_ms": 10},
        {
            "msg": 20001,
            "details": {"subtask": "StartButton2", "taskchain": "Fight"},
            "delay_ms": 5000,
        },
        {"msg": 10002, "details": {"taskchain": "Fight", "taskid": 1}, "delay_ms": 5000},
    ]
    scenario_file.write_text(
        "\n".join(json.dumps(row) for row in scenario_lines) + "\n",
        encoding="utf-8",
    )

    info_file = tmp_path / "running_info.json"
    helper = tmp_path / "run_daemon_with_task.py"
    helper.write_text(
        f"""\
import asyncio
import json
import sys
from pathlib import Path

from maacp.config import Settings
from maacp.daemon.app import build_app
from maacp.daemon.lifecycle import run_daemon
from maacp.instance.manager import InstanceManager
from maacp.runs.manager import RunManager
from maacp.runs.store import RunStore
from maacp.tasks.registry import build_default_registry

DATA_DIR = Path({str(isolated_data_dir)!r})
SCENARIO = {str(scenario_file)!r}
INFO_FILE = Path({str(info_file)!r})


class _InstRunDriver:
    def __init__(self, im: InstanceManager) -> None:
        self._im = im

    def get_instance(self, instance_id: str):
        return self._im.get(instance_id)

    async def start_task(
        self,
        instance_id: str,
        *,
        run_id: str,
        task_type: str,
        core_type: str,
        core_params: dict,
        started_at: str,
        on_event,
        on_crash,
    ) -> int:
        worker = await self._im.begin_run(instance_id, run_id=run_id, task_type=task_type)
        self._im.subscribe_events(
            instance_id,
            lambda _inst, frame: on_event(frame.msg, frame.details, frame.ts),
        )
        res = await worker.run(core_type, core_params)
        return res.task_id

    async def set_task_params(self, instance_id: str, *, task_id: int, params: dict) -> bool:
        worker = self._im.get_worker(instance_id)
        await worker.set_params(task_id, params)
        return True

    async def stop_task(self, instance_id: str) -> None:
        worker = self._im.get_worker(instance_id)
        await worker.stop()

    async def capture_cached_screenshot(self, instance_id: str):
        return None

    def mark_run_finished(self, instance_id: str, run_id: str, *, state: str, latest_refs=None):
        self._im.finish_run(instance_id, run_id=run_id, latest_refs=latest_refs)


def custom_app_factory(settings: Settings, *, mode: str = "daemon"):
    mcp, services = build_app(settings, mode=mode)
    im = InstanceManager(
        settings,
        services.paths,
        backend="fake:" + SCENARIO,
        enable_heartbeat=False,
    )
    store = RunStore(services.db, services.paths)
    rm = RunManager(
        driver=_InstRunDriver(im),
        registry=build_default_registry(),
        store=store,
        settings=settings,
        paths=services.paths,
        refs=services.refs,
        services=services,
    )
    im.bind_run_stopper(lambda run_id, timeout_s: rm.stop(run_id, timeout_s=timeout_s))
    services.instance_manager = im
    services.run_manager = rm

    # Schedule connecting the fake worker and starting a Fight run on the daemon loop.
    async def _boot_task():
        await asyncio.sleep(0.1)
        conn = await im.connect("127.0.0.1:16384", instance_id="mumu-16384")
        run_res = await rm.start("mumu-16384", "Fight", {{"stage": "1-7"}}, wait_s=0.1)
        INFO_FILE.write_text(
            json.dumps({{"worker_pid": conn["worker_pid"], "run_id": run_res["run_id"]}}),
            encoding="utf-8",
        )

    asyncio.get_running_loop().create_task(_boot_task())
    return mcp, services


settings = Settings.load(data_dir=DATA_DIR, env={{}})
raise SystemExit(
    run_daemon(
        settings,
        host="127.0.0.1",
        port=0,
        app_factory=custom_app_factory,
    )
)
""",
        encoding="utf-8",
    )

    # Pass "maacp daemon run" in argv so PID verification recognizes it as a real daemon.
    proc = subprocess.Popen(
        [sys.executable, str(helper), "maacp", "daemon", "run"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    worker_pid: int | None = None
    try:
        _wait_until(info_file.is_file, timeout_s=15.0)
        running_info = json.loads(info_file.read_text(encoding="utf-8"))
        worker_pid = int(running_info["worker_pid"])
        run_id = str(running_info["run_id"])
        assert psutil.pid_exists(worker_pid)

        # Call real `maacp daemon stop`
        r_stop = _run_cli(
            ["daemon", "stop", "--timeout", "15", "--data-dir", str(isolated_data_dir), "--json"],
            data_dir=isolated_data_dir,
        )
        assert r_stop.returncode == 0, f"stdout={r_stop.stdout}\nstderr={r_stop.stderr}"
        assert json.loads(r_stop.stdout)["stopped"] is True

        # Both worker and daemon must be completely gone
        _wait_until(lambda: not psutil.pid_exists(worker_pid), timeout_s=5.0)
        proc.wait(timeout=5.0)

        # Run summary persisted on disk and SQLite runs table records state == "stopped"
        summary_path = paths.run_record_dir(run_id) / "summary.json"
        assert summary_path.is_file()
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        assert isinstance(summary, dict)
        from maacp.runs.store import RunStore
        from maacp.store.db import Database

        db = Database(paths.db_file)
        try:
            rec = RunStore(db, paths).get_record(run_id)
            assert rec is not None
            assert rec.state == "stopped"
        finally:
            db.close()
        assert not paths.daemon_json.exists()
    finally:
        if proc.poll() is None:
            terminate_process_tree(proc.pid, grace_timeout_s=1.0)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=3.0)
        if worker_pid and psutil.pid_exists(worker_pid):
            terminate_process_tree(worker_pid, grace_timeout_s=1.0)

def test_stop_timeout_exit_code_5_and_force_kills_tree(
    isolated_data_dir: Path,
    tmp_path: Path,
) -> None:
    """When daemon ignores SIGTERM/HTTP shutdown, stop exits 5 and --force kills full tree."""
    paths = Paths.resolve(data_dir=isolated_data_dir, env={})
    paths.ensure_base_dirs()

    child_pid_file = tmp_path / "child_pid.txt"
    stubborn = tmp_path / "stubborn_daemon.py"
    stubborn.write_text(
        f"""\
import signal
import subprocess
import sys
import time
from pathlib import Path

if hasattr(signal, "SIGTERM"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)

child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
Path({str(child_pid_file)!r}).write_text(str(child.pid), encoding="utf-8")
try:
    time.sleep(60)
finally:
    child.kill()
""",
        encoding="utf-8",
    )

    proc = subprocess.Popen(
        [sys.executable, str(stubborn), "maacp", "daemon", "run"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    child_pid: int | None = None
    try:
        _wait_until(child_pid_file.is_file, timeout_s=5.0)
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        assert psutil.pid_exists(child_pid)

        state = DaemonStateFile(
            pid=proc.pid,
            create_time=psutil.Process(proc.pid).create_time(),
            exe=sys.executable,
            host="127.0.0.1",
            port=59998,
            mcp_url="http://127.0.0.1:59998/mcp",
            control_url="http://127.0.0.1:59998/control",
            token_file=str(paths.token_file),
            started_at="2026-12-19T10:00:00Z",
        )
        write_daemon_state(paths, state)
        write_token_file(paths.token_file, "unreachable-tok")

        # 1. Without --force -> exit code 5 (STOP_TIMEOUT) with hint
        r_timeout = _run_cli(
            ["daemon", "stop", "--timeout", "1", "--data-dir", str(isolated_data_dir)],
            data_dir=isolated_data_dir,
        )
        assert r_timeout.returncode == int(CliExitCode.STOP_TIMEOUT)
        assert "--force" in r_timeout.stderr

        # 2. With --force -> kills BOTH daemon and child process and cleans runtime files
        r_force = _run_cli(
            [
                "daemon",
                "stop",
                "--timeout",
                "1",
                "--force",
                "--data-dir",
                str(isolated_data_dir),
                "--json",
            ],
            data_dir=isolated_data_dir,
        )
        assert r_force.returncode == 0, r_force.stderr
        force_data = json.loads(r_force.stdout)
        assert force_data["forced"] is True
        proc.wait(timeout=5.0)
        _wait_until(lambda: not psutil.pid_exists(child_pid), timeout_s=5.0)
        assert not paths.daemon_json.exists()
        assert not paths.token_file.exists()
    finally:
        if proc.poll() is None:
            terminate_process_tree(proc.pid, grace_timeout_s=1.0)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=3.0)
        if child_pid and psutil.pid_exists(child_pid):
            terminate_process_tree(child_pid, grace_timeout_s=1.0)


def test_start_daemon_from_long_lived_parent_stops_fast_without_zombie(
    isolated_data_dir: Path,
) -> None:
    """M3 regression: long-lived parent calling start_daemon reaps daemon and stops within 5s."""
    settings = Settings.load(data_dir=isolated_data_dir, env={})
    paths = settings.paths

    started = start_daemon(settings, host="127.0.0.1", port=0, wait_timeout_s=20.0)
    pid = int(started["pid"])
    assert pid > 0
    assert psutil.pid_exists(pid)

    # Stop from another CLI process while this long-lived parent stays alive
    t0 = time.monotonic()
    r_stop = _run_cli(
        ["daemon", "stop", "--timeout", "10", "--data-dir", str(isolated_data_dir), "--json"],
        data_dir=isolated_data_dir,
        timeout=15.0,
    )
    elapsed = time.monotonic() - t0
    assert r_stop.returncode == 0, f"stdout={r_stop.stdout}\nstderr={r_stop.stderr}"
    stop_data = json.loads(r_stop.stdout)
    assert stop_data["stopped"] is True
    assert stop_data["pid"] == pid
    assert elapsed < 5.0, f"daemon stop took too long ({elapsed:.2f}s), possible zombie wait"

    # Background reaper thread in this parent process must reap the exited daemon (no zombie left)
    _wait_until(lambda: not psutil.pid_exists(pid), timeout_s=3.0)
    assert not paths.daemon_json.exists()


def test_wait_process_exit_treats_zombie_as_exited() -> None:
    """M3 regression: _wait_process_exit returns immediately when target process is a zombie."""
    # Spawn a short-lived child without calling wait() yet so it enters zombie state on POSIX
    child = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        proc = psutil.Process(child.pid)
        t0 = time.monotonic()
        exited = _wait_process_exit(proc, timeout_s=5.0)
        elapsed = time.monotonic() - t0
        assert exited is True
        assert elapsed < 2.0, f"_wait_process_exit blocked on zombie for {elapsed:.2f}s"
    finally:
        child.wait(timeout=5.0)
