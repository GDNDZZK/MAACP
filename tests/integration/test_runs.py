# SPDX-License-Identifier: AGPL-3.0-only
"""Full-stack integration tests for RunManager + InstanceManagerRunDriver + real worker subprocess.

Exercises real `InstanceManager`, real worker subprocesses (`FakeBackend`), real
`InstanceManagerRunDriver`, and real `RunManager` with all 20 registered TaskSpecs.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from maacp.config import Settings
from maacp.daemon.app import InstanceManagerRunDriver
from maacp.errors import ErrorCode, MaacpError, WarningCode
from maacp.instance.manager import InstanceManager
from maacp.instance.state import InstanceState
from maacp.paths import Paths
from maacp.runs.manager import RunManager
from maacp.runs.store import RunStore
from maacp.store.db import Database
from maacp.store.refs import RefStore
from maacp.tasks.registry import build_default_registry


def _write_scenario(path: Path, lines: list[dict[str, Any]]) -> Path:
    path.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in lines) + "\n",
        encoding="utf-8",
    )
    return path


def _make_stack(
    *,
    settings: Settings,
    paths: Paths,
    db: Database,
    refs: RefStore,
    backend: str,
    auto_reconnect: bool = False,
) -> tuple[InstanceManager, RunManager]:
    instance_manager = InstanceManager(
        settings,
        paths,
        backend=backend,
        enable_heartbeat=False,
        auto_reconnect_max_attempts=3 if auto_reconnect else 0,
    )
    registry = build_default_registry(strict=True)
    run_store = RunStore(db, paths)
    driver = InstanceManagerRunDriver(instance_manager)
    run_manager = RunManager(
        driver=driver,
        registry=registry,
        store=run_store,
        settings=settings,
        paths=paths,
        refs=refs,
    )

    async def _stop_cb(run_id: str, timeout_s: float) -> dict[str, Any]:
        return await run_manager.stop(run_id, timeout_s=timeout_s)

    instance_manager.bind_run_stopper(_stop_cb)
    return instance_manager, run_manager


def _slow_fight_scenario_lines(*, delay_ms: int = 150) -> list[dict[str, Any]]:
    return [
        {"msg": 10001, "details": {"taskid": 1, "taskchain": "Fight"}, "delay_ms": 0},
        {
            "msg": 20001,
            "details": {
                "taskid": 1,
                "taskchain": "Fight",
                "subtask": "ProcessTask",
                "class": "ProcessTask",
                "details": {"task": "StartButton2", "exec_times": 1},
            },
            "delay_ms": delay_ms,
        },
        {
            "msg": 20003,
            "details": {
                "taskid": 1,
                "taskchain": "Fight",
                "what": "StageDrops",
                "details": {
                    "stage": {"stageCode": "1-7", "stageId": "main_01-07"},
                    "stars": 3,
                    "cur_times": 1,
                    "drops": [{"itemId": "30012", "itemName": "固源岩", "quantity": 2}],
                    "stats": [
                        {
                            "itemId": "30012",
                            "itemName": "固源岩",
                            "quantity": 2,
                            "addQuantity": 2,
                        }
                    ],
                },
            },
            "delay_ms": delay_ms,
        },
        {
            "msg": 20001,
            "details": {
                "taskid": 1,
                "taskchain": "Fight",
                "subtask": "ProcessTask",
                "class": "ProcessTask",
                "details": {"task": "StartButton2", "exec_times": 2},
            },
            "delay_ms": delay_ms,
        },
        {
            "msg": 20003,
            "details": {
                "taskid": 1,
                "taskchain": "Fight",
                "what": "StageDrops",
                "details": {
                    "stage": {"stageCode": "1-7", "stageId": "main_01-07"},
                    "stars": 3,
                    "cur_times": 2,
                    "drops": [{"itemId": "30012", "itemName": "固源岩", "quantity": 1}],
                    "stats": [
                        {
                            "itemId": "30012",
                            "itemName": "固源岩",
                            "quantity": 3,
                            "addQuantity": 1,
                        }
                    ],
                },
            },
            "delay_ms": delay_ms,
        },
        {"msg": 10002, "details": {"taskid": 1, "taskchain": "Fight"}, "delay_ms": delay_ms},
        {"msg": 3, "details": {"taskid": 1, "taskchain": "Fight"}, "delay_ms": 0},
    ]


# ---------------------------------------------------------------------------
# 1. Synchronous Completion & Sequential Runs
# ---------------------------------------------------------------------------


async def test_run_sync_completion_and_sequential_runs(
    test_settings: Settings,
    maacp_paths: Paths,
    test_db: Database,
    ref_store: RefStore,
) -> None:
    im, rm = _make_stack(
        settings=test_settings,
        paths=maacp_paths,
        db=test_db,
        refs=ref_store,
        backend="fake:Fight/success",
    )
    try:
        await im.connect("127.0.0.1:16384", instance_id="inst-sync")

        res = await rm.start(
            "inst-sync",
            "Fight",
            {"stage": "1-7", "times": 2, "medicine": 1},
            wait_s=10.0,
        )
        assert res["ok"] is True
        assert res["done"] is True
        assert res["state"] == "succeeded"
        assert res["summary"] is not None
        assert res["summary"]["common"]["status"] == "succeeded"
        fight_sum = res["summary"]["Fight"]
        assert fight_sum["stage"]["code"] == "1-7"
        assert fight_sum["runs"] == 2
        assert fight_sum["medicine_used"] == 1
        assert fight_sum["drops_total"][0]["item_id"] == "30012"
        assert fight_sum["drops_total"][0]["quantity"] == 3

        # Instance must already be back to Idle for immediate back-to-back runs
        assert im.get("inst-sync").state == InstanceState.IDLE

        res2 = await rm.start("inst-sync", "Fight", {"stage": "1-7", "times": 2}, wait_s=10.0)
        assert res2["done"] is True
        assert res2["state"] == "succeeded"
        assert res2["run_id"] != res["run_id"]
    finally:
        await im.shutdown_all()


# ---------------------------------------------------------------------------
# 2. Async Handoff + run_wait (timeout_s=0, since_seq, return_on_event, raw)
# ---------------------------------------------------------------------------


async def test_run_async_handoff_and_wait_modes(
    tmp_path: Path,
    test_settings: Settings,
    maacp_paths: Paths,
    test_db: Database,
    ref_store: RefStore,
) -> None:
    scenario = _write_scenario(
        tmp_path / "slow_fight.jsonl",
        _slow_fight_scenario_lines(delay_ms=120),
    )
    im, rm = _make_stack(
        settings=test_settings,
        paths=maacp_paths,
        db=test_db,
        refs=ref_store,
        backend=f"fake:{scenario}",
    )
    try:
        await im.connect("127.0.0.1:16384", instance_id="inst-async")

        # wait_s=0 returns immediately as running
        started = await rm.start("inst-async", "Fight", {"stage": "1-7", "times": 2}, wait_s=0.0)
        assert started["ok"] is True
        assert started["done"] is False
        assert started["state"] == "running"
        run_id = started["run_id"]

        # Running instance rejects concurrent maa_run with BUSY{run_id}
        with pytest.raises(MaacpError) as busy_exc:
            await rm.start("inst-async", "Award", {}, wait_s=1.0)
        assert busy_exc.value.code == ErrorCode.BUSY
        assert busy_exc.value.details is not None
        assert busy_exc.value.details["run_id"] == run_id

        # Non-blocking poll (timeout_s=0)
        poll0 = await rm.wait(run_id, timeout_s=0.0, since_seq=0)
        assert poll0["run_id"] == run_id
        cursor = poll0["next_seq"]

        # return_on_event wakes up as soon as any new semantic event arrives
        ev_wait = await rm.wait(
            run_id,
            timeout_s=5.0,
            since_seq=cursor,
            return_on_event=True,
        )
        assert ev_wait["next_seq"] >= cursor
        cursor = ev_wait["next_seq"]

        # Wait to completion and fetch incremental events + raw AsstMsg
        final = await rm.wait(run_id, timeout_s=10.0, since_seq=cursor, include_raw=True)
        assert final["done"] is True
        assert final["state"] == "succeeded"
        assert final["summary"]["Fight"]["runs"] == 2
        assert "raw_events" in final
        assert isinstance(final["raw_events"], list)

        # Query after completion with since_seq=0 returns full semantic + raw events
        replay = await rm.wait(run_id, timeout_s=0.0, since_seq=0, include_raw=True)
        assert replay["done"] is True
        assert len(replay["events"]) >= 2
        assert len(replay["raw_events"]) >= 5
        # Persisted NDJSON events and log readable
        ndjson = rm.read_events(run_id, since=0, raw=False)
        assert "fight.drops" in ndjson
        assert rm.read_log(run_id)
    finally:
        await im.shutdown_all()


# ---------------------------------------------------------------------------
# 3. run_update_params: Mutable Merge vs Immutable Rejection
# ---------------------------------------------------------------------------


async def test_run_update_params_mutable_and_immutable(
    tmp_path: Path,
    test_settings: Settings,
    maacp_paths: Paths,
    test_db: Database,
    ref_store: RefStore,
) -> None:
    scenario = _write_scenario(
        tmp_path / "update_fight.jsonl",
        _slow_fight_scenario_lines(delay_ms=250),
    )
    im, rm = _make_stack(
        settings=test_settings,
        paths=maacp_paths,
        db=test_db,
        refs=ref_store,
        backend=f"fake:{scenario}",
    )
    try:
        await im.connect("127.0.0.1:16384", instance_id="inst-upd")
        started = await rm.start(
            "inst-upd",
            "Fight",
            {"stage": "1-7", "times": 5, "medicine": 1},
            wait_s=0.0,
        )
        run_id = started["run_id"]

        # Mutable field update merges into FULL params
        upd = await rm.update_params(run_id, {"times": 10, "medicine": 2})
        assert upd["ok"] is True
        assert upd["changed"] == ["medicine", "times"]
        assert upd["params"]["stage"] == "1-7"
        assert upd["params"]["times"] == 10
        assert upd["params"]["medicine"] == 2

        # Immutable field `stage` is rejected with PARAM_NOT_MUTABLE
        with pytest.raises(MaacpError) as imm_exc:
            await rm.update_params(run_id, {"stage": "CE-6"})
        assert imm_exc.value.code == ErrorCode.PARAM_NOT_MUTABLE
        assert imm_exc.value.details is not None
        assert "stage" in imm_exc.value.details["fields"]

        # Wait to completion; subsequent update raises RUN_NOT_ACTIVE
        done = await rm.wait(run_id, timeout_s=10.0)
        assert done["done"] is True

        with pytest.raises(MaacpError) as inactive_exc:
            await rm.update_params(run_id, {"times": 1})
        assert inactive_exc.value.code == ErrorCode.RUN_NOT_ACTIVE
    finally:
        await im.shutdown_all()


# ---------------------------------------------------------------------------
# 4. run_stop & disconnect(force=True)
# ---------------------------------------------------------------------------


async def test_run_stop_and_force_disconnect(
    tmp_path: Path,
    test_settings: Settings,
    maacp_paths: Paths,
    test_db: Database,
    ref_store: RefStore,
) -> None:
    scenario = _write_scenario(
        tmp_path / "stoppable_fight.jsonl",
        _slow_fight_scenario_lines(delay_ms=1000),
    )
    im, rm = _make_stack(
        settings=test_settings,
        paths=maacp_paths,
        db=test_db,
        refs=ref_store,
        backend=f"fake:{scenario}",
    )
    try:
        await im.connect("127.0.0.1:16384", instance_id="inst-stop")

        started = await rm.start("inst-stop", "Fight", {"stage": "1-7", "times": 99}, wait_s=0.0)
        run_id = started["run_id"]

        stopped = await rm.stop(run_id, timeout_s=10.0)
        assert stopped["ok"] is True
        assert stopped["state"] == "stopped"
        assert stopped["summary"]["common"]["status"] == "stopped"
        assert im.get("inst-stop").state == InstanceState.IDLE

        # Stopping an already finished run is idempotent
        stopped_again = await rm.stop(run_id, timeout_s=5.0)
        assert stopped_again["state"] == "stopped"

        # Start another slow run and call disconnect(force=True) -> invokes bind_run_stopper cleanly
        started2 = await rm.start("inst-stop", "Fight", {"stage": "1-7", "times": 99}, wait_s=0.0)
        run_id_2 = started2["run_id"]
        disc = await im.disconnect("inst-stop", force=True)
        assert disc["ok"] is True
        assert disc["state"] == "Disconnected"
        assert disc["stopped_run_id"] == run_id_2
        assert rm.get_run(run_id_2)["state"] == "stopped"
    finally:
        await im.shutdown_all()


# ---------------------------------------------------------------------------
# 5. Non-blocking Policy Warnings (Fight.stone=1 & Custom.GachaOnce)
# ---------------------------------------------------------------------------


async def test_policy_warnings_stone_and_gacha_non_blocking(
    test_settings: Settings,
    maacp_paths: Paths,
    test_db: Database,
    ref_store: RefStore,
) -> None:
    im, rm = _make_stack(
        settings=test_settings,
        paths=maacp_paths,
        db=test_db,
        refs=ref_store,
        backend="fake:default",
    )
    try:
        await im.connect("127.0.0.1:16384", instance_id="inst-policy")

        fight_res = await rm.start(
            "inst-policy",
            "Fight",
            {"stage": "1-7", "stone": 1, "times": 1},
            wait_s=10.0,
        )
        assert fight_res["ok"] is True
        assert fight_res["done"] is True
        assert fight_res["state"] == "succeeded"
        fight_warn_codes = {w["code"] for w in fight_res["warnings"]}
        assert WarningCode.STONE_USE_REQUESTED.value in fight_warn_codes

        gacha_res = await rm.start(
            "inst-policy",
            "Custom",
            {"task_names": ["GachaOnce"]},
            wait_s=10.0,
        )
        assert gacha_res["ok"] is True
        assert gacha_res["done"] is True
        assert gacha_res["state"] == "succeeded"
        gacha_warn_codes = {w["code"] for w in gacha_res["warnings"]}
        assert WarningCode.GACHA_REQUESTED.value in gacha_warn_codes
        assert gacha_res["summary"]["Custom"]["gacha_requested"] is True
    finally:
        await im.shutdown_all()


# ---------------------------------------------------------------------------
# 6. Worker Crash During Run -> state="crashed"
# ---------------------------------------------------------------------------


async def test_worker_crash_marks_run_crashed(
    tmp_path: Path,
    test_settings: Settings,
    maacp_paths: Paths,
    test_db: Database,
    ref_store: RefStore,
) -> None:
    scenario = _write_scenario(
        tmp_path / "crash_fight.jsonl",
        [
            {"directive": "crash_after", "arg": 2},
            {"msg": 10001, "details": {"taskid": 1, "taskchain": "Fight"}, "delay_ms": 20},
            {
                "msg": 20001,
                "details": {
                    "taskid": 1,
                    "taskchain": "Fight",
                    "subtask": "ProcessTask",
                    "class": "ProcessTask",
                    "details": {"task": "StartButton2", "exec_times": 1},
                },
                "delay_ms": 50,
            },
            {"msg": 10002, "details": {"taskid": 1, "taskchain": "Fight"}, "delay_ms": 500},
            {"msg": 3, "details": {"taskid": 1, "taskchain": "Fight"}, "delay_ms": 0},
        ],
    )
    im, rm = _make_stack(
        settings=test_settings,
        paths=maacp_paths,
        db=test_db,
        refs=ref_store,
        backend=f"fake:{scenario}",
        auto_reconnect=False,
    )
    try:
        await im.connect("127.0.0.1:16384", instance_id="inst-crash", auto_reconnect=False)

        res = await rm.start("inst-crash", "Fight", {"stage": "1-7"}, wait_s=10.0)
        assert res["ok"] is True
        assert res["done"] is True
        assert res["state"] == "crashed"
        assert res["summary"]["common"]["status"] == "crashed"
        error_whats = {e.get("what") for e in res["summary"]["common"]["errors"]}
        assert "CORE_CRASHED" in error_whats
        assert im.get("inst-crash").state == InstanceState.DISCONNECTED
    finally:
        await im.shutdown_all()
