# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for daemon security tokens, Host/Origin whitelist, and ASGI middleware."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import httpx
import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from maacp.daemon.security import (
    DaemonSecurityMiddleware,
    SecurityConfig,
    generate_token,
    is_loopback_host,
    read_token_file,
    write_token_file,
)


def test_token_generation_and_file_permissions(tmp_path: Path) -> None:
    t1 = generate_token()
    t2 = generate_token()
    assert len(t1) == 64
    assert t1 != t2
    int(t1, 16)  # valid hex

    tok_file = tmp_path / "run" / "token"
    write_token_file(tok_file, t1)
    assert read_token_file(tok_file) == t1
    assert read_token_file(tmp_path / "missing") is None

    if os.name == "posix":
        mode = stat.S_IMODE(tok_file.stat().st_mode)
        assert mode == 0o600


def test_is_loopback_host() -> None:
    assert is_loopback_host("127.0.0.1") is True
    assert is_loopback_host("localhost") is True
    assert is_loopback_host("::1") is True
    assert is_loopback_host("[::1]") is True
    assert is_loopback_host("127.0.1.1") is True
    assert is_loopback_host("0.0.0.0") is False
    assert is_loopback_host("::") is False
    assert is_loopback_host("192.168.1.10") is False
    assert is_loopback_host("evil.example.com") is False


def test_security_config_host_and_origin_validation() -> None:
    cfg = SecurityConfig(token="secret-abc", bind_host="127.0.0.1", port=52790)

    assert cfg.is_host_allowed("127.0.0.1:52790") is True
    assert cfg.is_host_allowed("localhost:52790") is True
    assert cfg.is_host_allowed("[::1]:52790") is True
    assert cfg.is_host_allowed("LOCALHOST:52790") is True
    assert cfg.is_host_allowed("127.0.0.1:9999") is False
    assert cfg.is_host_allowed("evil.com:52790") is False
    assert cfg.is_host_allowed(None) is False
    assert cfg.is_host_allowed("") is False

    # Origin
    assert cfg.is_origin_allowed(None) is True
    assert cfg.is_origin_allowed("") is True
    assert cfg.is_origin_allowed("http://127.0.0.1:52790") is True
    assert cfg.is_origin_allowed("https://localhost:52790") is True
    assert cfg.is_origin_allowed("http://[::1]:52790") is True
    assert cfg.is_origin_allowed("http://evil.example.com") is False
    assert cfg.is_origin_allowed("http://127.0.0.1:9999") is False
    assert cfg.is_origin_allowed("null") is False
    assert cfg.is_origin_allowed("javascript://127.0.0.1:52790") is False
    assert cfg.is_origin_allowed("http://user:pass@127.0.0.1:52790") is False

    # Allow remote + custom allowed_hosts
    remote_cfg = SecurityConfig(
        token="secret-abc",
        bind_host="0.0.0.0",
        port=52790,
        allow_remote=True,
        allowed_hosts=["myhost.local", "10.0.0.5:52790", "fe80::1"],
    )
    assert remote_cfg.is_host_allowed("myhost.local:52790") is True
    assert remote_cfg.is_host_allowed("10.0.0.5:52790") is True
    assert remote_cfg.is_host_allowed("[fe80::1]:52790") is True
    assert remote_cfg.is_origin_allowed("http://myhost.local:52790") is True
    assert remote_cfg.is_host_allowed("other.local:52790") is False

    # Token validation
    assert cfg.is_token_valid("Bearer secret-abc") is True
    assert cfg.is_token_valid("bearer secret-abc") is True
    assert cfg.is_token_valid("Bearer wrong") is False
    assert cfg.is_token_valid("Basic secret-abc") is False
    assert cfg.is_token_valid(None) is False
    assert cfg.is_token_valid("Bearer café") is False


@pytest.mark.asyncio
async def test_security_middleware_asgi() -> None:
    shutting_down = False
    cfg = SecurityConfig(
        token="tok-123456",
        bind_host="127.0.0.1",
        port=52790,
        shutting_down_fn=lambda: shutting_down,
    )

    async def ok_endpoint(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    app = Starlette(middleware=[Middleware(DaemonSecurityMiddleware, config=cfg)])
    app.add_route("/control/health", ok_endpoint, methods=["GET"])
    app.add_route("/mcp", ok_endpoint, methods=["POST"])

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://127.0.0.1:52790",
    ) as client:
        # Missing token -> 401
        r = await client.get("/control/health")
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "AUTH_FAILED"

        # Wrong token -> 401
        r = await client.get("/control/health", headers={"Authorization": "Bearer wrong"})
        assert r.status_code == 401

        # Non-ASCII Bearer token -> 401 (never 500 TypeError from hmac.compare_digest)
        r = await client.get(
            "/control/health",
            headers=[(b"authorization", "Bearer café".encode("latin-1"))],
        )
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "AUTH_FAILED"

        # Bad Host -> 403 (even with valid token)
        r = await client.get(
            "/control/health",
            headers={"Host": "evil.com:52790", "Authorization": "Bearer tok-123456"},
        )
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "AUTH_FAILED"

        # Bad Origin -> 403 (even with valid token)
        r = await client.post(
            "/mcp",
            headers={
                "Origin": "https://evil.example.com",
                "Authorization": "Bearer tok-123456",
            },
        )
        assert r.status_code == 403

        # Valid Host + valid Origin + valid token -> 200
        r = await client.post(
            "/mcp",
            headers={
                "Origin": "http://127.0.0.1:52790",
                "Authorization": "Bearer tok-123456",
            },
        )
        assert r.status_code == 200
        assert r.json() == {"ok": True}

        # Shutting down -> /mcp returns 503 DAEMON_SHUTTING_DOWN, /control/health still 200
        shutting_down = True
        r_mcp = await client.post("/mcp", headers={"Authorization": "Bearer tok-123456"})
        assert r_mcp.status_code == 503
        assert r_mcp.json()["error"]["code"] == "DAEMON_SHUTTING_DOWN"

        r_health = await client.get(
            "/control/health", headers={"Authorization": "Bearer tok-123456"}
        )
        assert r_health.status_code == 200
