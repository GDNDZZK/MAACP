# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for daemon lifecycle, locking, PID checks, spawn helpers, and graceful shutdown."""

from __future__ import annotations

import os
import socket
from pathlib import Path
from typing import Any

import psutil
import pytest

from maacp.config import Settings
from maacp.daemon import lifecycle
from maacp.daemon.control import DaemonRuntimeState
from maacp.daemon.lifecycle import (
    DaemonStateFile,
    acquire_server_lock,
    bind_listen_socket,
    build_daemon_urls,
    build_launch_args,
    cleanup_stale_runtime_files,
    is_daemon_alive,
    is_server_lock_held,
    perform_graceful_shutdown,
    read_daemon_state,
    write_daemon_state,
)
from maacp.daemon.security import write_token_file
from maacp.daemon.services import Services
from maacp.daemon.spawn import (
    CREATE_BREAKAWAY_FROM_JOB,
    CREATE_NEW_PROCESS_GROUP,
    CREATE_NO_WINDOW,
    DETACHED_PROCESS,
    build_detached_popen_kwargs,
    merge_launch_args,
    parse_launch_args,
)
from maacp.errors import ErrorCode, MaacpError
from maacp.instance.state import ActiveRunInfo, InstanceInfo, InstanceState
from maacp.paths import Paths
from maacp.store.db import Database
from maacp.store.refs import RefStore


def test_build_daemon_urls_and_launch_args(tmp_path: Path) -> None:
    assert build_daemon_urls("127.0.0.1", 52790) == (
        "http://127.0.0.1:52790/mcp",
        "http://127.0.0.1:52790/control",
    )
    assert build_daemon_urls("0.0.0.0", 52790) == (
        "http://127.0.0.1:52790/mcp",
        "http://127.0.0.1:52790/control",
    )
    assert build_daemon_urls("::", 52790) == (
        "http://[::1]:52790/mcp",
        "http://[::1]:52790/control",
    )
    assert build_daemon_urls("::1", 52790) == (
        "http://[::1]:52790/mcp",
        "http://[::1]:52790/control",
    )

    args = build_launch_args(
        host="127.0.0.1",
        port=0,
        data_dir=tmp_path,
        allow_remote=True,
        log_level="debug",
    )
    parsed = parse_launch_args(args)
    assert parsed["host"] == "127.0.0.1"
    assert parsed["port"] == 0
    assert parsed["allow_remote"] is True
    assert parsed["log_level"] == "DEBUG"

    merged = merge_launch_args(args, port=52800, log_level="warning")
    assert merged["host"] == "127.0.0.1"
    assert merged["port"] == 52800
    assert merged["log_level"] == "WARNING"
    assert merged["allow_remote"] is True


def test_daemon_state_file_roundtrip_and_lock(maacp_paths: Paths) -> None:
    state = DaemonStateFile(
        pid=os.getpid(),
        create_time=psutil.Process(os.getpid()).create_time(),
        exe="/usr/bin/python",
        host="127.0.0.1",
        port=52790,
        mcp_url="http://127.0.0.1:52790/mcp",
        control_url="http://127.0.0.1:52790/control",
        token_file=str(maacp_paths.token_file),
        started_at="2026-12-19T10:00:00Z",
        launch_args=["--host", "127.0.0.1", "--port", "0"],
        log_file=str(maacp_paths.daemon_log),
        win_shutdown_event=r"Local\maacp-shutdown-123",
    )
    write_daemon_state(maacp_paths, state)
    loaded = read_daemon_state(maacp_paths)
    assert loaded == state
    assert maacp_paths.daemon_pid.read_text(encoding="utf-8").strip() == str(os.getpid())

    # Corrupt JSON returns None cleanly
    maacp_paths.daemon_json.write_text("{bad json", encoding="utf-8")
    assert read_daemon_state(maacp_paths) is None


def test_server_lock_and_stale_cleanup_respects_lock(maacp_paths: Paths) -> None:
    lock = acquire_server_lock(maacp_paths)
    try:
        assert is_server_lock_held(maacp_paths) is True
        with pytest.raises(MaacpError) as exc_info:
            acquire_server_lock(maacp_paths)
        assert exc_info.value.code == ErrorCode.DATA_DIR_LOCKED

        # While lock is held, cleanup_stale_runtime_files MUST NOT delete files!
        maacp_paths.daemon_json.write_text("{}", encoding="utf-8")
        write_token_file(maacp_paths.token_file, "tok")
        assert cleanup_stale_runtime_files(maacp_paths) is False
        assert maacp_paths.daemon_json.is_file()
        assert maacp_paths.token_file.is_file()
    finally:
        lock.release()

    assert is_server_lock_held(maacp_paths) is False
    sock_file = maacp_paths.ipc_dir / "w-stale.sock"
    sock_file.write_text("", encoding="utf-8")
    assert cleanup_stale_runtime_files(maacp_paths) is True
    assert not maacp_paths.daemon_json.exists()
    assert not maacp_paths.token_file.exists()
    assert not sock_file.exists()


def test_is_daemon_alive_pid_reuse_and_http_checks(
    maacp_paths: Paths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Missing daemon.json
    alive, st = is_daemon_alive(maacp_paths, check_http=True)
    assert alive is False and st is None

    # 2. PID points to current pytest process (cmdline does NOT contain 'daemon run')
    fake_state = DaemonStateFile(
        pid=os.getpid(),
        create_time=psutil.Process(os.getpid()).create_time(),
        exe="/usr/bin/python",
        host="127.0.0.1",
        port=52790,
        mcp_url="http://127.0.0.1:52790/mcp",
        control_url="http://127.0.0.1:52790/control",
        token_file=str(maacp_paths.token_file),
        started_at="2026-12-19T10:00:00Z",
    )
    write_daemon_state(maacp_paths, fake_state)
    write_token_file(maacp_paths.token_file, "abc123")
    alive2, st2 = is_daemon_alive(maacp_paths, check_http=False, cleanup_stale=True)
    assert alive2 is False and st2 is None
    assert not maacp_paths.daemon_json.exists()

    # 3. Mocked matching process + matching HTTP health -> alive
    write_daemon_state(maacp_paths, fake_state)
    write_token_file(maacp_paths.token_file, "abc123")
    monkeypatch.setattr(lifecycle, "is_daemon_process_matching", lambda _s: True)

    class _MockClient:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def __enter__(self) -> _MockClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            pass

        def health(self, **_kw: Any) -> dict[str, Any]:
            return {"ok": True, "pid": fake_state.pid, "ready": True}

    monkeypatch.setattr(lifecycle, "DaemonControlClient", _MockClient)
    alive3, st3 = is_daemon_alive(maacp_paths, check_http=True)
    assert alive3 is True and st3 == fake_state

    # 4. HTTP returns mismatched PID -> stale
    class _MismatchClient(_MockClient):
        def health(self, **_kw: Any) -> dict[str, Any]:
            return {"ok": True, "pid": fake_state.pid + 1, "ready": True}

    monkeypatch.setattr(lifecycle, "DaemonControlClient", _MismatchClient)
    alive4, st4 = is_daemon_alive(maacp_paths, check_http=True, cleanup_stale=True)
    assert alive4 is False and st4 is None
    assert not maacp_paths.daemon_json.exists()


def test_bind_listen_socket_ephemeral_and_port_in_use() -> None:
    sock1, port1 = bind_listen_socket("127.0.0.1", 0)
    try:
        assert port1 > 0
        # Hold the port and verify a second non-SO_REUSEPORT bind conflicts
        sock2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock2.bind(("127.0.0.1", 0))
            sock2.listen(1)
            busy_port = sock2.getsockname()[1]
            with pytest.raises(MaacpError) as exc_info:
                bind_listen_socket("127.0.0.1", busy_port)
            assert exc_info.value.code == ErrorCode.PORT_IN_USE
        finally:
            sock2.close()
    finally:
        sock1.close()


def test_detached_popen_kwargs_posix_and_windows() -> None:
    posix_kw = build_detached_popen_kwargs(is_windows=False)
    assert posix_kw == {"start_new_session": True, "close_fds": True}

    win_kw = build_detached_popen_kwargs(is_windows=True, breakaway=True)
    assert win_kw["close_fds"] is True
    flags = win_kw["creationflags"]
    assert flags & CREATE_NEW_PROCESS_GROUP
    assert flags & DETACHED_PROCESS
    assert flags & CREATE_NO_WINDOW
    assert flags & CREATE_BREAKAWAY_FROM_JOB

    win_fb = build_detached_popen_kwargs(is_windows=True, breakaway=False)
    assert not (win_fb["creationflags"] & CREATE_BREAKAWAY_FROM_JOB)


@pytest.mark.asyncio
async def test_perform_graceful_shutdown_order(
    test_settings: Settings,
    test_db: Database,
    ref_store: RefStore,
) -> None:
    events: list[str] = []

    class _FakeRunMgr:
        async def stop(self, run_id: str, *, timeout_s: float = 15.0) -> dict[str, Any]:
            events.append(f"run_stop:{run_id}:{timeout_s > 0}")
            return {"ok": True}

    class _FakeInstMgr:
        _run_stopper = None

        def list_instances(self) -> list[InstanceInfo]:
            return [
                InstanceInfo(
                    instance_id="inst-1",
                    address="127.0.0.1:16384",
                    state=InstanceState.RUNNING,
                    run=ActiveRunInfo(
                        run_id="run_01SHUTDOWN",
                        type="Fight",
                        started_at="2026-12-19T10:00:00Z",
                    ),
                )
            ]

        async def shutdown_all(self, *, timeout_s: float = 30.0) -> None:
            events.append(f"shutdown_all:{timeout_s}")

    class _FakePrts:
        async def aclose(self) -> None:
            events.append("prts_aclose")

    class _FakeServer:
        should_exit = False

    services = Services(
        settings=test_settings,
        paths=test_settings.paths,
        db=test_db,
        refs=ref_store,
        instance_manager=_FakeInstMgr(),  # type: ignore[arg-type]
        run_manager=_FakeRunMgr(),  # type: ignore[arg-type]
        prts=_FakePrts(),  # type: ignore[arg-type]
    )
    state = DaemonRuntimeState(
        services=services,
        host="127.0.0.1",
        port=52790,
        mcp_url="http://127.0.0.1:52790/mcp",
        control_url="http://127.0.0.1:52790/control",
        launch_args=[],
        log_file=str(test_settings.paths.daemon_log),
        ready=True,
    )
    fake_server = _FakeServer()
    await perform_graceful_shutdown(
        services,
        state,
        fake_server,  # type: ignore[arg-type]
        timeout_s=10.0,
    )

    assert services.shutting_down is True
    assert state.shutting_down is True
    assert state.ready is False
    assert fake_server.should_exit is True
    assert events == [
        "run_stop:run_01SHUTDOWN:True",
        "shutdown_all:10.0",
        "prts_aclose",
    ]
