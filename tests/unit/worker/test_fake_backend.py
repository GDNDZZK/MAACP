# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for `FakeBackend`, JSONL scenarios, PNG generation, and event recording."""

from __future__ import annotations

import io
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from maacp.core.enums import AsstMsg
from maacp.errors import ErrorCode, MaacpError
from maacp.worker.backend import CoreBackend, FakeBackend
from maacp.worker.fake_scenarios import (
    MINIMAL_PNG_BYTES,
    EventRecorder,
    JsonlFakeScenarioLoader,
    create_event_recorder_from_env,
    is_event_recording_enabled,
    make_minimal_png,
    parse_png_dimensions,
)
from maacp.worker.protocol import (
    ClickArgs,
    ConnectArgs,
    InitArgs,
    LogArgs,
    RunArgs,
    ScreencapArgs,
    SetInstanceOptionsArgs,
    SetParamsArgs,
)


def test_minimal_png_is_valid_and_pillow_decodable() -> None:
    dims = parse_png_dimensions(MINIMAL_PNG_BYTES)
    assert dims == (1280, 720)
    img = Image.open(io.BytesIO(MINIMAL_PNG_BYTES))
    assert img.size == (1280, 720)

    custom = make_minimal_png(64, 32, (255, 128, 0))
    assert parse_png_dimensions(custom) == (64, 32)
    img2 = Image.open(io.BytesIO(custom))
    assert img2.size == (64, 32)
    assert img2.getpixel((0, 0)) == (255, 128, 0)
    assert parse_png_dimensions(b"not a png") is None


def test_fake_backend_default_happy_path_and_protocol_conformance(tmp_path: Path) -> None:
    backend = FakeBackend()
    assert isinstance(backend, CoreBackend)

    events: list[tuple[int, dict[str, Any], float]] = []
    done = threading.Event()

    def on_event(msg: int, details: dict[str, Any], ts: float) -> None:
        events.append((msg, details, ts))
        if msg == int(AsstMsg.AllTasksCompleted):
            done.set()

    backend.set_event_callback(on_event)
    try:
        assert backend.hello().core_version == "v6.23.5-fake"
        backend.init(InitArgs(user_dir=str(tmp_path / "u"), resource_dirs=["/res"]))
        backend.create()
        backend.set_instance_options(SetInstanceOptionsArgs(options={"TouchMode": "maatouch"}))
        conn = backend.connect(ConnectArgs(adb_path="adb", address="127.0.0.1:16384"))
        assert conn.uuid == "fake-device-001"
        assert conn.resolution is not None
        assert (conn.resolution.w, conn.resolution.h) == (1280, 720)

        run_res = backend.run(RunArgs(type="Fight", params={"stage": "1-7"}))
        assert run_res.task_id == 1
        assert done.wait(timeout=3.0)

        msg_ids = [m for m, _, _ in events]
        assert int(AsstMsg.TaskChainStart) in msg_ids
        assert int(AsstMsg.AllTasksCompleted) in msg_ids

        sc_res, sc_bytes = backend.screencap(ScreencapArgs(fresh=True))
        assert sc_res.format == "png"
        assert (sc_res.width, sc_res.height) == (1280, 720)
        assert Image.open(io.BytesIO(sc_bytes)).size == (1280, 720)

        assert backend.click(ClickArgs(x=100, y=200))["x"] == 100
        assert backend.recorded_clicks == [(100, 200)]
        assert backend.back_to_home() == {"ok": True}
        assert backend.log(LogArgs(level="INFO", message="hi")) == {"logged": True}
        assert backend.recorded_logs == [("INFO", "hi")]
    finally:
        backend.destroy()


def test_fake_backend_jsonl_file_replay_and_report_request_dropped(tmp_path: Path) -> None:
    scenario_file = tmp_path / "Fight" / "sample.jsonl"
    scenario_file.parent.mkdir(parents=True)
    scenario_file.write_text(
        "\n".join(
            [
                "# Fight replay scenario",
                json.dumps({"msg": 10001, "details": {"taskchain": "Fight"}, "delay_ms": 0}),
                json.dumps({"msg": 30000, "details": {"drop": True}, "delay_ms": 0}),
                json.dumps({"msg": 20003, "details": {"what": "StageDrops", "drops": 2}}),
                json.dumps({"msg": 10002, "details": {"taskchain": "Fight"}}),
                json.dumps({"msg": 3, "details": {"taskchain": "Fight"}}),
            ]
        ),
        encoding="utf-8",
    )

    recorded = tmp_path / "recorded.jsonl"
    recorder = EventRecorder(recorded)
    loader = JsonlFakeScenarioLoader(root=tmp_path)
    backend = FakeBackend("Fight/sample", loader=loader, event_recorder=recorder)

    received: list[tuple[int, dict[str, Any]]] = []
    done = threading.Event()

    def on_event(msg: int, details: dict[str, Any], _ts: float) -> None:
        received.append((msg, details))
        if msg == int(AsstMsg.AllTasksCompleted):
            done.set()

    backend.set_event_callback(on_event)
    try:
        backend.create()
        backend.run(RunArgs(type="Fight", params={"stage": "1-7"}))
        assert done.wait(timeout=3.0)
        assert [m for m, _ in received] == [10001, 20003, 10002, 3]
        assert not any(m == 30000 for m, _ in received)
    finally:
        backend.destroy()

    # Recorder wrote raw JSONL that is reloadable by JsonlFakeScenarioLoader
    reloaded = loader.load(recorded)
    assert len(reloaded) == 5
    assert [ev.msg for ev in reloaded] == [10001, 30000, 20003, 10002, 3]


def test_fake_backend_directives_connect_fail_append_fail_crash_hang_disconnect_slow(
    tmp_path: Path,
) -> None:
    # 1. connect_fail
    b_conn = FakeBackend("connect_fail")
    with pytest.raises(MaacpError) as exc_conn:
        b_conn.connect(ConnectArgs(adb_path="adb", address="127.0.0.1:16384"))
    assert exc_conn.value.code is ErrorCode.CONNECT_FAILED
    b_conn.destroy()

    # 2. append_fail
    b_append = FakeBackend("append_fail")
    with pytest.raises(MaacpError) as exc_append:
        b_append.run(RunArgs(type="Fight", params={}))
    assert exc_append.value.code is ErrorCode.TASK_APPEND_FAILED
    b_append.destroy()

    # 3. crash_after=2
    crashed = threading.Event()
    emitted_before_crash: list[int] = []
    b_crash = FakeBackend("crash_after=2", crash_fn=crashed.set)
    b_crash.set_event_callback(lambda m, _d, _ts: emitted_before_crash.append(m))
    b_crash.run(RunArgs(type="Fight", params={}))
    assert crashed.wait(timeout=3.0)
    assert len(emitted_before_crash) == 2
    b_crash.destroy()

    # 4. hang_after=1
    emitted_before_hang: list[int] = []
    b_hang = FakeBackend("hang_after=1")
    b_hang.set_event_callback(lambda m, _d, _ts: emitted_before_hang.append(m))
    b_hang.run(RunArgs(type="Fight", params={}))
    deadline = time.monotonic() + 2.0
    while not b_hang.is_hung and time.monotonic() < deadline:
        time.sleep(0.01)
    assert b_hang.is_hung is True
    assert len(emitted_before_hang) == 1
    b_hang.destroy()

    # 5. disconnect_after=1
    disc_events: list[tuple[int, dict[str, Any]]] = []
    disc_seen = threading.Event()

    def on_disc(m: int, d: dict[str, Any], _ts: float) -> None:
        disc_events.append((m, d))
        if m == int(AsstMsg.ConnectionInfo) and d.get("what") == "Disconnect":
            disc_seen.set()

    b_disc = FakeBackend("disconnect_after=1")
    b_disc.set_event_callback(on_disc)
    b_disc.connect(ConnectArgs(adb_path="adb", address="127.0.0.1:16384"))
    assert b_disc.status().connected is True
    b_disc.run(RunArgs(type="Fight", params={}))
    assert disc_seen.wait(timeout=3.0)
    assert b_disc.status().connected is False
    b_disc.destroy()

    # 6. slow_ms + set_params + stop
    slow_file = tmp_path / "slow.jsonl"
    slow_file.write_text(
        "\n".join(
            [
                json.dumps({"directive": "slow_ms", "arg": 80}),
                json.dumps({"msg": 10001, "details": {"taskchain": "Fight"}}),
                json.dumps({"msg": 20001, "details": {"subtask": "Fight"}}),
                json.dumps({"msg": 10002, "details": {"taskchain": "Fight"}}),
                json.dumps({"msg": 3, "details": {"taskchain": "Fight"}}),
            ]
        ),
        encoding="utf-8",
    )
    stopped_seen = threading.Event()
    b_slow = FakeBackend(slow_file)
    b_slow.set_event_callback(
        lambda m, _d, _ts: stopped_seen.set() if m == int(AsstMsg.TaskChainStopped) else None
    )
    run_res = b_slow.run(RunArgs(type="Fight", params={"times": 1}))
    b_slow.set_params(SetParamsArgs(task_id=run_res.task_id, params={"times": 9}))
    assert b_slow.active_task_params[run_res.task_id] == {"times": 9}
    b_slow.stop()
    assert stopped_seen.wait(timeout=2.0)
    b_slow.destroy()


def test_event_recorder_env_helper(tmp_path: Path) -> None:
    assert is_event_recording_enabled({}) is False
    assert is_event_recording_enabled({"MAACP_RECORD_EVENTS": "1"}) is True
    assert is_event_recording_enabled({"MAACP_RECORD_EVENTS": "true"}) is True

    assert create_event_recorder_from_env("inst1", env={}) is None

    rec = create_event_recorder_from_env(
        "inst1",
        env={"MAACP_RECORD_EVENTS": "1", "MAACP_RECORD_EVENTS_DIR": str(tmp_path)},
    )
    assert rec is not None
    try:
        rec.record(10001, {"taskchain": "Award"}, 100.0)
        rec.record(10002, {"taskchain": "Award"}, 100.05)
    finally:
        rec.close()

    lines = (tmp_path / "inst1.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    second = json.loads(lines[1])
    assert first == {"msg": 10001, "details": {"taskchain": "Award"}, "delay_ms": 0}
    assert second == {"msg": 10002, "details": {"taskchain": "Award"}, "delay_ms": 50}
