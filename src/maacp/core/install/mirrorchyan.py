# SPDX-License-Identifier: AGPL-3.0-only
"""MirrorChyan (Mirror酱) update client with strict CDK redaction.

Implements ARCHITECTURE.md §7.1 and IMPLEMENTATION_PLAN.md §6 V3.
The configured CDK is never written to logs, error messages, or exception details.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from maacp._version import USER_AGENT
from maacp.core.install.platform import PlatformAssetSpec, resolve_platform_spec
from maacp.errors import ErrorCode, MaacpError
from maacp.logging_setup import redact_text

logger = logging.getLogger("maacp.installer.mirrorchyan")

DEFAULT_MIRRORCHYAN_API_BASE = "https://mirrorchyan.com/api"
MIRRORCHYAN_MAA_CORE_ID = "MAA"
MIRRORCHYAN_MAA_RESOURCE_ID = "MaaResource"

# Known MirrorChyan API non-zero response codes mapped to canonical MAACP ErrorCode & hint.
_ERROR_CODE_MAP: dict[int, tuple[ErrorCode, str | None]] = {
    1001: (
        ErrorCode.UPSTREAM_BAD_REQUEST,
        "Verify MirrorChyan query parameters (os, arch, channel, resource).",
    ),
    7001: (
        ErrorCode.UPSTREAM_ERROR,
        "MirrorChyan CDK has expired. Renew your CDK or switch to --source github.",
    ),
    7002: (
        ErrorCode.UPSTREAM_ERROR,
        "MirrorChyan CDK is invalid. Check MAACP_MIRRORCHYAN__CDK or switch to --source github.",
    ),
    7003: (
        ErrorCode.UPSTREAM_ERROR,
        "MirrorChyan CDK quota exhausted. Retry later or switch to --source github.",
    ),
    7004: (
        ErrorCode.UPSTREAM_ERROR,
        "MirrorChyan CDK does not authorize this resource. Check CDK scope or use --source github.",
    ),
    7005: (
        ErrorCode.UPSTREAM_ERROR,
        "MirrorChyan CDK has been suspended. Switch to --source github.",
    ),
    8001: (
        ErrorCode.UPSTREAM_NOT_FOUND,
        "MirrorChyan resource ID not found.",
    ),
    8002: (
        ErrorCode.UPSTREAM_BAD_REQUEST,
        "Unsupported OS parameter for MirrorChyan resource.",
    ),
    8003: (
        ErrorCode.UPSTREAM_BAD_REQUEST,
        "Unsupported architecture parameter for MirrorChyan resource.",
    ),
    8004: (
        ErrorCode.UPSTREAM_BAD_REQUEST,
        "Unsupported release channel for MirrorChyan resource.",
    ),
}


@dataclass(frozen=True, slots=True)
class MirrorchyanRelease:
    """Normalized MirrorChyan latest-version response payload."""

    resource_id: str
    version_name: str
    version_number: int | None
    url: str | None
    sha256: str | None
    filesize: int | None
    update_type: str | None = None
    release_note: str | None = None
    cdk_expired_time: int | None = None

    @property
    def has_download_url(self) -> bool:
        return bool(self.url)


def _scrub_secret(text: str, cdk: str) -> str:
    """Ensure neither the literal CDK nor any secret query pattern appears in text."""
    cleaned = redact_text(text)
    if cdk:
        cleaned = cleaned.replace(cdk, "***")
    return cleaned


def _extract_sha256(data: Mapping[str, Any]) -> str | None:
    for key in ("sha256", "file_sha256"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            candidate = val.strip().lower()
            if candidate.startswith("sha256:"):
                candidate = candidate.split(":", 1)[1].strip()
            if candidate:
                return candidate
    return None


class MirrorchyanClient:
    """Async client for MirrorChyan `/resources/{rid}/latest` API."""

    def __init__(
        self,
        *,
        cdk: str = "",
        api_base: str = DEFAULT_MIRRORCHYAN_API_BASE,
        user_agent_param: str = "maacp",
        timeout_s: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._cdk = cdk.strip()
        self._api_base = api_base.rstrip("/")
        self._user_agent_param = user_agent_param
        self._timeout_s = timeout_s
        self._external_client = client
        self._owned_client: httpx.AsyncClient | None = None

    @property
    def has_cdk(self) -> bool:
        """Return True if a non-empty CDK is configured (never exposes the CDK)."""
        return bool(self._cdk)

    def _get_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._owned_client is None:
            self._owned_client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout_s),
                follow_redirects=True,
            )
        return self._owned_client

    async def aclose(self) -> None:
        """Close the internally owned httpx client, if any."""
        if self._owned_client is not None:
            await self._owned_client.aclose()
            self._owned_client = None

    async def __aenter__(self) -> MirrorchyanClient:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.aclose()

    def _map_api_error(self, code: int, msg: str, *, resource_id: str) -> MaacpError:
        safe_msg = _scrub_secret(msg or f"MirrorChyan error code {code}", self._cdk)
        error_code, hint = _ERROR_CODE_MAP.get(
            code,
            (
                ErrorCode.UPSTREAM_ERROR,
                "Check MirrorChyan status or switch to --source github.",
            ),
        )
        return MaacpError(
            error_code,
            f"MirrorChyan returned code {code} for {resource_id}: {safe_msg}",
            details={
                "upstream": "mirrorchyan",
                "resource_id": resource_id,
                "upstream_code": code,
                "upstream_message": safe_msg,
            },
            hint=hint,
        )

    async def get_latest(
        self,
        resource_id: str = MIRRORCHYAN_MAA_CORE_ID,
        *,
        current_version: str = "",
        channel: str = "stable",
        platform_spec: PlatformAssetSpec | None = None,
        include_platform: bool = True,
    ) -> MirrorchyanRelease:
        """Query MirrorChyan for the latest version (and download URL if CDK is set)."""
        url = f"{self._api_base}/resources/{resource_id}/latest"
        params: dict[str, str] = {
            "current_version": current_version,
            "channel": channel,
            "user_agent": self._user_agent_param,
        }
        if include_platform:
            spec = platform_spec or resolve_platform_spec()
            params["os"] = spec.mirrorchyan_os
            params["arch"] = spec.mirrorchyan_arch
        if self._cdk:
            params["cdk"] = self._cdk

        # Log only non-sensitive metadata (never log params containing cdk).
        logger.info(
            "Querying MirrorChyan latest resource=%s channel=%s has_cdk=%s",
            resource_id,
            channel,
            self.has_cdk,
        )

        client = self._get_client()
        try:
            response = await client.get(
                url,
                params=params,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json",
                },
            )
        except httpx.TimeoutException as exc:
            raise MaacpError(
                ErrorCode.TIMEOUT,
                _scrub_secret(
                    f"Timed out contacting MirrorChyan for {resource_id}: {exc}",
                    self._cdk,
                ),
                details={"upstream": "mirrorchyan", "resource_id": resource_id},
            ) from exc
        except httpx.HTTPError as exc:
            raise MaacpError(
                ErrorCode.NETWORK_ERROR,
                _scrub_secret(
                    f"Network error contacting MirrorChyan for {resource_id}: {exc}",
                    self._cdk,
                ),
                details={"upstream": "mirrorchyan", "resource_id": resource_id},
            ) from exc

        # MirrorChyan may return JSON error body on either 200 or 4xx/5xx.
        payload: Any = None
        try:
            payload = response.json()
        except ValueError:
            payload = None

        if isinstance(payload, Mapping) and "code" in payload:
            raw_code = payload.get("code")
            try:
                api_code = int(raw_code)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                api_code = -1
            if api_code != 0:
                msg = str(payload.get("msg") or payload.get("message") or "")
                raise self._map_api_error(api_code, msg, resource_id=resource_id)
        elif response.status_code >= 400:
            error_code = (
                ErrorCode.UPSTREAM_NOT_FOUND
                if response.status_code == 404
                else ErrorCode.UPSTREAM_BAD_REQUEST
                if response.status_code in (400, 422)
                else ErrorCode.UPSTREAM_ERROR
            )
            raise MaacpError(
                error_code,
                f"MirrorChyan returned HTTP {response.status_code} for {resource_id}",
                details={
                    "upstream": "mirrorchyan",
                    "resource_id": resource_id,
                    "status": response.status_code,
                },
            )

        if not isinstance(payload, Mapping) or not isinstance(payload.get("data"), Mapping):
            raise MaacpError(
                ErrorCode.UPSTREAM_ERROR,
                f"Invalid MirrorChyan response payload for {resource_id}",
                details={"upstream": "mirrorchyan", "resource_id": resource_id},
            )

        data: Mapping[str, Any] = payload["data"]
        version_name = str(data.get("version_name") or data.get("version") or "").strip()
        if not version_name:
            raise MaacpError(
                ErrorCode.UPSTREAM_ERROR,
                f"MirrorChyan response for {resource_id} missing version_name",
                details={"upstream": "mirrorchyan", "resource_id": resource_id},
            )

        raw_url = data.get("url") or data.get("download_url")
        download_url = (
            str(raw_url).strip() if isinstance(raw_url, str) and raw_url.strip() else None
        )

        raw_ver_num = data.get("version_number")
        version_number = int(raw_ver_num) if isinstance(raw_ver_num, int) else None

        raw_size = data.get("filesize") or data.get("size")
        filesize = int(raw_size) if isinstance(raw_size, int) else None

        raw_exp = data.get("cdk_expired_time")
        cdk_expired_time = int(raw_exp) if isinstance(raw_exp, int) else None

        return MirrorchyanRelease(
            resource_id=resource_id,
            version_name=version_name,
            version_number=version_number,
            url=download_url,
            sha256=_extract_sha256(data),
            filesize=filesize,
            update_type=str(data["update_type"]) if data.get("update_type") else None,
            release_note=str(data["release_note"]) if data.get("release_note") else None,
            cdk_expired_time=cdk_expired_time,
        )


__all__ = [
    "DEFAULT_MIRRORCHYAN_API_BASE",
    "MIRRORCHYAN_MAA_CORE_ID",
    "MIRRORCHYAN_MAA_RESOURCE_ID",
    "MirrorchyanClient",
    "MirrorchyanRelease",
]
