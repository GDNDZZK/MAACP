# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for `/control/*` endpoints and `DaemonControlClient`."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
import respx
from starlette.applications import Starlette

from maacp.config import Settings
from maacp.daemon.client import DaemonControlClient
from maacp.daemon.control import DaemonRuntimeState, mount_control_routes
from maacp.daemon.services import Services
from maacp.errors import ErrorCode, MaacpError
from maacp.instance.state import ActiveRunInfo, InstanceInfo, InstanceState, WorkerInfo
from maacp.store.blobs import BlobStore
from maacp.store.db import Database
from maacp.store.refs import RefStore


class _FakeInstaller:
    def current_status(self) -> dict[str, Any]:
        return {
            "installed": True,
            "version": "v6.23.5",
            "path": "/fake/core/v6.23.5",
            "source": "github",
            "previous_version": "v6.23.0",
            "resource_sha": "abcdef1234567890",
            "resource_last_updated": "2026-12-19 10:00:00",
            "activity_updated_at": "2026-12-19T10:00:00Z",
            "activity_stale": False,
        }


class _FakeInstanceManager:
    def list_instances(self) -> list[InstanceInfo]:
        return [
            InstanceInfo(
                instance_id="mumu-16384",
                address="127.0.0.1:16384",
                state=InstanceState.RUNNING,
                uuid="dev-uuid-1",
                run=ActiveRunInfo(
                    run_id="run_01TEST",
                    type="Fight",
                    started_at="2026-12-19T10:00:00Z",
                    elapsed_s=12.5,
                ),
                worker=WorkerInfo(pid=43210, stale=False, restarts=0),
            )
        ]


@pytest.mark.asyncio
async def test_control_routes_health_status_shutdown(
    test_settings: Settings,
    test_db: Database,
    ref_store: RefStore,
) -> None:
    services = Services(
        settings=test_settings,
        paths=test_settings.paths,
        db=test_db,
        refs=ref_store,
        installer=_FakeInstaller(),  # type: ignore[arg-type]
        instance_manager=_FakeInstanceManager(),  # type: ignore[arg-type]
    )
    state = DaemonRuntimeState(
        services=services,
        host="127.0.0.1",
        port=52790,
        mcp_url="http://127.0.0.1:52790/mcp",
        control_url="http://127.0.0.1:52790/control",
        launch_args=["--host", "127.0.0.1", "--port", "0"],
        log_file=str(test_settings.paths.daemon_log),
        ready=True,
    )
    state.bind_loop(asyncio.get_running_loop())

    app = Starlette()
    mount_control_routes(app, state)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:52790") as client:
        r_health = await client.get("/control/health")
        assert r_health.status_code == 200
        h = r_health.json()
        assert h["ok"] is True
        assert h["ready"] is True
        assert h["shutting_down"] is False

        r_status = await client.get("/control/status")
        assert r_status.status_code == 200
        st = r_status.json()
        assert st["core"]["version"] == "v6.23.5"
        assert st["resource"]["sha"] == "abcdef1234567890"
        assert len(st["instances"]) == 1
        assert st["instances"][0]["instance_id"] == "mumu-16384"
        assert st["instances"][0]["run"]["run_id"] == "run_01TEST"

        r_stop = await client.post("/control/shutdown", json={"timeout_s": 12.0})
        assert r_stop.status_code == 202
        body = r_stop.json()
        assert body["accepted"] is True
        assert body["initiated"] is True
        assert body["timeout_s"] == 12.0
        assert state.shutting_down is True
        assert services.shutting_down is True
        assert state.shutdown_event is not None and state.shutdown_event.is_set()

        # Idempotent second shutdown request
        r_stop2 = await client.post("/control/shutdown", json={"timeout_s": 5.0})
        assert r_stop2.status_code == 202
        assert r_stop2.json()["initiated"] is False

        # Health now reports shutting_down=True and ready=False
        r_health2 = await client.get("/control/health")
        assert r_health2.json()["ready"] is False
        assert r_health2.json()["shutting_down"] is True


@respx.mock
def test_daemon_control_client_success_and_errors() -> None:
    base = "http://127.0.0.1:52790/control"
    respx.get(f"{base}/health").mock(
        return_value=httpx.Response(200, json={"ok": True, "pid": 123, "ready": True})
    )
    respx.get(f"{base}/status").mock(
        return_value=httpx.Response(200, json={"ok": True, "pid": 123, "instances": []})
    )
    respx.post(f"{base}/shutdown").mock(
        return_value=httpx.Response(202, json={"ok": True, "accepted": True})
    )

    with DaemonControlClient(base, "my-token") as client:
        assert client.health()["pid"] == 123
        assert client.status()["instances"] == []
        assert client.shutdown(timeout_s=10.0)["accepted"] is True

    # 401 -> AUTH_FAILED
    respx.get(f"{base}/health").mock(return_value=httpx.Response(401, json={"ok": False}))
    with (
        DaemonControlClient(base, "bad-token") as client,
        pytest.raises(MaacpError) as exc_info,
    ):
        client.health()
    assert exc_info.value.code == ErrorCode.AUTH_FAILED

    # Connection error -> DAEMON_UNAVAILABLE
    respx.get(f"{base}/health").mock(side_effect=httpx.ConnectError("refused"))
    with (
        DaemonControlClient(base, "my-token") as client,
        pytest.raises(MaacpError) as exc_info2,
    ):
        client.health()
    assert exc_info2.value.code == ErrorCode.DAEMON_UNAVAILABLE


def test_control_status_fallback_without_installer(test_settings: Settings) -> None:
    db = Database(test_settings.paths.db_file)
    try:
        refs = RefStore(db, BlobStore(test_settings.paths.blobs_dir))
        services = Services(
            settings=test_settings,
            paths=test_settings.paths,
            db=db,
            refs=refs,
        )
        state = DaemonRuntimeState(
            services=services,
            host="127.0.0.1",
            port=52790,
            mcp_url="http://127.0.0.1:52790/mcp",
            control_url="http://127.0.0.1:52790/control",
            launch_args=[],
            log_file=str(test_settings.paths.daemon_log),
        )
        payload = state.build_status_payload()
        assert payload["core"]["installed"] is False
        assert payload["instances"] == []
    finally:
        db.close()
