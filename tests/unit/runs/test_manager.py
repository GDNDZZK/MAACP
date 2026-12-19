# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for `maacp.runs.manager` (`RunManager` lifecycle, wait, stop, update_params)."""

from __future__ import annotations

import asyncio

import pytest

from maacp.config import Settings
from maacp.core.enums import AsstMsg
from maacp.daemon.services import RunManagerProtocol
from maacp.errors import ErrorCode, MaacpError, WarningCode
from maacp.instance.state import InstanceInfo, InstanceState
from maacp.paths import Paths
from maacp.runs.manager import CoreBackendRunDriver, RunManager, deep_merge_params
from maacp.runs.store import MAX_FAILURE_SCREENSHOTS, RunStore
from maacp.store.db import Database
from maacp.store.refs import RefStore
from maacp.tasks.registry import build_default_registry
from maacp.worker.backend import FakeBackend, FakeScenarioEvent
from maacp.worker.fake_scenarios import MINIMAL_PNG_BYTES


def _build_manager(
    *,
    db: Database,
    paths: Paths,
    settings: Settings,
    refs: RefStore,
    scenario: list[FakeScenarioEvent] | str | None = None,
    instance_state: InstanceState = InstanceState.IDLE,
    stale_worker: bool = False,
    progress_interval_s: float = 0.05,
) -> tuple[RunManager, CoreBackendRunDriver, FakeBackend]:
    driver = CoreBackendRunDriver()
    backend = FakeBackend(scenario=scenario)
    info = InstanceInfo(
        instance_id="mumu-16384",
        address="127.0.0.1:16384",
        state=instance_state,
        uuid="dev-uuid-1",
        core_version="v6.23.5",
    )
    info.worker.stale = stale_worker
    driver.register_instance(info, backend)

    store = RunStore(db, paths)
    registry = build_default_registry(strict=False)
    manager = RunManager(
        driver=driver,
        registry=registry,
        store=store,
        settings=settings,
        paths=paths,
        refs=refs,
        progress_interval_s=progress_interval_s,
    )
    return manager, driver, backend


def test_run_manager_satisfies_protocol(
    test_db: Database,
    maacp_paths: Paths,
    test_settings: Settings,
    ref_store: RefStore,
) -> None:
    mgr, _, _ = _build_manager(
        db=test_db, paths=maacp_paths, settings=test_settings, refs=ref_store
    )
    assert isinstance(mgr, RunManagerProtocol)


def test_deep_merge_params_rules() -> None:
    base = {"stage": "1-7", "times": 5, "drops": {"30012": 10, "30022": 5}, "tags": ["a", "b"]}
    patch = {"times": 10, "drops": {"30012": 20}, "tags": ["c"]}
    merged = deep_merge_params(base, patch)
    assert merged == {
        "stage": "1-7",
        "times": 10,
        "drops": {"30012": 20, "30022": 5},
        "tags": ["c"],  # arrays replaced as a whole
    }


async def test_sync_completion_within_wait_s_and_stale_warning(
    test_db: Database,
    maacp_paths: Paths,
    test_settings: Settings,
    ref_store: RefStore,
) -> None:
    mgr, driver, _ = _build_manager(
        db=test_db,
        paths=maacp_paths,
        settings=test_settings,
        refs=ref_store,
        scenario="Fight/success",
        stale_worker=True,
    )

    res = await mgr.start(
        "mumu-16384",
        "Fight",
        {"stage": "1-7", "times": 2, "medicine": 1, "stone": 0},
        wait_s=5.0,
    )
    assert res["ok"] is True
    assert res["done"] is True
    assert res["state"] == "succeeded"
    assert res["summary"]["common"]["status"] == "succeeded"
    assert res["summary"]["Fight"]["runs"] == 2
    assert res["summary"]["Fight"]["stop_reason"] == "times_reached"
    assert any(w["code"] == WarningCode.CORE_STALE.value for w in res["warnings"])
    assert driver.get_instance("mumu-16384").state == InstanceState.IDLE

    # Persisted run lookup works even after evicting in-memory active cache
    run_id = res["run_id"]
    mgr._runs.clear()
    fetched = mgr.get_run(run_id)
    assert fetched["done"] is True
    assert fetched["summary"]["Fight"]["runs"] == 2
    waited = await mgr.wait(run_id, timeout_s=0, since_seq=0, include_raw=True)
    assert waited["done"] is True
    assert len(waited["raw_events"]) > 0


async def test_async_wait_since_seq_return_on_event_and_progress_cb(
    test_db: Database,
    maacp_paths: Paths,
    test_settings: Settings,
    ref_store: RefStore,
) -> None:
    slow_events = [
        FakeScenarioEvent(
            msg=int(AsstMsg.TaskChainStart),
            details={"taskid": 1, "taskchain": "Fight"},
            delay_ms=10,
        ),
        FakeScenarioEvent(
            msg=int(AsstMsg.SubTaskStart),
            details={
                "taskid": 1,
                "taskchain": "Fight",
                "subtask": "ProcessTask",
                "details": {"task": "StartButton2", "exec_times": 1},
            },
            delay_ms=60,
        ),
        FakeScenarioEvent(
            msg=int(AsstMsg.SubTaskExtraInfo),
            details={
                "taskid": 1,
                "taskchain": "Fight",
                "what": "StageDrops",
                "details": {
                    "stage": {"stageCode": "1-7", "stageId": "main_01-07"},
                    "stars": 3,
                    "cur_times": 1,
                    "drops": [{"itemId": "30012", "itemName": "固源岩", "quantity": 2}],
                    "stats": [{"itemId": "30012", "itemName": "固源岩", "quantity": 2}],
                },
            },
            delay_ms=120,
        ),
        FakeScenarioEvent(
            msg=int(AsstMsg.TaskChainCompleted),
            details={"taskid": 1, "taskchain": "Fight"},
            delay_ms=120,
        ),
        FakeScenarioEvent(
            msg=int(AsstMsg.AllTasksCompleted),
            details={"taskid": 1, "taskchain": "Fight"},
            delay_ms=10,
        ),
    ]
    mgr, _, _ = _build_manager(
        db=test_db,
        paths=maacp_paths,
        settings=test_settings,
        refs=ref_store,
        scenario=slow_events,
        progress_interval_s=0.05,
    )

    # Start with wait_s=0 -> immediately returns running handle
    started = await mgr.start("mumu-16384", "Fight", {"stage": "1-7", "times": 1}, wait_s=0)
    assert started["done"] is False
    assert started["state"] == "running"
    assert started["summary"] is None
    run_id = started["run_id"]

    # Concurrent start on Running instance -> BUSY{run_id}
    with pytest.raises(MaacpError) as exc_busy:
        await mgr.start("mumu-16384", "Award", {})
    assert exc_busy.value.code == ErrorCode.BUSY
    assert exc_busy.value.details is not None
    assert exc_busy.value.details["run_id"] == run_id

    # Non-blocking poll (timeout_s=0)
    poll0 = await mgr.wait(run_id, timeout_s=0, since_seq=0)
    assert poll0["run_id"] == run_id
    cursor = poll0["next_seq"]

    # return_on_event wakes up as soon as a new event arrives
    woke = await mgr.wait(run_id, timeout_s=2.0, since_seq=cursor, return_on_event=True)
    assert len(woke["events"]) >= 1
    assert woke["next_seq"] > cursor

    # Wait until completion with progress_cb
    progress_calls: list[tuple[int, str]] = []

    async def _progress(count: int, msg: str) -> None:
        progress_calls.append((count, msg))

    finished = await mgr.wait(
        run_id,
        timeout_s=5.0,
        since_seq=woke["next_seq"],
        include_raw=True,
        progress_cb=_progress,
    )
    assert finished["done"] is True
    assert finished["state"] == "succeeded"
    assert finished["summary"]["Fight"]["runs"] == 1
    assert len(finished["raw_events"]) > 0
    assert len(progress_calls) >= 1


async def test_stop_returns_partial_summary(
    test_db: Database,
    maacp_paths: Paths,
    test_settings: Settings,
    ref_store: RefStore,
) -> None:
    long_events = [
        FakeScenarioEvent(
            msg=int(AsstMsg.TaskChainStart),
            details={"taskid": 1, "taskchain": "Fight"},
            delay_ms=10,
        ),
        FakeScenarioEvent(
            msg=int(AsstMsg.SubTaskStart),
            details={
                "taskid": 1,
                "taskchain": "Fight",
                "subtask": "ProcessTask",
                "details": {"task": "StartButton2", "exec_times": 1},
            },
            delay_ms=20,
        ),
        FakeScenarioEvent(
            msg=int(AsstMsg.TaskChainCompleted),
            details={"taskid": 1, "taskchain": "Fight"},
            delay_ms=5000,
        ),
        FakeScenarioEvent(
            msg=int(AsstMsg.AllTasksCompleted),
            details={"taskid": 1, "taskchain": "Fight"},
            delay_ms=10,
        ),
    ]
    mgr, driver, _ = _build_manager(
        db=test_db,
        paths=maacp_paths,
        settings=test_settings,
        refs=ref_store,
        scenario=long_events,
    )

    started = await mgr.start("mumu-16384", "Fight", {"stage": "1-7", "times": 10}, wait_s=0)
    run_id = started["run_id"]
    # Let first StartButton2 arrive
    await mgr.wait(run_id, timeout_s=1.0, since_seq=2, return_on_event=True)

    stopped = await mgr.stop(run_id, timeout_s=5.0)
    assert stopped["ok"] is True
    assert stopped["state"] == "stopped"
    assert stopped["summary"]["common"]["status"] == "stopped"
    assert stopped["summary"]["Fight"]["runs"] == 1
    assert stopped["summary"]["Fight"]["stop_reason"] == "stopped"
    assert driver.get_instance("mumu-16384").state == InstanceState.IDLE

    # Calling stop again on terminal run returns terminal state idempotently
    stopped_again = await mgr.stop(run_id, timeout_s=2.0)
    assert stopped_again["state"] == "stopped"


async def test_update_params_full_merge_and_immutable_rejection(
    test_db: Database,
    maacp_paths: Paths,
    test_settings: Settings,
    ref_store: RefStore,
) -> None:
    long_events = [
        FakeScenarioEvent(
            msg=int(AsstMsg.TaskChainStart),
            details={"taskid": 1, "taskchain": "Fight"},
            delay_ms=10,
        ),
        FakeScenarioEvent(
            msg=int(AsstMsg.TaskChainCompleted),
            details={"taskid": 1, "taskchain": "Fight"},
            delay_ms=5000,
        ),
        FakeScenarioEvent(
            msg=int(AsstMsg.AllTasksCompleted),
            details={"taskid": 1, "taskchain": "Fight"},
            delay_ms=10,
        ),
    ]
    mgr, _, backend = _build_manager(
        db=test_db,
        paths=maacp_paths,
        settings=test_settings,
        refs=ref_store,
        scenario=long_events,
    )

    started = await mgr.start(
        "mumu-16384",
        "Fight",
        {"stage": "1-7", "times": 5, "medicine": 1, "drops": {"30012": 10, "30022": 5}},
        wait_s=0,
    )
    run_id = started["run_id"]

    # 1. Immutable field `stage` MUST be rejected with PARAM_NOT_MUTABLE
    with pytest.raises(MaacpError) as exc_immut:
        await mgr.update_params(run_id, {"stage": "CE-6", "times": 10})
    assert exc_immut.value.code == ErrorCode.PARAM_NOT_MUTABLE
    assert exc_immut.value.details is not None
    assert exc_immut.value.details["fields"] == ["stage"]

    # 2. Mutable fields merged into FULL params and sent to backend (preserving stage & medicine!)
    updated = await mgr.update_params(
        run_id,
        {"times": 20, "stone": 2, "drops": {"30012": 25}, "report_to_penguin": True},
    )
    assert updated["ok"] is True
    assert updated["changed"] == ["drops", "report_to_penguin", "stone", "times"]
    assert updated["params"]["stage"] == "1-7"
    assert updated["params"]["medicine"] == 1
    assert updated["params"]["times"] == 20
    assert updated["params"]["stone"] == 2
    assert updated["params"]["drops"] == {"30012": 25, "30022": 5}

    # Verify non-blocking policy & report warnings emitted
    warn_codes = {w["code"] for w in updated["warnings"]}
    assert WarningCode.STONE_USE_REQUESTED.value in warn_codes
    assert WarningCode.REPORT_NOT_SUPPORTED.value in warn_codes

    # Backend receives FULL merged params (stage preserved, report_to_penguin forced False)
    active_params = backend.active_task_params[1]
    assert active_params["stage"] == "1-7"
    assert active_params["medicine"] == 1
    assert active_params["times"] == 20
    assert active_params["stone"] == 2
    assert active_params["drops"] == {"30012": 25, "30022": 5}
    assert active_params["report_to_penguin"] is False

    # 3. After stop, update_params raises RUN_NOT_ACTIVE
    await mgr.stop(run_id, timeout_s=5.0)
    with pytest.raises(MaacpError) as exc_inactive:
        await mgr.update_params(run_id, {"times": 30})
    assert exc_inactive.value.code == ErrorCode.RUN_NOT_ACTIVE


async def test_auto_failure_screenshots_capped_at_five(
    test_db: Database,
    maacp_paths: Paths,
    test_settings: Settings,
    ref_store: RefStore,
) -> None:
    # Emit 7 SubTaskError events + TaskChainError -> at most 5 screenshots saved!
    err_events: list[FakeScenarioEvent] = [
        FakeScenarioEvent(
            msg=int(AsstMsg.TaskChainStart), details={"taskid": 1, "taskchain": "Fight"}
        ),
    ]
    for idx in range(7):
        err_events.append(
            FakeScenarioEvent(
                msg=int(AsstMsg.SubTaskError),
                details={
                    "taskid": 1,
                    "taskchain": "Fight",
                    "subtask": f"Sub{idx}",
                    "details": {"why": f"err-{idx}"},
                },
                delay_ms=5,
            )
        )
    err_events.extend(
        [
            FakeScenarioEvent(
                msg=int(AsstMsg.TaskChainError),
                details={"taskid": 1, "taskchain": "Fight", "error": "TooManyErrors"},
            ),
            FakeScenarioEvent(
                msg=int(AsstMsg.AllTasksCompleted), details={"taskid": 1, "taskchain": "Fight"}
            ),
        ]
    )

    mgr, _, _ = _build_manager(
        db=test_db,
        paths=maacp_paths,
        settings=test_settings,
        refs=ref_store,
        scenario=err_events,
    )

    res = await mgr.start("mumu-16384", "Fight", {"stage": "1-7"}, wait_s=5.0)
    assert res["done"] is True
    assert res["state"] == "failed"
    screenshots = res["summary"]["common"]["screenshots"]
    assert len(screenshots) == MAX_FAILURE_SCREENSHOTS
    assert screenshots[0] == f"maa://run/{res['run_id']}/screenshot/0"
    assert mgr.read_screenshot(res["run_id"], 0) == MINIMAL_PNG_BYTES

    # First 5 errors carry failure_screenshot_uri
    errors_with_shot = [
        e for e in res["summary"]["common"]["errors"] if "failure_screenshot_uri" in e
    ]
    assert len(errors_with_shot) == MAX_FAILURE_SCREENSHOTS

    # Semantic events include screenshot events with failure_screenshot_uri
    shot_events = [e for e in res["events"] if e["kind"] == "screenshot"]
    assert len(shot_events) == MAX_FAILURE_SCREENSHOTS
    assert shot_events[0]["data"]["failure_screenshot_uri"] == screenshots[0]


async def test_disconnected_and_missing_instance_and_worker_crash(
    test_db: Database,
    maacp_paths: Paths,
    test_settings: Settings,
    ref_store: RefStore,
) -> None:
    mgr, _, _ = _build_manager(
        db=test_db,
        paths=maacp_paths,
        settings=test_settings,
        refs=ref_store,
        instance_state=InstanceState.DISCONNECTED,
    )

    with pytest.raises(MaacpError) as exc_not_conn:
        await mgr.start("mumu-16384", "Award", {})
    assert exc_not_conn.value.code == ErrorCode.NOT_CONNECTED

    with pytest.raises(MaacpError) as exc_not_found:
        await mgr.start("no-such-instance", "Award", {})
    assert exc_not_found.value.code == ErrorCode.INSTANCE_NOT_FOUND

    # Worker crash during running task -> state becomes "crashed" & instance disconnected
    long_events = [
        FakeScenarioEvent(
            msg=int(AsstMsg.TaskChainStart),
            details={"taskid": 1, "taskchain": "Award"},
            delay_ms=10,
        ),
        FakeScenarioEvent(
            msg=int(AsstMsg.TaskChainCompleted),
            details={"taskid": 1, "taskchain": "Award"},
            delay_ms=5000,
        ),
        FakeScenarioEvent(
            msg=int(AsstMsg.AllTasksCompleted),
            details={"taskid": 1, "taskchain": "Award"},
            delay_ms=10,
        ),
    ]
    mgr2, driver2, _ = _build_manager(
        db=test_db,
        paths=maacp_paths,
        settings=test_settings,
        refs=ref_store,
        scenario=long_events,
    )
    started = await mgr2.start("mumu-16384", "Award", {}, wait_s=0)
    mgr2.on_worker_crash("mumu-16384", exit_code=139, reason="SIGSEGV")
    crashed = await mgr2.wait(started["run_id"], timeout_s=3.0)
    assert crashed["done"] is True
    assert crashed["state"] == "crashed"
    assert driver2.get_instance("mumu-16384").state == InstanceState.DISCONNECTED
    await asyncio.sleep(0)


async def test_update_params_preserves_prepared_core_fields_copilot_and_infrast(
    test_db: Database,
    maacp_paths: Paths,
    test_settings: Settings,
    ref_store: RefStore,
) -> None:
    """M1 regression: Copilot/Infrast update_params preserves prepare()-materialized filename."""
    long_copilot_events = [
        FakeScenarioEvent(
            msg=int(AsstMsg.TaskChainStart),
            details={"taskid": 1, "taskchain": "Copilot"},
            delay_ms=10,
        ),
        FakeScenarioEvent(
            msg=int(AsstMsg.TaskChainCompleted),
            details={"taskid": 1, "taskchain": "Copilot"},
            delay_ms=5000,
        ),
        FakeScenarioEvent(
            msg=int(AsstMsg.AllTasksCompleted),
            details={"taskid": 1, "taskchain": "Copilot"},
            delay_ms=10,
        ),
    ]
    mgr, _, backend = _build_manager(
        db=test_db,
        paths=maacp_paths,
        settings=test_settings,
        refs=ref_store,
        scenario=long_copilot_events,
    )
    copilot_json = {
        "stage_name": "main_01-07",
        "minimum_required": "v4.0.0",
        "opers": [{"name": "棘刺", "skill": 3, "skill_usage": 0}],
        "actions": [
            {"type": "Deploy", "name": "棘刺", "location": [6, 3], "direction": "Left"},
        ],
    }
    started = await mgr.start(
        "mumu-16384",
        "Copilot",
        {"copilot_json": copilot_json, "formation": False},
        wait_s=0,
    )
    run_id = started["run_id"]
    initial_filename = backend.active_task_params[1]["filename"]
    assert isinstance(initial_filename, str) and initial_filename.endswith(".json")

    upd = await mgr.update_params(run_id, {"formation": True})
    assert upd["ok"] is True
    assert upd["changed"] == ["formation"]
    sent = backend.active_task_params[1]
    assert sent["filename"] == initial_filename
    assert sent["formation"] is True
    assert "copilot_json" not in sent
    await mgr.stop(run_id, timeout_s=5.0)

    # Infrast started with infra_json -> update_params({"threshold": 0.5}) preserves filename
    long_infrast_events = [
        FakeScenarioEvent(
            msg=int(AsstMsg.TaskChainStart),
            details={"taskid": 1, "taskchain": "Infrast"},
            delay_ms=10,
        ),
        FakeScenarioEvent(
            msg=int(AsstMsg.TaskChainCompleted),
            details={"taskid": 1, "taskchain": "Infrast"},
            delay_ms=5000,
        ),
        FakeScenarioEvent(
            msg=int(AsstMsg.AllTasksCompleted),
            details={"taskid": 1, "taskchain": "Infrast"},
            delay_ms=10,
        ),
    ]
    mgr2, _, backend2 = _build_manager(
        db=test_db,
        paths=maacp_paths,
        settings=test_settings,
        refs=ref_store,
        scenario=long_infrast_events,
    )
    infra_json = {
        "title": "Regression Schedule",
        "plans": [
            {
                "name": "Shift A",
                "rooms": {
                    "control": [{"operators": ["阿米娅"]}],
                },
            }
        ],
    }
    started2 = await mgr2.start(
        "mumu-16384",
        "Infrast",
        {
            "mode": 10000,
            "facility": ["Control"],
            "plan_index": 0,
            "infra_json": infra_json,
            "threshold": 0.3,
        },
        wait_s=0,
    )
    run_id2 = started2["run_id"]
    initial_infra_filename = backend2.active_task_params[1]["filename"]
    assert isinstance(initial_infra_filename, str) and initial_infra_filename.endswith(".json")

    upd2 = await mgr2.update_params(run_id2, {"threshold": 0.5})
    assert upd2["ok"] is True
    assert upd2["changed"] == ["threshold"]
    sent2 = backend2.active_task_params[1]
    assert sent2["filename"] == initial_infra_filename
    assert sent2["threshold"] == 0.5
    assert "infra_json" not in sent2
    await mgr2.stop(run_id2, timeout_s=5.0)


async def test_single_step_update_params_whitelist_and_details_replacement(
    test_db: Database,
    maacp_paths: Paths,
    test_settings: Settings,
    ref_store: RefStore,
) -> None:
    """M2 regression: SingleStep update_params validates action whitelist & replaces details."""
    long_events = [
        FakeScenarioEvent(
            msg=int(AsstMsg.TaskChainStart),
            details={"taskid": 1, "taskchain": "SingleStep"},
            delay_ms=10,
        ),
        FakeScenarioEvent(
            msg=int(AsstMsg.TaskChainCompleted),
            details={"taskid": 1, "taskchain": "SingleStep"},
            delay_ms=5000,
        ),
        FakeScenarioEvent(
            msg=int(AsstMsg.AllTasksCompleted),
            details={"taskid": 1, "taskchain": "SingleStep"},
            delay_ms=10,
        ),
    ]
    mgr, _, backend = _build_manager(
        db=test_db,
        paths=maacp_paths,
        settings=test_settings,
        refs=ref_store,
        scenario=long_events,
    )
    started = await mgr.start(
        "mumu-16384",
        "SingleStep",
        {"subtype": "stage", "details": {"stage_name": "main_01-07"}},
        wait_s=0,
    )
    run_id = started["run_id"]

    # 1. Invalid action type must be rejected with VALIDATION_REJECTED
    with pytest.raises(MaacpError) as exc_bad:
        await mgr.update_params(run_id, {"subtype": "action", "details": {"type": "Rm-Rf"}})
    assert exc_bad.value.code == ErrorCode.VALIDATION_REJECTED

    # 2. Valid action with unknown field -> stripped with FIELD_DROPPED and no stage_name residual
    upd1 = await mgr.update_params(
        run_id,
        {
            "subtype": "action",
            "details": {
                "type": "Deploy",
                "name": "棘刺",
                "location": [6, 3],
                "direction": "Left",
                "evil_injected": "drop_me",
            },
        },
    )
    assert upd1["ok"] is True
    assert any(w["code"] == WarningCode.FIELD_DROPPED.value for w in upd1["warnings"])
    sent1 = backend.active_task_params[1]
    assert sent1["type"] == "copilot"
    assert sent1["subtype"] == "action"
    assert sent1["details"] == {
        "type": "Deploy",
        "name": "棘刺",
        "location": [6, 3],
        "direction": "Left",
    }
    assert "stage_name" not in sent1["details"]
    assert "evil_injected" not in sent1["details"]

    # 3. Pushing another action replaces details whole (no location/direction/name leak)
    upd2 = await mgr.update_params(
        run_id,
        {"subtype": "action", "details": {"type": "SpeedUp"}},
    )
    assert upd2["ok"] is True
    sent2 = backend.active_task_params[1]
    assert sent2["details"] == {"type": "SpeedUp"}
    assert "name" not in sent2["details"]
    assert "location" not in sent2["details"]
    assert "direction" not in sent2["details"]
    assert "stage_name" not in sent2["details"]
    await mgr.stop(run_id, timeout_s=5.0)


async def test_update_params_concurrent_serialization_and_true_changed_keys(
    test_db: Database,
    maacp_paths: Paths,
    test_settings: Settings,
    ref_store: RefStore,
) -> None:
    """m4 regression: concurrent update_params serialized via lock; changed reports actual diffs."""
    long_events = [
        FakeScenarioEvent(
            msg=int(AsstMsg.TaskChainStart),
            details={"taskid": 1, "taskchain": "Fight"},
            delay_ms=10,
        ),
        FakeScenarioEvent(
            msg=int(AsstMsg.TaskChainCompleted),
            details={"taskid": 1, "taskchain": "Fight"},
            delay_ms=5000,
        ),
        FakeScenarioEvent(
            msg=int(AsstMsg.AllTasksCompleted),
            details={"taskid": 1, "taskchain": "Fight"},
            delay_ms=10,
        ),
    ]
    mgr, driver, backend = _build_manager(
        db=test_db,
        paths=maacp_paths,
        settings=test_settings,
        refs=ref_store,
        scenario=long_events,
    )
    orig_set_params = driver.set_task_params

    async def _slow_set_task_params(
        instance_id: str, *, task_id: int, params: dict[str, object]
    ) -> bool:
        await asyncio.sleep(0.03)
        return await orig_set_params(instance_id, task_id=task_id, params=dict(params))

    driver.set_task_params = _slow_set_task_params

    started = await mgr.start(
        "mumu-16384", "Fight", {"stage": "1-7", "times": 5, "medicine": 1}, wait_s=0
    )
    run_id = started["run_id"]

    # Fire two overlapping updates on disjoint mutable keys -> neither write is lost
    r1, r2 = await asyncio.gather(
        mgr.update_params(run_id, {"times": 12}),
        mgr.update_params(run_id, {"medicine": 4}),
    )
    assert r1["changed"] == ["times"]
    assert r2["changed"] == ["medicine"]
    final_params = backend.active_task_params[1]
    assert final_params["times"] == 12
    assert final_params["medicine"] == 4

    # No-op update reports only truly changed keys (empty list when identical)
    r_noop = await mgr.update_params(run_id, {"times": 12, "medicine": 4})
    assert r_noop["changed"] == []
    r_partial = await mgr.update_params(run_id, {"times": 12, "medicine": 6})
    assert r_partial["changed"] == ["medicine"]
    await mgr.stop(run_id, timeout_s=5.0)
