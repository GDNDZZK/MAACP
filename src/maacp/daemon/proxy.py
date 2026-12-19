# SPDX-License-Identifier: AGPL-3.0-only
"""Stdio-to-Streamable-HTTP MCP proxy built on `FastMCP.as_proxy`.

Implements ARCHITECTURE.md §2.9:
- Uses `FastMCP.as_proxy(ProxyClient(StreamableHttpTransport(...)), name="maacp")`.
- Automatically reloads `daemon.json` and `run/token` across daemon restarts.
- On connection failure, retries once after reloading state (and auto-starting the
  daemon when `autostart=True`), raising `DAEMON_UNAVAILABLE` if still unreachable.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import secrets
from typing import Any

import httpx
from fastmcp import FastMCP
from fastmcp.client.client import ClientSessionState
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.proxy import FastMCPProxy, ProxyClient
from mcp.shared.exceptions import McpError

from maacp.config import Settings
from maacp.daemon.lifecycle import (
    is_daemon_alive,
    read_daemon_state,
    resolve_daemon_token,
)
from maacp.daemon.spawn import start_daemon
from maacp.errors import ErrorCode, MaacpError
from maacp.paths import Paths

logger = logging.getLogger("maacp.daemon.proxy")

_DEFAULT_HTTP_TIMEOUT = httpx.Timeout(30.0, read=300.0)


def _create_loopback_http_client(
    headers: dict[str, str] | None = None,
    timeout: httpx.Timeout | None = None,
    auth: httpx.Auth | None = None,
    **extra: Any,
) -> httpx.AsyncClient:
    """Create an `httpx.AsyncClient` with `trust_env=False` so proxies don't intercept loopback."""
    kwargs: dict[str, Any] = {
        **extra,
        "timeout": timeout or _DEFAULT_HTTP_TIMEOUT,
        "trust_env": False,
    }
    if headers is not None:
        kwargs["headers"] = headers
    if auth is not None:
        kwargs["auth"] = auth
    return httpx.AsyncClient(**kwargs)


def make_streamable_http_transport(mcp_url: str, token: str) -> StreamableHttpTransport:
    """Create a `StreamableHttpTransport` authenticated with `Authorization: Bearer <token>`."""
    return StreamableHttpTransport(
        mcp_url,
        headers={"Authorization": f"Bearer {token}"},
        httpx_client_factory=_create_loopback_http_client,
    )


def resolve_daemon_endpoint(paths: Paths) -> tuple[str, str] | None:
    """Read `(mcp_url, token)` from `daemon.json` and `run/token` if present."""
    state = read_daemon_state(paths)
    if state is None:
        return None
    token = resolve_daemon_token(paths, state)
    if not token:
        return None
    return state.mcp_url, token


class ReconnectingProxyClient(ProxyClient[StreamableHttpTransport]):
    """`ProxyClient` subclass tracking `daemon.json`/token changes and reconnecting once."""

    def __init__(
        self,
        mcp_url: str,
        token: str,
        *,
        settings: Settings,
        autostart: bool = False,
        host_override: str | None = None,
        port_override: int | None = None,
    ) -> None:
        self._maacp_settings = settings
        self._maacp_paths = settings.paths
        self._maacp_autostart = autostart
        self._maacp_host_override = host_override
        self._maacp_port_override = port_override
        self._maacp_url = mcp_url
        self._maacp_token = token
        transport = make_streamable_http_transport(mcp_url, token)
        super().__init__(transport)

    @property
    def current_mcp_url(self) -> str:
        return self._maacp_url

    @property
    def current_token(self) -> str:
        return self._maacp_token

    def _refresh_transport_from_disk(self) -> bool:
        """Reload `(mcp_url, token)` from `daemon.json` if updated on disk.

        Returns True if the transport endpoint/token changed.
        """
        endpoint = resolve_daemon_endpoint(self._maacp_paths)
        if endpoint is None:
            return False
        new_url, new_token = endpoint
        if new_url != self._maacp_url or new_token != self._maacp_token:
            logger.info(
                "Reloaded daemon endpoint for proxy (url=%s)",
                new_url,
            )
            self._maacp_url = new_url
            self._maacp_token = new_token
            self.transport = make_streamable_http_transport(new_url, new_token)
            return True
        return False

    def new(self) -> ReconnectingProxyClient:
        """Create a fresh per-request client picking up any updated daemon URL/token."""
        self._refresh_transport_from_disk()
        cloned = copy.copy(self)
        cloned._session_state = ClientSessionState()
        cloned.transport = make_streamable_http_transport(self._maacp_url, self._maacp_token)
        cloned.name += f":{secrets.token_hex(2)}"
        return cloned

    async def _recover_endpoint(self) -> bool:
        """Attempt to reload a restarted daemon's endpoint, or auto-start if configured."""
        alive, state = await asyncio.to_thread(
            is_daemon_alive,
            self._maacp_paths,
            check_http=True,
            cleanup_stale=True,
        )
        if alive and state is not None:
            token = resolve_daemon_token(self._maacp_paths, state)
            if token:
                self._maacp_url = state.mcp_url
                self._maacp_token = token
                self.transport = make_streamable_http_transport(state.mcp_url, token)
                return True

        if not self._maacp_autostart:
            return False

        logger.info("Daemon unreachable from proxy; attempting auto-start")
        try:
            await asyncio.to_thread(
                start_daemon,
                self._maacp_settings,
                host=self._maacp_host_override,
                port=self._maacp_port_override,
            )
        except MaacpError as exc:
            logger.warning("Auto-start daemon during proxy recovery failed: %s", exc)
            return False

        endpoint = resolve_daemon_endpoint(self._maacp_paths)
        if endpoint is None:
            return False
        new_url, new_token = endpoint
        self._maacp_url = new_url
        self._maacp_token = new_token
        self.transport = make_streamable_http_transport(new_url, new_token)
        return True

    async def __aenter__(self) -> ReconnectingProxyClient:
        try:
            await super().__aenter__()
            return self
        except (RuntimeError, httpx.HTTPError, OSError, McpError) as first_exc:
            logger.warning(
                "Proxy connection to %s failed (%s); attempting single reconnect",
                self._maacp_url,
                first_exc,
            )
            self._reset_session_state(full=True)
            recovered = await self._recover_endpoint()
            if not recovered:
                raise MaacpError(
                    ErrorCode.DAEMON_UNAVAILABLE,
                    f"MAACP daemon is unavailable at {self._maacp_url}: {first_exc}",
                    details={"mcp_url": self._maacp_url},
                    hint=(
                        "请运行 `maacp daemon status` 检查 daemon 状态，"
                        "或运行 `maacp daemon start` 启动。"
                    ),
                ) from first_exc
            try:
                await super().__aenter__()
                return self
            except (RuntimeError, httpx.HTTPError, OSError, McpError) as second_exc:
                self._reset_session_state(full=True)
                raise MaacpError(
                    ErrorCode.DAEMON_UNAVAILABLE,
                    (
                        f"MAACP daemon remained unavailable after reconnect "
                        f"({self._maacp_url}): {second_exc}"
                    ),
                    details={"mcp_url": self._maacp_url},
                    hint="请运行 `maacp daemon status` 或查看 `maacp daemon logs` 排查原因。",
                ) from second_exc


def create_daemon_proxy(
    settings: Settings,
    *,
    mcp_url: str | None = None,
    token: str | None = None,
    autostart: bool = False,
    host_override: str | None = None,
    port_override: int | None = None,
    name: str = "maacp",
) -> FastMCPProxy:
    """Create a `FastMCPProxy` forwarding stdio MCP sessions to the running daemon."""
    paths = settings.paths
    if mcp_url is None or token is None:
        endpoint = resolve_daemon_endpoint(paths)
        if endpoint is None:
            raise MaacpError(
                ErrorCode.DAEMON_UNAVAILABLE,
                "Cannot create daemon proxy: daemon state or token file is missing",
                details={"data_dir": str(paths.home)},
                hint="请先运行 `maacp daemon start` 或使用 `maacp serve --mode auto`。",
            )
        resolved_url, resolved_token = endpoint
        mcp_url = mcp_url or resolved_url
        token = token or resolved_token

    proxy_client = ReconnectingProxyClient(
        mcp_url,
        token,
        settings=settings,
        autostart=autostart,
        host_override=host_override,
        port_override=port_override,
    )
    return FastMCP.as_proxy(proxy_client, name=name)


__all__ = [
    "ReconnectingProxyClient",
    "create_daemon_proxy",
    "make_streamable_http_transport",
    "resolve_daemon_endpoint",
]
