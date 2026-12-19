# SPDX-License-Identifier: AGPL-3.0-only
"""Native C ABI tests compiling `fake_maacore.c` and exercising `CtypesBackend`."""

from __future__ import annotations

import gc
import io
import os
import secrets
import shutil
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

from maacp.core.binding import CORE_SYMBOL_SPECS, EXCLUDED_WIN32_SYMBOLS
from maacp.core.enums import AsstMsg
from maacp.core.loader import load_core
from maacp.errors import ErrorCode, MaacpError
from maacp.util.platform import get_platform_info
from maacp.worker.backend import _ACTIVE_CALLBACKS, CtypesBackend
from maacp.worker.fake_scenarios import EventRecorder
from maacp.worker.protocol import (
    ClickArgs,
    ConnectArgs,
    ConnectExtras,
    EventFrame,
    InitArgs,
    LogArgs,
    RequestFrame,
    ResponseFrame,
    RunArgs,
    ScreencapArgs,
    SetInstanceOptionsArgs,
    SetParamsArgs,
    WorkerOp,
    recv_frame,
    send_frame,
)

pytestmark = pytest.mark.native

NATIVE_SOURCE = Path(__file__).resolve().parent / "fake_maacore.c"


def _compile_fake_maacore(out_dir: Path) -> Path:
    pinfo = get_platform_info()
    out_dir.mkdir(parents=True, exist_ok=True)
    out_lib = out_dir / pinfo.maacore_lib_name

    if pinfo.is_windows:
        cl = shutil.which("cl")
        gcc = shutil.which("gcc")
        if cl:
            cmd = [cl, "/nologo", "/LD", "/O2", str(NATIVE_SOURCE), f"/Fe:{out_lib}"]
        elif gcc:
            cmd = [
                gcc,
                "-shared",
                "-O2",
                "-Wall",
                "-Wextra",
                str(NATIVE_SOURCE),
                "-o",
                str(out_lib),
            ]
        else:
            pytest.skip("No C compiler (cl/gcc) available on Windows")
    elif pinfo.is_macos:
        cc = shutil.which("clang") or shutil.which("cc") or shutil.which("gcc")
        if not cc:
            pytest.skip("No C compiler available on macOS")
        cmd = [
            cc,
            "-dynamiclib",
            "-fPIC",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-pthread",
            str(NATIVE_SOURCE),
            "-o",
            str(out_lib),
        ]
    else:
        cc = shutil.which("gcc") or shutil.which("cc") or shutil.which("clang")
        if not cc:
            pytest.skip("No C compiler available on Linux")
        cmd = [
            cc,
            "-shared",
            "-fPIC",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-pthread",
            str(NATIVE_SOURCE),
            "-o",
            str(out_lib),
        ]

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)
    assert proc.returncode == 0, (
        f"Failed to compile fake_maacore.c ({' '.join(cmd)}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    assert out_lib.is_file(), f"Expected compiled library at {out_lib}"
    return out_lib


@pytest.fixture(scope="module")
def compiled_fake_maacore_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    build_dir = tmp_path_factory.mktemp("fake_maacore_lib")
    _compile_fake_maacore(build_dir)
    return build_dir


def test_loader_binds_all_non_win32_symbols_and_excludes_win32(
    compiled_fake_maacore_dir: Path,
) -> None:
    lib = load_core(compiled_fake_maacore_dir)
    try:
        assert lib.get_version() == "v6.23.5-fake-native"
        assert lib.get_null_size() == (1 << 64) - 1
        assert lib.missing_optional == ()

        expected_symbols = {spec.name for spec in CORE_SYMBOL_SPECS}
        assert lib.bound_symbols == expected_symbols

        for forbidden in EXCLUDED_WIN32_SYMBOLS:
            assert not lib.has_symbol(forbidden)
            assert not hasattr(lib, forbidden)

        # Verify every bound function has exact argtypes/restype configured
        for spec in CORE_SYMBOL_SPECS:
            fn = getattr(lib, spec.name)
            assert fn is not None
            assert list(fn.argtypes) == list(spec.argtypes)
            assert fn.restype == spec.restype
    finally:
        lib.close()


def test_ctypes_backend_full_lifecycle_cross_thread_utf8_and_image(
    compiled_fake_maacore_dir: Path,
    tmp_path: Path,
) -> None:
    recorded_path = tmp_path / "recorded.jsonl"
    recorder = EventRecorder(recorded_path)
    backend = CtypesBackend(compiled_fake_maacore_dir, event_recorder=recorder)

    received: list[tuple[int, dict[str, Any], float]] = []
    all_done = threading.Event()

    def on_event(msg_id: int, details: dict[str, Any], ts: float) -> None:
        received.append((msg_id, details, ts))
        if msg_id == int(AsstMsg.AllTasksCompleted):
            all_done.set()

    backend.set_event_callback(on_event)

    try:
        hello = backend.hello()
        assert hello.core_version == "v6.23.5-fake-native"
        assert hello.pid == os.getpid()

        init_res = backend.init(
            InitArgs(
                user_dir=str(tmp_path / "core-user"),
                resource_dirs=[str(tmp_path / "res-base"), str(tmp_path / "res-overlay")],
                static_options={"CpuOCR": "1"},
            )
        )
        assert len(init_res["resource_dirs"]) == 2

        assert backend.create() == {"created": True}
        assert id(backend) in _ACTIVE_CALLBACKS

        opts_res = backend.set_instance_options(
            SetInstanceOptionsArgs(
                options={
                    "TouchMode": "maatouch",
                    "DeploymentWithPause": "0",
                    "AdbLiteEnabled": "0",
                    "KillAdbOnExit": "0",
                }
            )
        )
        assert opts_res["options"]["TouchMode"] == "maatouch"

        # Reset image control flags before connect/screencap
        backend.log(LogArgs(level="FAKE_CTRL", message="RESET"))

        conn_res = backend.connect(
            ConnectArgs(
                adb_path="/usr/bin/adb",
                address="127.0.0.1:16384",
                config="General",
                extras=ConnectExtras(name="MuMuEmulator12", json={"index": 0}),
                timeout_s=5.0,
            )
        )
        assert conn_res.uuid == "fake-native-uuid-001"
        assert conn_res.resolution is not None
        assert (conn_res.resolution.w, conn_res.resolution.h) == (1280, 720)
        assert conn_res.screencap_method == "FakeNative"
        assert conn_res.screencap_cost_ms == 4
        assert conn_res.touch_mode == "maatouch"

        # Run task -> pthread triggers callbacks whose C buffers are overwritten with 'X'
        run_res = backend.run(RunArgs(type="Fight", params={"stage": "1-7"}))
        assert run_res.task_id >= 1
        assert all_done.wait(timeout=5.0), "Timed out waiting for pthread AllTasksCompleted"

        # Verify UTF-8 Chinese text survived immediate C buffer overwrite/free via string_at()
        subtask_starts = [d for m, d, _ in received if m == int(AsstMsg.SubTaskStart)]
        assert subtask_starts
        assert subtask_starts[0]["subtask"] == "剿灭作战-龙门市区"

        # Verify ReportRequest(30000) was discarded and NEVER forwarded to callback
        assert not any(m == int(AsstMsg.ReportRequest) for m, _, _ in received)

        # Verify set_params & invalid task append
        assert backend.set_params(SetParamsArgs(task_id=run_res.task_id, params={"times": 5})) == {
            "task_id": run_res.task_id,
            "updated": True,
        }
        with pytest.raises(MaacpError) as append_exc:
            backend.run(RunArgs(type="InvalidTask", params={}))
        assert append_exc.value.code is ErrorCode.TASK_APPEND_FAILED

        # Status check (UUID + tasks list)
        st = backend.status()
        assert st.connected is True
        assert st.uuid == "fake-native-uuid-001"
        assert run_res.task_id in st.tasks

        # 16 MiB buffer PNG screencap
        sc_meta, png_bytes = backend.screencap(ScreencapArgs(fresh=True))
        assert sc_meta.format == "png"
        assert sc_meta.bytes == len(png_bytes)
        assert (sc_meta.width, sc_meta.height) == (4, 3)
        img = Image.open(io.BytesIO(png_bytes))
        assert img.size == (4, 3)

        # Fallback to AsstGetImageBgr when AsstGetImage returns AsstGetNullSize()
        backend.log(LogArgs(level="FAKE_CTRL", message="FAIL_PNG"))
        bgr_meta, bgr_bytes = backend.screencap(ScreencapArgs(fresh=False))
        assert bgr_meta.format == "bgr"
        assert len(bgr_bytes) == 36

        # Both PNG and BGR returning AsstGetNullSize() raises MaacpError
        backend.log(LogArgs(level="FAKE_CTRL", message="FAIL_BOTH"))
        with pytest.raises(MaacpError) as img_exc:
            backend.screencap(ScreencapArgs(fresh=False))
        assert img_exc.value.code is ErrorCode.INTERNAL
        backend.log(LogArgs(level="FAKE_CTRL", message="RESET"))

        # Click, back_to_home, stop
        click_res = backend.click(ClickArgs(x=640, y=360))
        assert click_res["x"] == 640 and click_res["y"] == 360
        assert backend.back_to_home() == {"ok": True}
        assert backend.stop() == {"stopped": True}

        # Event recorder wrote JSONL lines
        assert recorded_path.is_file()
        assert len(recorded_path.read_text(encoding="utf-8").splitlines()) >= 5
    finally:
        assert backend.destroy() == {"destroyed": True}
        assert id(backend) not in _ACTIVE_CALLBACKS
        # Idempotent second destroy
        assert backend.destroy() == {"destroyed": True}


def test_ctypes_backend_connect_failure_and_gc_safety(
    compiled_fake_maacore_dir: Path,
) -> None:
    backend = CtypesBackend(compiled_fake_maacore_dir)
    burst_events: list[dict[str, Any]] = []
    burst_done = threading.Event()

    def on_event(msg_id: int, details: dict[str, Any], _ts: float) -> None:
        if msg_id == int(AsstMsg.SubTaskExtraInfo):
            burst_events.append(details)
        elif msg_id == int(AsstMsg.AllTasksCompleted):
            burst_done.set()

    backend.set_event_callback(on_event)
    try:
        backend.create()
        # Failed connect propagates CONNECT_FAILED
        with pytest.raises(MaacpError) as exc_info:
            backend.connect(
                ConnectArgs(
                    adb_path="/usr/bin/adb",
                    address="fail://connect",
                    config="General",
                    timeout_s=5.0,
                )
            )
        assert exc_info.value.code is ErrorCode.CONNECT_FAILED

        # Burst 120 callbacks from pthread while aggressively running gc.collect()
        backend.run(RunArgs(type="BurstCallbacks", params={}))
        for _ in range(10):
            gc.collect()
            if burst_done.is_set():
                break
            time.sleep(0.01)

        assert burst_done.wait(timeout=5.0)
        assert len(burst_events) == 120
        assert burst_events[0]["label"] == "剿灭-0"
        assert burst_events[-1]["label"] == "剿灭-119"
    finally:
        backend.destroy()
        assert id(backend) not in _ACTIVE_CALLBACKS


def test_worker_subprocess_with_native_fake_maacore(
    compiled_fake_maacore_dir: Path,
    tmp_path: Path,
) -> None:
    """Spawn a real worker subprocess backed by compiled `libMaaCore` over IPC."""
    authkey = secrets.token_bytes(32)
    sock_path: Path | None = None
    if sys.platform == "win32":
        address = rf"\\.\pipe\maacp-test-native-{os.getpid()}-{secrets.token_hex(4)}"
        family = "AF_PIPE"
    else:
        candidate = tmp_path / "worker-native.sock"
        if len(str(candidate).encode("utf-8")) <= 94:
            sock_path = candidate
        else:
            tmp_dir = Path(tempfile.gettempdir())
            if len(str(tmp_dir).encode("utf-8")) > 60:
                tmp_dir = Path("/tmp")
            sock_path = tmp_dir / f"maacp-t-{secrets.token_hex(6)}.sock"
            if len(str(sock_path).encode("utf-8")) > 94:
                sock_path = Path("/tmp") / f"maacp-t-{secrets.token_hex(6)}.sock"
        address = str(sock_path)
        family = "AF_UNIX"

    env = dict(os.environ)
    env["MAACP_IPC_ADDRESS"] = address
    env["MAACP_IPC_AUTHKEY"] = authkey.hex()
    env["MAACP_CORE_DIR"] = str(compiled_fake_maacore_dir)
    env["MAACP_CORE_BACKEND"] = "ctypes"
    env["MAACP_WORKER_PPID"] = str(os.getpid())

    try:
        with Listener(address, family=family, authkey=authkey) as listener:
            proc = subprocess.Popen(
                [sys.executable, "-m", "maacp.worker.main", "--instance", "native-e2e"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            try:
                conn = listener.accept()
                with conn:
                    send_frame(conn, RequestFrame(id=1, op=WorkerOp.HELLO))
                    hello_resp = recv_frame(conn)
                    assert isinstance(hello_resp, ResponseFrame)
                    assert hello_resp.ok is True
                    assert hello_resp.result is not None
                    assert hello_resp.result["core_version"] == "v6.23.5-fake-native"

                    send_frame(conn, RequestFrame(id=2, op=WorkerOp.CREATE))
                    create_resp = recv_frame(conn)
                    assert isinstance(create_resp, ResponseFrame) and create_resp.ok is True

                    send_frame(
                        conn,
                        RequestFrame(
                            id=3,
                            op=WorkerOp.CONNECT,
                            args={"adb_path": "/usr/bin/adb", "address": "127.0.0.1:16384"},
                        ),
                    )
                    connect_resp: ResponseFrame | None = None
                    events: list[EventFrame] = []
                    while connect_resp is None:
                        frame = recv_frame(conn)
                        if isinstance(frame, EventFrame):
                            events.append(frame)
                        elif isinstance(frame, ResponseFrame) and frame.id == 3:
                            connect_resp = frame

                    assert connect_resp.ok is True
                    assert connect_resp.result is not None
                    assert connect_resp.result["uuid"] == "fake-native-uuid-001"
                    assert len(events) >= 1

                    send_frame(
                        conn, RequestFrame(id=4, op=WorkerOp.SCREENCAP, args={"fresh": True})
                    )
                    sc_resp: ResponseFrame | None = None
                    while sc_resp is None:
                        frame = recv_frame(conn)
                        if isinstance(frame, ResponseFrame) and frame.id == 4:
                            sc_resp = frame
                    assert sc_resp.ok is True
                    assert sc_resp.blob_data is not None
                    assert Image.open(io.BytesIO(sc_resp.blob_data)).size == (4, 3)

                    send_frame(conn, RequestFrame(id=5, op=WorkerOp.DESTROY))
                    destroy_resp: ResponseFrame | None = None
                    while destroy_resp is None:
                        frame = recv_frame(conn)
                        if isinstance(frame, ResponseFrame) and frame.id == 5:
                            destroy_resp = frame
                    assert destroy_resp.ok is True
            finally:
                if proc.stdin is not None:
                    proc.stdin.close()
                rc = proc.wait(timeout=10)
                assert rc == 0, (
                    f"Worker exited with {rc}; stderr:\n"
                    f"{proc.stderr.read().decode('utf-8', errors='replace') if proc.stderr else ''}"
                )
    finally:
        if sock_path is not None:
            sock_path.unlink(missing_ok=True)
