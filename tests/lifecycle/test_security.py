# SPDX-License-Identifier: AGPL-3.0-only
"""Lifecycle security tests against a real running MAACP daemon (IMPLEMENTATION_PLAN §5.4)."""

from __future__ import annotations

import contextlib
import os
import stat
from collections.abc import Iterator
from pathlib import Path

import httpx
import psutil
import pytest

from maacp.config import Settings
from maacp.daemon.lifecycle import read_daemon_state
from maacp.daemon.spawn import start_daemon, stop_daemon
from maacp.paths import Paths
from maacp.util.proc import terminate_process_tree

pytestmark = pytest.mark.lifecycle


@pytest.fixture
def running_daemon(tmp_path: Path) -> Iterator[tuple[Paths, dict[str, object], str]]:
    data_dir = tmp_path / "sec_home"
    data_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings.load(data_dir=data_dir, env={}, cli_overrides={"daemon.port": 0})
    paths = settings.paths
    status = start_daemon(settings, port=0)
    token = paths.token_file.read_text(encoding="utf-8").strip()
    try:
        yield paths, status, token
    finally:
        state = read_daemon_state(paths)
        with contextlib.suppress(Exception):
            stop_daemon(paths, timeout_s=5.0, force=True)
        if state is not None and psutil.pid_exists(state.pid):
            with contextlib.suppress(Exception):
                terminate_process_tree(state.pid, grace_timeout_s=1.0)


def test_daemon_token_file_posix_0600_permissions(
    running_daemon: tuple[Paths, dict[str, object], str],
) -> None:
    paths, _status, token = running_daemon
    assert len(token) == 64
    int(token, 16)
    if os.name == "posix":
        mode = stat.S_IMODE(paths.token_file.stat().st_mode)
        assert mode == 0o600, f"Expected token mode 0o600, got {oct(mode)}"


def test_daemon_rejects_missing_and_wrong_bearer_token_401(
    running_daemon: tuple[Paths, dict[str, object], str],
) -> None:
    _paths, status, token = running_daemon
    control_url = str(status["control_url"])
    mcp_url = str(status["mcp_url"])

    with httpx.Client(timeout=5.0, trust_env=False) as client:
        # Missing token -> 401 on /control/health, /control/status, /mcp
        for method, url in (
            ("GET", f"{control_url}/health"),
            ("GET", f"{control_url}/status"),
            ("POST", mcp_url),
        ):
            r = client.request(method, url)
            assert r.status_code == 401, f"{method} {url} -> {r.status_code}"
            assert r.json()["error"]["code"] == "AUTH_FAILED"

        # Wrong token -> 401
        for method, url in (
            ("GET", f"{control_url}/health"),
            ("GET", f"{control_url}/status"),
            ("POST", mcp_url),
        ):
            r = client.request(
                method,
                url,
                headers={"Authorization": f"Bearer {'0' * len(token)}"},
            )
            assert r.status_code == 401, f"{method} {url} -> {r.status_code}"
            assert r.json()["error"]["code"] == "AUTH_FAILED"

        # Valid token -> 200
        r_ok = client.get(
            f"{control_url}/health",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["ok"] is True


def test_daemon_rejects_bad_host_and_malicious_origin_403(
    running_daemon: tuple[Paths, dict[str, object], str],
) -> None:
    _paths, status, token = running_daemon
    control_url = str(status["control_url"])
    mcp_url = str(status["mcp_url"])
    port = status["port"]

    with httpx.Client(timeout=5.0, trust_env=False) as client:
        # DNS Rebinding: bad Host header -> 403 even with valid token
        for bad_host in ("evil.example.com:52790", "attacker.local", "127.0.0.1:1"):
            r_host = client.get(
                f"{control_url}/health",
                headers={
                    "Host": bad_host,
                    "Authorization": f"Bearer {token}",
                },
            )
            assert r_host.status_code == 403, f"Host={bad_host} -> {r_host.status_code}"
            assert r_host.json()["error"]["code"] == "AUTH_FAILED"

        # Malicious Origin header -> 403 even with valid token
        for bad_origin in (
            "https://evil.example.com",
            "http://localhost:9999",
            "null",
        ):
            r_origin = client.post(
                mcp_url,
                headers={
                    "Origin": bad_origin,
                    "Authorization": f"Bearer {token}",
                },
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            assert r_origin.status_code == 403, f"Origin={bad_origin} -> {r_origin.status_code}"
            assert r_origin.json()["error"]["code"] == "AUTH_FAILED"

        # Whitelisted loopback Host + Origin -> 200
        r_good = client.get(
            f"{control_url}/status",
            headers={
                "Host": f"localhost:{port}",
                "Origin": f"http://localhost:{port}",
                "Authorization": f"Bearer {token}",
            },
        )
        assert r_good.status_code == 200
        assert r_good.json()["ok"] is True
