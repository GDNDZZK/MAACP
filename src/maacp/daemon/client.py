# SPDX-License-Identifier: AGPL-3.0-only
"""HTTP client used by CLI commands to communicate with `/control/*` endpoints."""

from __future__ import annotations

from typing import Any

import httpx

from maacp.daemon.security import build_security_headers
from maacp.errors import ErrorCode, MaacpError


class DaemonControlClient:
    """Synchronous httpx client for MAACP daemon `/control/*` endpoints."""

    def __init__(
        self,
        control_url: str,
        token: str,
        *,
        timeout_s: float = 5.0,
        client: httpx.Client | None = None,
    ) -> None:
        self._control_url = control_url.rstrip("/")
        self._token = token
        self._timeout_s = float(timeout_s)
        self._owns_client = client is None
        self._client: httpx.Client = client or httpx.Client(
            timeout=self._timeout_s,
            trust_env=False,
        )

    @property
    def control_url(self) -> str:
        return self._control_url

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> DaemonControlClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        url = f"{self._control_url}{path}"
        headers = build_security_headers(self._token)
        try:
            response = self._client.request(
                method,
                url,
                headers=headers,
                json=json_body,
                timeout=self._timeout_s if timeout_s is None else float(timeout_s),
            )
        except httpx.TimeoutException as exc:
            raise MaacpError(
                ErrorCode.DAEMON_UNAVAILABLE,
                f"Timed out connecting to daemon control endpoint {url}",
                details={"url": url},
            ) from exc
        except httpx.HTTPError as exc:
            raise MaacpError(
                ErrorCode.DAEMON_UNAVAILABLE,
                f"Failed to connect to daemon control endpoint {url}: {exc}",
                details={"url": url},
            ) from exc

        if response.status_code in (401, 403):
            raise MaacpError(
                ErrorCode.AUTH_FAILED,
                f"Daemon rejected control request ({response.status_code})",
                details={"url": url, "status_code": response.status_code},
            )
        if response.status_code >= 400:
            raise MaacpError(
                ErrorCode.DAEMON_UNAVAILABLE,
                f"Daemon control endpoint returned HTTP {response.status_code}",
                details={"url": url, "status_code": response.status_code},
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise MaacpError(
                ErrorCode.DAEMON_UNAVAILABLE,
                f"Invalid JSON from daemon control endpoint {url}",
                details={"url": url},
            ) from exc

        if not isinstance(payload, dict):
            raise MaacpError(
                ErrorCode.DAEMON_UNAVAILABLE,
                f"Unexpected non-object payload from daemon control endpoint {url}",
                details={"url": url},
            )
        return payload

    def health(self, *, timeout_s: float | None = None) -> dict[str, Any]:
        """Call `GET /control/health`."""
        return self._request("GET", "/health", timeout_s=timeout_s)

    def status(self, *, timeout_s: float | None = None) -> dict[str, Any]:
        """Call `GET /control/status`."""
        return self._request("GET", "/status", timeout_s=timeout_s)

    def shutdown(
        self,
        *,
        timeout_s: float = 30.0,
        http_timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Call `POST /control/shutdown` with `{\"timeout_s\": timeout_s}`."""
        return self._request(
            "POST",
            "/shutdown",
            json_body={"timeout_s": float(timeout_s)},
            timeout_s=http_timeout_s,
        )


__all__ = ["DaemonControlClient"]
