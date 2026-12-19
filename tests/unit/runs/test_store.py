# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for `maacp.runs.store` (events.jsonl, summary.json, screenshots, retention)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from maacp.errors import ErrorCode, MaacpError
from maacp.paths import Paths
from maacp.runs.store import MAX_FAILURE_SCREENSHOTS, RunStore
from maacp.store.db import Database
from maacp.tasks.base import SemanticEvent
from maacp.util.platform import format_iso_utc
from maacp.worker.fake_scenarios import MINIMAL_PNG_BYTES


def test_run_store_lifecycle_events_and_screenshots(
    test_db: Database,
    maacp_paths: Paths,
) -> None:
    store = RunStore(test_db, maacp_paths)
    run_id = "run_01JTESTSTORE000000000001"
    started_at = "2026-12-19T10:00:00.000Z"

    rec = store.create_run(
        run_id=run_id,
        instance_id="mumu-16384",
        task_type="Fight",
        started_at=started_at,
        params={"stage": "1-7", "api_token": "secret"},
    )
    assert rec.state == "running"
    assert store.load_params(run_id)["api_token"] == "***"

    store.append_raw_event(
        run_id,
        raw_seq=1,
        ts=started_at,
        msg=10001,
        details={"taskchain": "Fight", "taskid": 1},
    )
    store.append_semantic_event(
        run_id,
        SemanticEvent(
            kind="chain.start", text="开始任务链：Fight", data={"taskid": 1}, seq=1, ts=started_at
        ),
    )

    # NDJSON read_events supports raw=False and raw=True + since cursor
    sem_ndjson = store.read_events(run_id, since=0, raw=False)
    sem_lines = [json.loads(line) for line in sem_ndjson.strip().splitlines()]
    assert len(sem_lines) == 1
    assert sem_lines[0]["kind"] == "chain.start"
    assert store.read_events(run_id, since=2, raw=False) == ""

    raw_ndjson = store.read_events(run_id, since=0, raw=True)
    raw_lines = [json.loads(line) for line in raw_ndjson.strip().splitlines()]
    assert len(raw_lines) == 1
    assert raw_lines[0]["msg"] == 10001

    # Save & read failure screenshots (up to MAX_FAILURE_SCREENSHOTS)
    shot_path, shot_uri = store.save_screenshot(run_id, 0, MINIMAL_PNG_BYTES)
    assert shot_path.is_file()
    assert shot_uri == f"maa://run/{run_id}/screenshot/0"
    assert store.read_screenshot(run_id, 0) == MINIMAL_PNG_BYTES

    with pytest.raises(MaacpError) as exc_bounds:
        store.save_screenshot(run_id, MAX_FAILURE_SCREENSHOTS, MINIMAL_PNG_BYTES)
    assert exc_bounds.value.code == ErrorCode.INTERNAL

    with pytest.raises(MaacpError) as exc_missing_shot:
        store.read_screenshot(run_id, 4)
    assert exc_missing_shot.value.code == ErrorCode.REF_NOT_FOUND

    # Finalize run -> writes summary.json & updates SQLite row
    summary = {"common": {"status": "succeeded"}, "Fight": {"runs": 2}}
    summary_path = store.finalize_run(
        run_id=run_id,
        state="succeeded",
        ended_at="2026-12-19T10:01:00.000Z",
        summary=summary,
    )
    assert summary_path.is_file()
    fetched = store.get_record(run_id)
    assert fetched.state == "succeeded"
    assert store.load_summary(run_id) == summary


def test_run_store_log_extraction_and_not_found(
    test_db: Database,
    maacp_paths: Paths,
) -> None:
    store = RunStore(test_db, maacp_paths)

    with pytest.raises(MaacpError) as exc:
        store.get_record("run_missing")
    assert exc.value.code == ErrorCode.RUN_NOT_FOUND

    run_id = "run_01JTESTLOG00000000000001"
    store.create_run(
        run_id=run_id,
        instance_id="mumu-16384",
        task_type="Award",
        started_at="2026-12-19T10:00:00.000Z",
        params={},
    )
    # No logs yet -> graceful comment
    assert "No worker/core logs" in store.read_log(run_id)

    # Create worker & core logs and verify both are returned
    worker_log = maacp_paths.worker_log("mumu-16384")
    worker_log.write_text("worker line 1\nworker line 2\n", encoding="utf-8")
    core_log = maacp_paths.core_asst_log("mumu-16384")
    core_log.parent.mkdir(parents=True, exist_ok=True)
    core_log.write_text("core asst line 1\n", encoding="utf-8")

    combined = store.read_log(run_id)
    assert "worker line 2" in combined
    assert "core asst line 1" in combined


def test_run_store_retention_cleanup_by_count_and_days(
    test_db: Database,
    maacp_paths: Paths,
) -> None:
    store = RunStore(test_db, maacp_paths)
    now = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)

    # 1 active run (must NEVER be pruned even if old)
    active_id = "run_01JACTIVE000000000000001"
    store.create_run(
        run_id=active_id,
        instance_id="mumu-16384",
        task_type="Fight",
        started_at=format_iso_utc(now - timedelta(days=30), timespec="milliseconds"),
        params={},
    )

    # 4 terminal runs: 1 expired by age (10d), 3 recent (retain_count=2 prunes oldest recent)
    ages_days = [10, 3, 2, 1]
    terminal_ids: list[str] = []
    for idx, age in enumerate(ages_days):
        rid = f"run_01JTERM000000000000000{idx}"
        terminal_ids.append(rid)
        ts = format_iso_utc(now - timedelta(days=age), timespec="milliseconds")
        store.create_run(
            run_id=rid,
            instance_id="mumu-16384",
            task_type="Award",
            started_at=ts,
            params={},
        )
        store.finalize_run(
            run_id=rid, state="succeeded", ended_at=ts, summary={"common": {"status": "succeeded"}}
        )

    pruned = store.cleanup(retain_count=2, retain_days=7, now=now)
    assert pruned == 2

    remaining_ids = {r.run_id for r in store.list_runs(limit=20)}
    assert active_id in remaining_ids
    assert terminal_ids[2] in remaining_ids
    assert terminal_ids[3] in remaining_ids
    assert terminal_ids[0] not in remaining_ids
    assert terminal_ids[1] not in remaining_ids
    assert not store.run_dir(terminal_ids[0]).exists()
    assert not store.run_dir(terminal_ids[1]).exists()
