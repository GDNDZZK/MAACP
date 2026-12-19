# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for `maacp.worker.main` covering all 15 WorkerOps and subprocess lifelines."""

from __future__ import annotations

import io
import multiprocessing
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from multiprocessing.connection import Listener
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from maacp.errors import ErrorCode, MaacpError
from maacp.worker.backend import FakeBackend
from maacp.worker.lifeline import LIFELINE_EXIT_CODE
from maacp.worker.main import (
    WorkerRuntime,
    build_backend_from_env,
    ipc_family_for_address,
    parse_authkey,
)
from maacp.worker.protocol import (
    EventFrame,
    RequestFrame,
    ResponseFrame,
    WorkerOp,
    recv_frame,
    send_frame,
)

_MAX_UNIX_SOCKET_BYTES = 94


def _make_ipc_address(prefix: str, tmp_path: Path) -> tuple[str, str, Path | None]:
    """Create a cross-platform IPC address respecting macOS 104-byte AF_UNIX limit."""
    if sys.platform == "win32":
        address = rf"\\.\pipe\maacp-{prefix}-{os.getpid()}-{secrets.token_hex(4)}"
        return address, "AF_PIPE", None

    candidate = tmp_path / f"{prefix}.sock"
    if len(str(candidate).encode("utf-8")) <= _MAX_UNIX_SOCKET_BYTES:
        return str(candidate), "AF_UNIX", candidate

    tmp_dir = Path(tempfile.gettempdir())
    if len(str(tmp_dir).encode("utf-8")) > 60:
        tmp_dir = Path("/tmp")
    sock_path = tmp_dir / f"maacp-t-{secrets.token_hex(6)}.sock"
    if len(str(sock_path).encode("utf-8")) > _MAX_UNIX_SOCKET_BYTES:
        sock_path = Path("/tmp") / f"maacp-t-{secrets.token_hex(6)}.sock"
    return str(sock_path), "AF_UNIX", sock_path


def _send_and_await_response(
    conn: Any,
    req: RequestFrame,
    events_out: list[EventFrame],
) -> ResponseFrame:
    send_frame(conn, req)
    while True:
        frame = recv_frame(conn)
        if isinstance(frame, EventFrame):
            events_out.append(frame)
            continue
        assert isinstance(frame, ResponseFrame)
        assert frame.id == req.id
        return frame


def test_parse_authkey_and_ipc_family() -> None:
    raw = secrets.token_bytes(32)
    assert parse_authkey(raw.hex()) == raw
    with pytest.raises(ValueError):
        parse_authkey("")
    with pytest.raises(ValueError):
        parse_authkey("not-hex")

    assert ipc_family_for_address(r"\\.\pipe\maacp-test") == "AF_PIPE"
    if sys.platform != "win32":
        assert ipc_family_for_address("/tmp/test.sock") == "AF_UNIX"


def test_build_backend_from_env_variants() -> None:
    fb = build_backend_from_env("inst1", env={"MAACP_CORE_BACKEND": "fake"})
    assert isinstance(fb, FakeBackend)
    fb.destroy()

    fb2 = build_backend_from_env("inst1", env={"MAACP_CORE_BACKEND": "fake:connect_fail"})
    assert isinstance(fb2, FakeBackend)
    assert fb2.directives.connect_fail is True
    fb2.destroy()

    with pytest.raises(MaacpError) as exc_missing:
        build_backend_from_env("inst1", env={"MAACP_CORE_BACKEND": "ctypes"})
    assert exc_missing.value.code is ErrorCode.CORE_NOT_INSTALLED

    with pytest.raises(MaacpError) as exc_bad:
        build_backend_from_env("inst1", env={"MAACP_CORE_BACKEND": "unknown"})
    assert exc_bad.value.code is ErrorCode.CORE_LOAD_FAILED


def test_worker_runtime_dispatches_all_15_ops(tmp_path: Path) -> None:
    daemon_conn, worker_conn = multiprocessing.Pipe(duplex=True)
    backend = FakeBackend("slow_ms=10")
    runtime = WorkerRuntime(worker_conn, backend, instance_id="mumu-16384")
    worker_thread = threading.Thread(target=runtime.run_forever, daemon=True)
    worker_thread.start()

    events: list[EventFrame] = []
    try:
        # 1. ping
        r = _send_and_await_response(daemon_conn, RequestFrame(id=1, op=WorkerOp.PING), events)
        assert r.ok and r.result is not None and r.result["pong"] is True

        # 2. hello
        r = _send_and_await_response(daemon_conn, RequestFrame(id=2, op=WorkerOp.HELLO), events)
        assert r.ok and r.result is not None and r.result["core_version"] == "v6.23.5-fake"

        # 3. init
        r = _send_and_await_response(
            daemon_conn,
            RequestFrame(
                id=3,
                op=WorkerOp.INIT,
                args={
                    "user_dir": str(tmp_path / "user"),
                    "resource_dirs": ["/res/base"],
                    "static_options": {"CpuOCR": "1"},
                },
            ),
            events,
        )
        assert r.ok

        # 4. create
        r = _send_and_await_response(daemon_conn, RequestFrame(id=4, op=WorkerOp.CREATE), events)
        assert r.ok

        # 5. set_instance_options
        r = _send_and_await_response(
            daemon_conn,
            RequestFrame(
                id=5,
                op=WorkerOp.SET_INSTANCE_OPTIONS,
                args={"options": {"TouchMode": "maatouch", "KillAdbOnExit": "0"}},
            ),
            events,
        )
        assert r.ok

        # 6. connect
        r = _send_and_await_response(
            daemon_conn,
            RequestFrame(
                id=6,
                op=WorkerOp.CONNECT,
                args={"adb_path": "/usr/bin/adb", "address": "127.0.0.1:16384"},
            ),
            events,
        )
        assert r.ok and r.result is not None and r.result["uuid"] == "fake-device-001"

        # 7. run
        r = _send_and_await_response(
            daemon_conn,
            RequestFrame(id=7, op=WorkerOp.RUN, args={"type": "Fight", "params": {"times": 1}}),
            events,
        )
        assert r.ok and r.result is not None
        task_id = int(r.result["task_id"])

        # 8. set_params
        r = _send_and_await_response(
            daemon_conn,
            RequestFrame(
                id=8,
                op=WorkerOp.SET_PARAMS,
                args={"task_id": task_id, "params": {"times": 3}},
            ),
            events,
        )
        assert r.ok

        # 9. status
        r = _send_and_await_response(daemon_conn, RequestFrame(id=9, op=WorkerOp.STATUS), events)
        assert r.ok and r.result is not None and r.result["connected"] is True

        # 10. stop
        r = _send_and_await_response(daemon_conn, RequestFrame(id=10, op=WorkerOp.STOP), events)
        assert r.ok

        # 11. screencap
        r = _send_and_await_response(
            daemon_conn,
            RequestFrame(id=11, op=WorkerOp.SCREENCAP, args={"fresh": False}),
            events,
        )
        assert r.ok and r.blob_data is not None
        assert Image.open(io.BytesIO(r.blob_data)).size == (1280, 720)

        # 12. click
        r = _send_and_await_response(
            daemon_conn,
            RequestFrame(id=12, op=WorkerOp.CLICK, args={"x": 120, "y": 340}),
            events,
        )
        assert r.ok

        # 13. back_to_home
        r = _send_and_await_response(
            daemon_conn, RequestFrame(id=13, op=WorkerOp.BACK_TO_HOME), events
        )
        assert r.ok

        # 14. log
        r = _send_and_await_response(
            daemon_conn,
            RequestFrame(id=14, op=WorkerOp.LOG, args={"level": "INFO", "message": "test"}),
            events,
        )
        assert r.ok

        # 15. destroy
        r = _send_and_await_response(daemon_conn, RequestFrame(id=15, op=WorkerOp.DESTROY), events)
        assert r.ok
        assert len(events) >= 1
        # Event sequence numbers are strictly increasing
        seqs = [ev.seq for ev in events]
        assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    finally:
        daemon_conn.close()
        worker_conn.close()
        worker_thread.join(timeout=3.0)
        assert not worker_thread.is_alive()


def test_worker_runtime_propagates_deferred_load_error() -> None:
    daemon_conn, worker_conn = multiprocessing.Pipe(duplex=True)
    load_err = MaacpError(
        ErrorCode.CORE_LOAD_FAILED,
        "missing lib",
        details={"platform_diagnosis": {"os": "linux"}},
    )
    runtime = WorkerRuntime(worker_conn, None, instance_id="broken", load_error=load_err)
    worker_thread = threading.Thread(target=runtime.run_forever, daemon=True)
    worker_thread.start()

    events: list[EventFrame] = []
    try:
        ping = _send_and_await_response(daemon_conn, RequestFrame(id=1, op=WorkerOp.PING), events)
        assert ping.ok is True

        hello = _send_and_await_response(daemon_conn, RequestFrame(id=2, op=WorkerOp.HELLO), events)
        assert hello.ok is False
        assert hello.error is not None
        assert hello.error["code"] == ErrorCode.CORE_LOAD_FAILED.value
        assert hello.error["details"]["platform_diagnosis"]["os"] == "linux"

        dest = _send_and_await_response(
            daemon_conn, RequestFrame(id=3, op=WorkerOp.DESTROY), events
        )
        assert dest.ok is True
    finally:
        daemon_conn.close()
        worker_conn.close()
        worker_thread.join(timeout=3.0)


def test_worker_subprocess_exits_with_70_when_stdin_lifeline_closes(tmp_path: Path) -> None:
    authkey = secrets.token_bytes(32)
    address, family, sock_path = _make_ipc_address("lifeline", tmp_path)

    env = dict(os.environ)
    env["MAACP_IPC_ADDRESS"] = address
    env["MAACP_IPC_AUTHKEY"] = authkey.hex()
    env["MAACP_CORE_BACKEND"] = "fake"
    env["MAACP_WORKER_PPID"] = str(os.getpid())

    try:
        with Listener(address, family=family, authkey=authkey) as listener:
            proc = subprocess.Popen(
                [sys.executable, "-m", "maacp.worker.main", "--instance", "lifeline-test"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            try:
                conn = listener.accept()
                with conn:
                    send_frame(conn, RequestFrame(id=1, op=WorkerOp.PING))
                    pong = recv_frame(conn)
                    assert isinstance(pong, ResponseFrame) and pong.ok is True

                    # Close stdin pipe to simulate abrupt parent death
                    assert proc.stdin is not None
                    proc.stdin.close()

                    rc = proc.wait(timeout=5.0)
                    assert rc == LIFELINE_EXIT_CODE
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)
    finally:
        if sock_path is not None:
            sock_path.unlink(missing_ok=True)


def test_worker_subprocess_hang_after_blocks_ping(tmp_path: Path) -> None:
    authkey = secrets.token_bytes(32)
    address, family, sock_path = _make_ipc_address("hang", tmp_path)

    env = dict(os.environ)
    env["MAACP_IPC_ADDRESS"] = address
    env["MAACP_IPC_AUTHKEY"] = authkey.hex()
    env["MAACP_CORE_BACKEND"] = "fake:hang_after=1"

    try:
        with Listener(address, family=family, authkey=authkey) as listener:
            proc = subprocess.Popen(
                [sys.executable, "-m", "maacp.worker.main", "--instance", "hang-test"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            try:
                conn = listener.accept()
                with conn:
                    send_frame(conn, RequestFrame(id=1, op=WorkerOp.RUN, args={"type": "Fight"}))
                    # Consume run response + first event before hang triggers
                    saw_run_res = False
                    saw_first_evt = False
                    deadline = time.monotonic() + 3.0
                    while not (saw_run_res and saw_first_evt) and time.monotonic() < deadline:
                        if conn.poll(0.2):
                            frame = recv_frame(conn)
                            if isinstance(frame, ResponseFrame) and frame.id == 1:
                                saw_run_res = True
                            elif isinstance(frame, EventFrame):
                                saw_first_evt = True
                    assert saw_run_res and saw_first_evt

                    # Give playback thread a brief moment to enter hung state
                    time.sleep(0.05)
                    send_frame(conn, RequestFrame(id=2, op=WorkerOp.PING))
                    # Worker is hung -> must NOT reply to ping within 0.3s
                    assert conn.poll(0.3) is False
            finally:
                proc.kill()
                proc.wait(timeout=5.0)
                if proc.stdin is not None:
                    proc.stdin.close()
    finally:
        if sock_path is not None:
            sock_path.unlink(missing_ok=True)
