# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for `maacp.runs.events` (AsstMsg mapping and duplicate compression)."""

from __future__ import annotations

from maacp.core.enums import AsstMsg
from maacp.runs.events import (
    MAX_INFO_DETAILS_BYTES,
    CommonEventState,
    EventCompressor,
    compress_semantic_events,
    map_common_event,
    sanitize_params,
    truncate_json_value,
)
from maacp.tasks.base import SemanticEvent


def test_map_chain_lifecycle_and_oom_hint() -> None:
    state = CommonEventState()
    ts = "2026-12-19T10:00:00.000Z"

    ev_start = map_common_event(
        int(AsstMsg.TaskChainStart),
        {"taskchain": "Fight", "taskid": 7},
        ts,
        common_state=state,
    )
    assert len(ev_start) == 1
    assert ev_start[0].kind == "chain.start"
    assert state.taskchain == "Fight"
    assert state.task_id == 7

    ev_err = map_common_event(
        int(AsstMsg.TaskChainError),
        {"taskchain": "Fight", "error": "GpuDeviceRemoved: DXGI reset"},
        ts,
        common_state=state,
    )
    assert len(ev_err) == 1
    assert ev_err[0].kind == "chain.error"
    assert "重启 worker" in ev_err[0].data["hint"]
    assert state.terminal_status == "failed"
    assert len(state.errors) == 1


def test_map_subtask_unknown_task_and_exceeded_limit() -> None:
    state = CommonEventState()
    ts = "2026-12-19T10:00:01.000Z"

    unknown_ev = map_common_event(
        int(AsstMsg.SubTaskError),
        {"subtask": "UnknownTask", "what": "UnknownTask", "details": {"tasks": ["OldTaskA"]}},
        ts,
        common_state=state,
    )
    assert len(unknown_ev) == 1
    assert unknown_ev[0].kind == "unknown_task"
    assert unknown_ev[0].data["tasks"] == ["OldTaskA"]
    assert len(state.errors) == 1

    limit_ev = map_common_event(
        int(AsstMsg.SubTaskExtraInfo),
        {
            "what": "ExceededLimit",
            "details": {"task": "FightConfirm", "exec_times": 5, "max_times": 5},
        },
        ts,
        common_state=state,
    )
    assert len(limit_ev) == 1
    assert limit_ev[0].kind == "limit.exceeded"
    assert state.exceeded_limits == [{"task": "FightConfirm", "max_times": 5, "exec_times": 5}]


def test_ordinary_process_task_silent_and_single_counted() -> None:
    state = CommonEventState()
    ts = "2026-12-19T10:00:02.000Z"

    # Ordinary ProcessTask: counted once across Start+Completed, no semantic event emitted
    ev1 = map_common_event(
        int(AsstMsg.SubTaskStart),
        {"subtask": "ProcessTask", "details": {"task": "CheckButton", "exec_times": 1}},
        ts,
        common_state=state,
        key_task_prefixes=("StartButton2",),
    )
    ev2 = map_common_event(
        int(AsstMsg.SubTaskCompleted),
        {"subtask": "ProcessTask", "details": {"task": "CheckButton", "exec_times": 1}},
        ts,
        common_state=state,
        key_task_prefixes=("StartButton2",),
    )
    assert ev1 == []
    assert ev2 == []
    assert state.process_counts["CheckButton"] == 1

    # Key task ProcessTask emits `step` on Start, not duplicated on Completed
    ev3 = map_common_event(
        int(AsstMsg.SubTaskStart),
        {"subtask": "ProcessTask", "details": {"task": "StartButton2", "exec_times": 1}},
        ts,
        common_state=state,
        key_task_prefixes=("StartButton2",),
    )
    ev4 = map_common_event(
        int(AsstMsg.SubTaskCompleted),
        {"subtask": "ProcessTask", "details": {"task": "StartButton2", "exec_times": 1}},
        ts,
        common_state=state,
        key_task_prefixes=("StartButton2",),
    )
    assert len(ev3) == 1
    assert ev3[0].kind == "step"
    assert ev3[0].data == {"task": "StartButton2", "exec_times": 1}
    assert ev4 == []
    assert state.process_counts["StartButton2"] == 1


def test_report_request_ignored_and_info_truncated() -> None:
    state = CommonEventState()
    ts = "2026-12-19T10:00:03.000Z"

    assert (
        map_common_event(int(AsstMsg.ReportRequest), {"foo": "bar"}, ts, common_state=state) == []
    )

    big_payload = {"blob": "x" * (MAX_INFO_DETAILS_BYTES * 2)}
    info_ev = map_common_event(
        int(AsstMsg.SubTaskExtraInfo),
        {"what": "VerboseInfo", "details": big_payload},
        ts,
        common_state=state,
    )
    assert len(info_ev) == 1
    assert info_ev[0].kind == "info"
    assert info_ev[0].data["details"]["_truncated"] is True

    # Suppressed when task parser already handled SubTaskExtraInfo
    suppressed = map_common_event(
        int(AsstMsg.SubTaskExtraInfo),
        {"what": "StageDrops", "details": {"stars": 3}},
        ts,
        common_state=state,
        task_handled_extra=True,
    )
    assert suppressed == []


def test_connection_fatal_marks_failed() -> None:
    state = CommonEventState()
    ts = "2026-12-19T10:00:04.000Z"
    ev = map_common_event(
        int(AsstMsg.ConnectionInfo),
        {"what": "Disconnect", "why": "adb_eof"},
        ts,
        common_state=state,
    )
    assert len(ev) == 1
    assert ev[0].kind == "connection"
    assert state.connection_lost_reason == "Disconnect"
    assert state.terminal_status == "failed"


def test_duplicate_event_compression_and_non_compressible_preservation() -> None:
    raw_events = [
        SemanticEvent(kind="step", text="步骤：Visit", data={"task": "Visit"}, ts="t1"),
        SemanticEvent(kind="step", text="步骤：Visit", data={"task": "Visit"}, ts="t2"),
        SemanticEvent(kind="step", text="步骤：Visit", data={"task": "Visit"}, ts="t3"),
        SemanticEvent(kind="fight.drops", text="1-7 ×1", data={"stars": 3}, ts="t4"),
        SemanticEvent(kind="fight.drops", text="1-7 ×1", data={"stars": 3}, ts="t5"),
        SemanticEvent(kind="step", text="步骤：Visit", data={"task": "Visit"}, ts="t6"),
    ]
    compressed = compress_semantic_events(raw_events)
    assert len(compressed) == 4
    assert compressed[0].seq == 1
    assert compressed[0].data["repeat_count"] == 3
    assert compressed[0].ts == "t3"
    # fight.drops is non-compressible -> both kept separately
    assert compressed[1].seq == 2
    assert compressed[2].seq == 3
    assert "repeat_count" not in compressed[1].data
    # Non-consecutive duplicate step starts a fresh event without repeat_count
    assert compressed[3].seq == 4
    assert "repeat_count" not in compressed[3].data


def test_compressor_slice_since_cursor() -> None:
    comp = EventCompressor()
    for idx in range(5):
        comp.push(SemanticEvent(kind="info", text=f"msg-{idx}", data={"i": idx}, ts=f"t{idx}"))

    page1, cursor1, trunc1 = comp.slice_since(0, max_events=2)
    assert [e["seq"] for e in page1] == [1, 2]
    assert cursor1 == 3
    assert trunc1 is True

    page2, cursor2, trunc2 = comp.slice_since(cursor1, max_events=10)
    assert [e["seq"] for e in page2] == [3, 4, 5]
    assert cursor2 == 6
    assert trunc2 is False


def test_sanitize_params_and_truncate() -> None:
    cleaned = sanitize_params(
        {
            "stage": "1-7",
            "api_token": "secret-123",
            "nested": {"password": "pw", "times": 3},
        }
    )
    assert cleaned["stage"] == "1-7"
    assert cleaned["api_token"] == "***"
    assert cleaned["nested"]["password"] == "***"
    assert cleaned["nested"]["times"] == 3

    small = truncate_json_value({"a": 1}, max_bytes=100)
    assert small == {"a": 1}
