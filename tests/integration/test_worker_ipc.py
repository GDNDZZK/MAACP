# SPDX-License-Identifier: AGPL-3.0-only
"""Integration tests for WorkerSupervisor / WorkerHandle over real subprocess IPC."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import psutil
import pytest

from maacp.core.enums import AsstMsg
from maacp.errors import ErrorCode, MaacpError
from maacp.paths import Paths
from maacp.worker.fake_scenarios import PNG_SIGNATURE, parse_png_dimensions
from maacp.worker.protocol import ConnectArgs, EventFrame, InitArgs
from maacp.worker.supervisor import CrashReason, WorkerCrashInfo, WorkerSupervisor


async def _wait_until(predicate, *, timeout_s: float = 10.0, interval_s: float = 0.05) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval_s)
    raise AssertionError(f"Condition not satisfied within {timeout_s}s")


def _assert_process_reaped(pid: int) -> None:
    """Verify `pid` is gone and NOT lingering as a zombie process."""
    if not psutil.pid_exists(pid):
        return
    try:
        proc = psutil.Process(pid)
        status = proc.status()
    except psutil.NoSuchProcess:
        return
    assert status != psutil.STATUS_ZOMBIE, f"Worker pid={pid} left behind as a zombie"
    pytest.fail(f"Worker pid={pid} is still alive (status={status})")


async def test_worker_ipc_full_lifecycle(maacp_paths: Paths) -> None:
    events: list[EventFrame] = []
    crashes: list[WorkerCrashInfo] = []

    supervisor = WorkerSupervisor(
        maacp_paths,
        default_backend="fake:default",
        heartbeat_interval_s=1.0,
        heartbeat_timeout_s=1.0,
    )
    try:
        handle = await supervisor.spawn(
            "ipc-test-1",
            on_event=events.append,
            on_crash=crashes.append,
        )
        assert handle.pid is not None
        worker_pid = handle.pid
        assert handle.is_alive
        assert psutil.pid_exists(worker_pid)

        # Ensure IPC authkey is NOT exposed in process argv.
        proc = psutil.Process(worker_pid)
        cmdline = " ".join(proc.cmdline())
        assert "maacp.worker.main" in cmdline
        assert "--instance ipc-test-1" in cmdline
        assert "MAACP_IPC_AUTHKEY" not in cmdline

        sock_path = handle.socket_path

        # 1. hello
        hello = await handle.hello()
        assert hello.pid == worker_pid
        assert "fake" in hello.core_version

        # 2. init + create + set_instance_options + connect
        user_dir = maacp_paths.core_user_dir("ipc-test-1")
        init_res = await handle.init(
            InitArgs(
                user_dir=str(user_dir),
                resource_dirs=[],
                static_options={"CpuOCR": "1"},
            )
        )
        assert init_res["user_dir"] == str(user_dir)
        assert (await handle.create())["created"] is True

        opt_res = await handle.set_instance_options({"TouchMode": "maatouch"})
        assert opt_res["options"]["TouchMode"] == "maatouch"

        conn_res = await handle.connect(
            ConnectArgs(adb_path="adb", address="127.0.0.1:16384", config="General")
        )
        assert conn_res.uuid == "fake-device-001"
        assert conn_res.resolution is not None
        assert (conn_res.resolution.w, conn_res.resolution.h) == (1280, 720)

        # Async ConnectionInfo / AsyncCallInfo events should arrive in strict seq order.
        await _wait_until(lambda: len(events) >= 3, timeout_s=5.0)
        seqs = [e.seq for e in events]
        assert seqs == sorted(seqs)
        assert any(
            e.msg == int(AsstMsg.ConnectionInfo) and e.details.get("what") == "ResolutionGot"
            for e in events
        )

        # 3. screencap (fresh & cached), click, back_to_home, log, status, ping
        meta_fresh, png_fresh = await handle.screencap(fresh=True)
        assert meta_fresh.format == "png"
        assert png_fresh.startswith(PNG_SIGNATURE)
        assert parse_png_dimensions(png_fresh) == (1280, 720)

        meta_cached, png_cached = await handle.screencap(fresh=False)
        assert meta_cached.bytes == len(png_cached)

        click_res = await handle.click(640, 360)
        assert click_res["x"] == 640 and click_res["y"] == 360

        home_res = await handle.back_to_home()
        assert home_res["ok"] is True

        log_res = await handle.log("INFO", "integration smoke")
        assert log_res["logged"] is True

        st = await handle.status()
        assert st.connected is True
        assert st.running is False

        pong = await handle.ping()
        assert pong["pong"] is True
        assert pong["pid"] == worker_pid

        # 4. Graceful shutdown: destroy -> close stdin -> reap -> unlink socket
        exit_code = await handle.shutdown(graceful=True)
        assert exit_code == 0
        assert not handle.is_alive
        assert crashes == []  # Graceful shutdown must not report a crash

        await _wait_until(lambda: not psutil.pid_exists(worker_pid), timeout_s=5.0)
        _assert_process_reaped(worker_pid)
        if sock_path is not None:
            assert not sock_path.exists()
        assert handle.log_path.is_file()
    finally:
        await supervisor.shutdown_all()


async def test_worker_ipc_concurrent_requests_correlated_by_id(maacp_paths: Paths) -> None:
    supervisor = WorkerSupervisor(
        maacp_paths,
        default_backend="fake:default",
        enable_heartbeat=False,
    )
    try:
        handle = await supervisor.spawn("ipc-concurrent")
        await handle.init(InitArgs(user_dir=str(maacp_paths.core_user_dir("ipc-concurrent"))))
        await handle.create()
        await handle.connect(ConnectArgs(adb_path="adb", address="127.0.0.1:16384"))

        hello_res, status_res, click_res, ping_res, cap_res = await asyncio.gather(
            handle.hello(),
            handle.status(),
            handle.click(120, 240),
            handle.ping(),
            handle.screencap(fresh=True),
        )
        assert hello_res.pid == handle.pid
        assert status_res.connected is True
        assert (click_res["x"], click_res["y"]) == (120, 240)
        assert ping_res["pong"] is True
        assert cap_res[1].startswith(PNG_SIGNATURE)
    finally:
        await supervisor.shutdown_all()


async def test_worker_ipc_heartbeat_hang_detection(maacp_paths: Paths) -> None:
    crashes: list[WorkerCrashInfo] = []
    crash_event = asyncio.Event()

    def _on_crash(info: WorkerCrashInfo) -> None:
        crashes.append(info)
        crash_event.set()

    supervisor = WorkerSupervisor(
        maacp_paths,
        default_backend="fake:hang_after=0",
        heartbeat_interval_s=0.15,
        heartbeat_timeout_s=0.15,
        heartbeat_max_failures=3,
    )
    try:
        handle = await supervisor.spawn("ipc-hang", on_crash=_on_crash)
        assert handle.pid is not None
        worker_pid = handle.pid
        sock_path = handle.socket_path

        await handle.init(InitArgs(user_dir=str(maacp_paths.core_user_dir("ipc-hang"))))
        await handle.create()
        await handle.connect(ConnectArgs(adb_path="adb", address="127.0.0.1:16384"))

        # Trigger run() -> FakeBackend latches hung state (blocks all subsequent pings).
        await handle.run("Fight", {})

        await asyncio.wait_for(crash_event.wait(), timeout=8.0)
        assert len(crashes) == 1
        assert crashes[0].reason == CrashReason.HEARTBEAT_TIMEOUT
        assert crashes[0].error_code == ErrorCode.CORE_CRASHED
        assert crashes[0].pid == worker_pid
        assert not handle.is_alive

        await _wait_until(lambda: not psutil.pid_exists(worker_pid), timeout_s=5.0)
        _assert_process_reaped(worker_pid)
        if sock_path is not None:
            assert not sock_path.exists()
    finally:
        await supervisor.shutdown_all()


async def test_worker_ipc_jsonl_scenario_and_error_propagation(
    maacp_paths: Paths,
    tmp_path: Path,
) -> None:
    scenario_file = tmp_path / "custom_fight.jsonl"
    lines = [
        {"msg": int(AsstMsg.TaskChainStart), "details": {"taskid": 1, "taskchain": "Fight"}},
        {
            "msg": int(AsstMsg.SubTaskExtraInfo),
            "details": {"what": "StageDrops", "details": {"stage": "1-7"}},
            "delay_ms": 10,
        },
        {"msg": int(AsstMsg.TaskChainCompleted), "details": {"taskid": 1, "taskchain": "Fight"}},
        {"msg": int(AsstMsg.AllTasksCompleted), "details": {"taskid": 1, "taskchain": "Fight"}},
    ]
    scenario_file.write_text(
        "\n".join(json.dumps(item) for item in lines) + "\n",
        encoding="utf-8",
    )

    events: list[EventFrame] = []
    supervisor = WorkerSupervisor(maacp_paths, enable_heartbeat=False)
    try:
        handle = await supervisor.spawn(
            "ipc-scenario",
            backend=f"fake:{scenario_file}",
            on_event=events.append,
        )
        await handle.init(InitArgs(user_dir=str(maacp_paths.core_user_dir("ipc-scenario"))))
        await handle.create()
        await handle.connect(ConnectArgs(adb_path="adb", address="127.0.0.1:16384"))
        run_res = await handle.run("Fight", {"stage": "1-7"})
        assert run_res.task_id == 1

        await _wait_until(
            lambda: any(e.msg == int(AsstMsg.AllTasksCompleted) for e in events),
            timeout_s=5.0,
        )
        assert any(
            e.msg == int(AsstMsg.SubTaskExtraInfo) and e.details.get("what") == "StageDrops"
            for e in events
        )

        # Verify worker-side MaacpError propagates cleanly across IPC.
        err_handle = await supervisor.spawn("ipc-append-fail", backend="fake:append_fail")
        await err_handle.init(InitArgs(user_dir=str(maacp_paths.core_user_dir("ipc-append-fail"))))
        await err_handle.create()
        await err_handle.connect(ConnectArgs(adb_path="adb", address="127.0.0.1:16384"))
        with pytest.raises(MaacpError) as exc_info:
            await err_handle.run("Fight", {})
        assert exc_info.value.code == ErrorCode.TASK_APPEND_FAILED
    finally:
        await supervisor.shutdown_all()


async def test_supervisor_cleanup_stale_sockets(maacp_paths: Paths) -> None:
    maacp_paths.ipc_dir.mkdir(parents=True, exist_ok=True)
    stale_sock = maacp_paths.ipc_dir / "w-stale-deadbeef.sock"
    stale_sock.write_text("", encoding="utf-8")
    assert stale_sock.exists()

    supervisor = WorkerSupervisor(
        maacp_paths,
        default_backend="fake:default",
        enable_heartbeat=False,
        cleanup_stale_ipc=True,
    )
    try:
        assert not stale_sock.exists()
        handle = await supervisor.spawn("ipc-sock-clean")
        pid = handle.pid
        assert pid is not None
        await supervisor.shutdown_all()
        await _wait_until(lambda: not psutil.pid_exists(pid), timeout_s=5.0)
        _assert_process_reaped(pid)
        assert list(maacp_paths.ipc_dir.glob("*.sock")) == []
    finally:
        await supervisor.shutdown_all()
