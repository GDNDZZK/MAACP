# SPDX-License-Identifier: AGPL-3.0-only
"""Integration tests for worker crash detection, CORE_CRASHED, and auto_reconnect."""

from __future__ import annotations

import asyncio
from typing import Any

import psutil

from maacp.config import Settings
from maacp.instance.manager import InstanceManager
from maacp.instance.state import DisconnectReason, InstanceState
from maacp.paths import Paths
from maacp.worker.protocol import WorkerOp


async def _wait_until(predicate, *, timeout_s: float = 12.0, interval_s: float = 0.05) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval_s)
    raise AssertionError(f"Condition not satisfied within {timeout_s}s")


async def test_crash_after_recovers_to_idle_with_auto_reconnect(
    test_settings: Settings,
    maacp_paths: Paths,
) -> None:
    lifecycle_events: list[tuple[str, DisconnectReason, dict[str, Any]]] = []
    crash_seen = asyncio.Event()

    def _on_lifecycle(inst_id: str, reason: DisconnectReason, details: dict[str, Any]) -> None:
        lifecycle_events.append((inst_id, reason, details))
        if reason == DisconnectReason.CORE_CRASHED:
            crash_seen.set()

    manager = InstanceManager(
        test_settings,
        maacp_paths,
        backend="fake:crash_after=1,slow_ms=40",
        enable_heartbeat=False,
        auto_reconnect_backoff_s=0.05,
    )
    manager.subscribe_lifecycle("crash-inst", _on_lifecycle)
    try:
        res = await manager.connect(
            "127.0.0.1:16384",
            instance_id="crash-inst",
            auto_reconnect=True,
        )
        old_pid = res["worker_pid"]
        assert isinstance(old_pid, int)

        await manager.begin_run("crash-inst", run_id="run_crash_1", task_type="Fight")
        await manager.send_worker_op("crash-inst", WorkerOp.RUN, {"type": "Fight", "params": {}})

        # 1. Worker crashes via os._exit(139) -> CORE_CRASHED reported
        await asyncio.wait_for(crash_seen.wait(), timeout=8.0)
        assert len(lifecycle_events) == 1
        inst_id, reason, details = lifecycle_events[0]
        assert inst_id == "crash-inst"
        assert reason == DisconnectReason.CORE_CRASHED
        assert details["exit_code"] == 139
        assert details["run_id"] == "run_crash_1"
        assert details["auto_reconnect_scheduled"] is True

        # 2. Auto-reconnect spawns a fresh worker and returns instance to Idle (run NOT resumed)
        await _wait_until(
            lambda: manager.get("crash-inst").state == InstanceState.IDLE,
            timeout_s=10.0,
        )
        info = manager.get("crash-inst")
        assert info.state == InstanceState.IDLE
        assert info.disconnected_reason is None
        assert info.run is None
        assert info.worker.restarts == 1
        assert info.worker.pid is not None
        assert info.worker.pid != old_pid
        assert not manager.has_running()

        # Verify old worker is reaped and new worker responds over IPC.
        await _wait_until(lambda: not psutil.pid_exists(old_pid), timeout_s=5.0)
        pong = await manager.send_worker_op("crash-inst", WorkerOp.PING, {})
        assert pong.ok is True
        assert pong.result is not None
        assert pong.result["pid"] == info.worker.pid
    finally:
        await manager.shutdown_all()


async def test_crash_with_auto_reconnect_disabled_stays_disconnected(
    test_settings: Settings,
    maacp_paths: Paths,
) -> None:
    crash_seen = asyncio.Event()

    def _on_lifecycle(_inst_id: str, reason: DisconnectReason, _details: dict[str, Any]) -> None:
        if reason == DisconnectReason.CORE_CRASHED:
            crash_seen.set()

    manager = InstanceManager(
        test_settings,
        maacp_paths,
        backend="fake:crash_after=1,slow_ms=40",
        enable_heartbeat=False,
        auto_reconnect_backoff_s=0.05,
    )
    manager.subscribe_lifecycle("no-reconn", _on_lifecycle)
    try:
        await manager.connect(
            "127.0.0.1:16384",
            instance_id="no-reconn",
            auto_reconnect=False,
        )
        await manager.begin_run("no-reconn", run_id="run_no_reconn", task_type="Fight")
        await manager.send_worker_op("no-reconn", WorkerOp.RUN, {"type": "Fight", "params": {}})

        await asyncio.wait_for(crash_seen.wait(), timeout=8.0)
        await asyncio.sleep(0.3)

        info = manager.get("no-reconn")
        assert info.state == InstanceState.DISCONNECTED
        assert info.disconnected_reason == DisconnectReason.CORE_CRASHED
        assert info.worker.pid is None
        assert info.worker.restarts == 0
    finally:
        await manager.shutdown_all()


async def test_auto_reconnect_circuit_breaker_max_3_in_10_minutes(
    test_settings: Settings,
    maacp_paths: Paths,
) -> None:
    clock = [1000.0]
    crash_records: list[dict[str, Any]] = []

    def _on_lifecycle(_inst_id: str, reason: DisconnectReason, details: dict[str, Any]) -> None:
        if reason == DisconnectReason.CORE_CRASHED:
            crash_records.append(details)

    manager = InstanceManager(
        test_settings,
        maacp_paths,
        backend="fake:crash_after=1,slow_ms=40",
        enable_heartbeat=False,
        auto_reconnect_window_s=600.0,
        auto_reconnect_max_attempts=3,
        auto_reconnect_backoff_s=0.05,
        clock_fn=lambda: clock[0],
    )
    manager.subscribe_lifecycle("breaker-inst", _on_lifecycle)
    try:
        await manager.connect(
            "127.0.0.1:16384",
            instance_id="breaker-inst",
            auto_reconnect=True,
        )

        # Crashes #1, #2, #3 within 10 minutes each auto-reconnect back to Idle.
        for attempt in range(1, 4):
            clock[0] += 30.0  # 30s apart, well inside 600s window
            prev_pid = manager.get("breaker-inst").worker.pid
            await manager.begin_run(
                "breaker-inst",
                run_id=f"run_cb_{attempt}",
                task_type="Fight",
            )
            await manager.send_worker_op(
                "breaker-inst",
                WorkerOp.RUN,
                {"type": "Fight", "params": {}},
            )
            await _wait_until(
                lambda expected=attempt: (
                    manager.get("breaker-inst").state == InstanceState.IDLE
                    and manager.get("breaker-inst").worker.restarts == expected
                ),
                timeout_s=12.0,
            )
            assert crash_records[-1]["auto_reconnect_scheduled"] is True
            assert manager.get("breaker-inst").worker.pid != prev_pid

        # Crash #4 inside the same 10-minute window trips the circuit breaker.
        clock[0] += 30.0
        await manager.begin_run("breaker-inst", run_id="run_cb_4", task_type="Fight")
        await manager.send_worker_op(
            "breaker-inst",
            WorkerOp.RUN,
            {"type": "Fight", "params": {}},
        )
        await _wait_until(lambda: len(crash_records) == 4, timeout_s=8.0)
        assert crash_records[3]["auto_reconnect_scheduled"] is False

        # Wait briefly to confirm no 4th auto-reconnect happens.
        await asyncio.sleep(0.35)
        info = manager.get("breaker-inst")
        assert info.state == InstanceState.DISCONNECTED
        assert info.disconnected_reason == DisconnectReason.CORE_CRASHED
        assert info.worker.pid is None
        assert info.worker.restarts == 3

        # Advancing clock past 10 minutes clears the sliding window for subsequent crashes.
        clock[0] += 601.0
        await manager.connect(
            "127.0.0.1:16384",
            instance_id="breaker-inst",
            auto_reconnect=True,
        )
        await manager.begin_run("breaker-inst", run_id="run_cb_5", task_type="Fight")
        await manager.send_worker_op(
            "breaker-inst",
            WorkerOp.RUN,
            {"type": "Fight", "params": {}},
        )
        await _wait_until(
            lambda: (
                manager.get("breaker-inst").state == InstanceState.IDLE
                and manager.get("breaker-inst").worker.restarts == 4
            ),
            timeout_s=12.0,
        )
        assert crash_records[4]["auto_reconnect_scheduled"] is True
    finally:
        await manager.shutdown_all()


async def test_heartbeat_timeout_triggers_core_crashed_and_auto_reconnect(
    test_settings: Settings,
    maacp_paths: Paths,
) -> None:
    crash_details: list[dict[str, Any]] = []

    def _on_lifecycle(_inst_id: str, reason: DisconnectReason, details: dict[str, Any]) -> None:
        if reason == DisconnectReason.CORE_CRASHED:
            crash_details.append(details)

    manager = InstanceManager(
        test_settings,
        maacp_paths,
        backend="fake:hang_after=0",
        heartbeat_interval_s=0.15,
        heartbeat_timeout_s=0.15,
        heartbeat_max_failures=3,
        enable_heartbeat=True,
        auto_reconnect_backoff_s=0.05,
    )
    manager.subscribe_lifecycle("hang-inst", _on_lifecycle)
    try:
        res = await manager.connect(
            "127.0.0.1:16384",
            instance_id="hang-inst",
            auto_reconnect=True,
        )
        hung_pid = res["worker_pid"]
        await manager.begin_run("hang-inst", run_id="run_hang_1", task_type="Fight")
        await manager.send_worker_op("hang-inst", WorkerOp.RUN, {"type": "Fight", "params": {}})

        await _wait_until(
            lambda: (
                len(crash_details) >= 1
                and manager.get("hang-inst").state == InstanceState.IDLE
                and manager.get("hang-inst").worker.restarts == 1
            ),
            timeout_s=12.0,
        )
        assert crash_details[0]["crash_reason"] == "heartbeat_timeout"
        assert manager.get("hang-inst").worker.pid != hung_pid
        await _wait_until(lambda: not psutil.pid_exists(hung_pid), timeout_s=5.0)
    finally:
        await manager.shutdown_all()
