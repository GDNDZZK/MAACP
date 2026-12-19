# SPDX-License-Identifier: AGPL-3.0-only
"""Integration tests for InstanceManager three-state machine with real worker subprocesses."""

from __future__ import annotations

import asyncio
from typing import Any

import psutil
import pytest

from maacp.config import Settings
from maacp.core.enums import AsstMsg
from maacp.daemon.services import InstanceManagerProtocol
from maacp.errors import ErrorCode, MaacpError, WarningCode
from maacp.instance.manager import InstanceManager
from maacp.instance.state import DisconnectReason, InstanceState
from maacp.paths import Paths
from maacp.worker.protocol import WorkerOp


async def _wait_until(predicate, *, timeout_s: float = 10.0, interval_s: float = 0.05) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval_s)
    raise AssertionError(f"Condition not satisfied within {timeout_s}s")


def test_instance_manager_conforms_to_protocol(
    test_settings: Settings,
    maacp_paths: Paths,
) -> None:
    manager = InstanceManager(
        test_settings,
        maacp_paths,
        backend="fake:default",
        enable_heartbeat=False,
    )
    proto: InstanceManagerProtocol = manager
    assert isinstance(proto, InstanceManagerProtocol)


async def test_full_state_transitions_idempotent_connect_and_busy(
    test_settings: Settings,
    maacp_paths: Paths,
) -> None:
    manager = InstanceManager(
        test_settings,
        maacp_paths,
        backend="fake:default",
        enable_heartbeat=False,
    )
    try:
        # 1. Disconnected -> Idle with auto-derived instance_id
        res1 = await manager.connect("127.0.0.1:16384")
        assert res1["ok"] is True
        assert res1["instance_id"] == "mumu-16384"
        assert res1["state"] == InstanceState.IDLE.value
        assert res1["uuid"] == "fake-device-001"
        assert res1["resolution"] == {"w": 1280, "h": 720}
        assert res1["core_frame"] == {"w": 1280, "h": 720}
        assert isinstance(res1["worker_pid"], int)
        assert not manager.has_running()

        # 2. Idempotent connect to same instance_id & address keeps the same worker PID
        res2 = await manager.connect("127.0.0.1:16384", instance_id="mumu-16384")
        assert res2["ok"] is True
        assert res2["worker_pid"] == res1["worker_pid"]

        # 3. Same instance_id connected to a different address -> INSTANCE_EXISTS
        with pytest.raises(MaacpError) as exists_exc:
            await manager.connect("127.0.0.1:16416", instance_id="mumu-16384")
        assert exists_exc.value.code == ErrorCode.INSTANCE_EXISTS

        # 4. Idle -> Running via begin_run
        worker = await manager.begin_run("mumu-16384", run_id="run_01TEST", task_type="Fight")
        assert worker.pid == res1["worker_pid"]
        assert manager.has_running() is True
        assert manager.get("mumu-16384").state == InstanceState.RUNNING

        status_running = await manager.status(instance_id="mumu-16384")
        assert status_running["ok"] is True
        assert len(status_running["instances"]) == 1
        inst_st = status_running["instances"][0]
        assert inst_st["state"] == "Running"
        assert inst_st["run"]["run_id"] == "run_01TEST"
        assert inst_st["run"]["type"] == "Fight"

        # 5. Running rejects begin_run, connect, and non-force disconnect with BUSY{run_id}
        with pytest.raises(MaacpError) as busy_run:
            await manager.begin_run("mumu-16384", run_id="run_02TEST", task_type="Award")
        assert busy_run.value.code == ErrorCode.BUSY
        assert busy_run.value.details is not None
        assert busy_run.value.details["run_id"] == "run_01TEST"

        with pytest.raises(MaacpError) as busy_connect:
            await manager.connect("127.0.0.1:16384", instance_id="mumu-16384")
        assert busy_connect.value.code == ErrorCode.BUSY
        assert busy_connect.value.details is not None
        assert busy_connect.value.details["run_id"] == "run_01TEST"

        with pytest.raises(MaacpError) as busy_disc:
            await manager.disconnect("mumu-16384", force=False)
        assert busy_disc.value.code == ErrorCode.BUSY
        assert busy_disc.value.details is not None
        assert busy_disc.value.details["run_id"] == "run_01TEST"

        # 6. Running -> Idle via end_run
        await manager.end_run("mumu-16384", run_id="run_01TEST")
        assert manager.has_running() is False
        assert manager.get("mumu-16384").state == InstanceState.IDLE

        # 7. Idle -> Disconnected(USER) with forget=False keeps registry entry
        old_pid = res1["worker_pid"]
        disc1 = await manager.disconnect("mumu-16384", forget=False)
        assert disc1 == {"ok": True, "instance_id": "mumu-16384", "state": "Disconnected"}
        info_after = manager.get("mumu-16384")
        assert info_after.state == InstanceState.DISCONNECTED
        assert info_after.disconnected_reason == DisconnectReason.USER
        assert info_after.worker.pid is None
        await _wait_until(lambda: not psutil.pid_exists(old_pid), timeout_s=5.0)

        # 8. Reconnect + disconnect(forget=True) removes entry from registry
        res3 = await manager.connect("127.0.0.1:16384", instance_id="mumu-16384")
        assert res3["state"] == "Idle"
        await manager.disconnect("mumu-16384", forget=True)
        with pytest.raises(MaacpError) as not_found:
            manager.get("mumu-16384")
        assert not_found.value.code == ErrorCode.INSTANCE_NOT_FOUND
    finally:
        await manager.shutdown_all()


async def test_force_disconnect_while_running(
    test_settings: Settings,
    maacp_paths: Paths,
) -> None:
    stopped_runs: list[str] = []
    manager = InstanceManager(
        test_settings,
        maacp_paths,
        backend="fake:default",
        enable_heartbeat=False,
    )

    async def _fake_run_stopper(run_id: str, _timeout_s: float) -> None:
        stopped_runs.append(run_id)

    manager.bind_run_stopper(_fake_run_stopper)
    try:
        res = await manager.connect("127.0.0.1:16384", instance_id="force-disc")
        pid = res["worker_pid"]
        await manager.begin_run("force-disc", run_id="run_force_1", task_type="Roguelike")

        disc = await manager.disconnect("force-disc", force=True)
        assert disc["ok"] is True
        assert disc["state"] == "Disconnected"
        assert disc["stopped_run_id"] == "run_force_1"
        assert stopped_runs == ["run_force_1"]
        assert manager.has_running() is False
        await _wait_until(lambda: not psutil.pid_exists(pid), timeout_s=5.0)
    finally:
        await manager.shutdown_all()


async def test_connect_failed_and_unsupported_resolution(
    test_settings: Settings,
    maacp_paths: Paths,
) -> None:
    manager = InstanceManager(
        test_settings,
        maacp_paths,
        enable_heartbeat=False,
    )
    try:
        with pytest.raises(MaacpError) as fail_exc:
            await manager.connect(
                "127.0.0.1:16384",
                instance_id="bad-conn",
                backend="fake:connect_fail=ConnectFailed",
            )
        assert fail_exc.value.code == ErrorCode.CONNECT_FAILED
        assert fail_exc.value.details is not None
        assert fail_exc.value.details["what"] == "ConnectFailed"
        assert manager.get("bad-conn").state == InstanceState.DISCONNECTED
        assert manager.get("bad-conn").disconnected_reason == DisconnectReason.CONNECT_FAILED
        assert manager.get("bad-conn").worker.pid is None

        with pytest.raises(MaacpError) as res_exc:
            await manager.connect(
                "127.0.0.1:16384",
                instance_id="bad-res",
                backend="fake:connect_fail=UnsupportedResolution",
            )
        assert res_exc.value.code == ErrorCode.CONNECT_FAILED
        assert res_exc.value.details is not None
        assert res_exc.value.details["what"] == "UnsupportedResolution"
        assert manager.get("bad-res").state == InstanceState.DISCONNECTED
    finally:
        await manager.shutdown_all()


async def test_concurrent_connect_returns_busy_op_connect(
    test_settings: Settings,
    maacp_paths: Paths,
) -> None:
    manager = InstanceManager(
        test_settings,
        maacp_paths,
        backend="fake:slow_ms=400",
        enable_heartbeat=False,
    )
    try:
        first_task = asyncio.create_task(
            manager.connect("127.0.0.1:16384", instance_id="slow-inst")
        )
        # Wait until the first connect has marked the instance as connecting.
        await asyncio.sleep(0.05)

        with pytest.raises(MaacpError) as busy_exc:
            await manager.connect("127.0.0.1:16384", instance_id="slow-inst")
        assert busy_exc.value.code == ErrorCode.BUSY
        assert busy_exc.value.details is not None
        assert busy_exc.value.details["op"] == "connect"

        first_res = await first_task
        assert first_res["ok"] is True
        assert first_res["state"] == "Idle"
    finally:
        await manager.shutdown_all()


async def test_mark_all_stale_and_restart_stale_workers(
    test_settings: Settings,
    maacp_paths: Paths,
) -> None:
    manager = InstanceManager(
        test_settings,
        maacp_paths,
        backend="fake:default",
        enable_heartbeat=False,
    )
    try:
        res_a = await manager.connect("127.0.0.1:16384", instance_id="inst-a")
        res_b = await manager.connect("127.0.0.1:16416", instance_id="inst-b")
        pid_a_before = res_a["worker_pid"]
        pid_b_before = res_b["worker_pid"]

        await manager.begin_run("inst-b", run_id="run_stale_1", task_type="Fight")

        manager.mark_all_stale()
        assert manager.get("inst-a").worker.stale is True
        assert manager.get("inst-b").worker.stale is True

        # Idempotent connect on a stale Idle instance emits CORE_STALE warning.
        idem = await manager.connect("127.0.0.1:16384", instance_id="inst-a")
        assert any(w["code"] == WarningCode.CORE_STALE.value for w in idem["warnings"])

        # restart_stale_workers restarts Idle inst-a and skips Running inst-b.
        report = await manager.restart_stale_workers()
        assert report["restarted"] == ["inst-a"]
        assert report["skipped_running"] == ["inst-b"]
        assert report["failed"] == {}

        info_a = manager.get("inst-a")
        assert info_a.state == InstanceState.IDLE
        assert info_a.worker.stale is False
        assert info_a.worker.restarts == 1
        assert info_a.worker.pid is not None
        assert info_a.worker.pid != pid_a_before

        info_b = manager.get("inst-b")
        assert info_b.state == InstanceState.RUNNING
        assert info_b.worker.stale is True
        assert info_b.worker.pid == pid_b_before

        await _wait_until(lambda: not psutil.pid_exists(pid_a_before), timeout_s=5.0)
    finally:
        await manager.shutdown_all()


async def test_connection_info_disconnect_transitions_to_device_disconnected(
    test_settings: Settings,
    maacp_paths: Paths,
) -> None:
    lifecycle_events: list[tuple[str, DisconnectReason, dict[str, Any]]] = []
    disconnected_flag = asyncio.Event()

    def _on_lifecycle(inst_id: str, reason: DisconnectReason, details: dict[str, Any]) -> None:
        lifecycle_events.append((inst_id, reason, details))
        if reason == DisconnectReason.DEVICE_DISCONNECTED:
            disconnected_flag.set()

    manager = InstanceManager(
        test_settings,
        maacp_paths,
        backend="fake:disconnect_after=1,slow_ms=30",
        enable_heartbeat=False,
    )
    manager.subscribe_lifecycle("disc-inst", _on_lifecycle)
    try:
        res = await manager.connect("127.0.0.1:16384", instance_id="disc-inst")
        old_pid = res["worker_pid"]

        async with manager.event_stream("disc-inst") as stream:
            await manager.begin_run("disc-inst", run_id="run_disc_1", task_type="Fight")
            await manager.send_worker_op("disc-inst", WorkerOp.RUN, {"type": "Fight", "params": {}})

            await asyncio.wait_for(disconnected_flag.wait(), timeout=5.0)

            # Collect frames emitted into the stream and verify ConnectionInfo.Disconnect arrived.
            seen_disconnect_frame = False
            while not stream.queue.empty():
                frame = stream.queue.get_nowait()
                if (
                    frame is not None
                    and frame.msg == int(AsstMsg.ConnectionInfo)
                    and frame.details.get("what") == "Disconnect"
                ):
                    seen_disconnect_frame = True
            assert seen_disconnect_frame

        info = manager.get("disc-inst")
        assert info.state == InstanceState.DISCONNECTED
        assert info.disconnected_reason == DisconnectReason.DEVICE_DISCONNECTED
        assert info.run is None
        assert info.worker.pid is None
        assert not manager.has_running()

        assert len(lifecycle_events) == 1
        assert lifecycle_events[0][0] == "disc-inst"
        assert lifecycle_events[0][1] == DisconnectReason.DEVICE_DISCONNECTED
        assert lifecycle_events[0][2]["run_id"] == "run_disc_1"

        await _wait_until(lambda: not psutil.pid_exists(old_pid), timeout_s=5.0)
        # Ensure device disconnect does NOT auto-reconnect.
        await asyncio.sleep(0.3)
        assert manager.get("disc-inst").state == InstanceState.DISCONNECTED
    finally:
        await manager.shutdown_all()


async def test_discover_merges_registered_instance_metadata(
    test_settings: Settings,
    maacp_paths: Paths,
) -> None:
    async def _fake_discover(**_kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "adb": {"path": "/usr/bin/adb", "version": "1.0.41", "source": "PATH"},
            "devices": [
                {
                    "address": "127.0.0.1:16384",
                    "state": "device",
                    "model": "MuMu",
                    "emulator": "MuMuEmulator12",
                    "suggested": {"config": "General", "touch_mode": "maatouch"},
                },
                {
                    "address": "127.0.0.1:16416",
                    "state": "tcp_open",
                    "model": "MuMu",
                    "emulator": "MuMuEmulator12",
                    "suggested": {"config": "General", "touch_mode": "maatouch"},
                },
            ],
            "available_configs": ["General"],
            "core_installed": True,
        }

    manager = InstanceManager(
        test_settings,
        maacp_paths,
        backend="fake:default",
        discover_fn=_fake_discover,
        enable_heartbeat=False,
    )
    try:
        await manager.connect("127.0.0.1:16384")
        disc = await manager.discover()
        assert disc["ok"] is True
        by_addr = {d["address"]: d for d in disc["devices"]}
        assert by_addr["127.0.0.1:16384"]["instance_id"] == "mumu-16384"
        assert by_addr["127.0.0.1:16384"]["instance_state"] == "Idle"
        assert "instance_id" not in by_addr["127.0.0.1:16416"]
        assert len(disc["registered_instances"]) == 1
        assert disc["registered_instances"][0]["instance_id"] == "mumu-16384"
    finally:
        await manager.shutdown_all()
