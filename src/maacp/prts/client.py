# SPDX-License-Identifier: AGPL-3.0-only
"""Async read-only HTTP client for https://prts.maa.plus.

Implements ARCHITECTURE.md §8 and MCP_SPEC.md §6:
- Shared ``AsyncTokenBucket`` rate limiter (default 2 rps, burst 2).
- ``User-Agent: MAACP/1.0.0 (+https://github.com/GDNDZZK/MAACP)``, ``Accept: application/json``.
- 15s request timeout; retries up to 2 times with exponential backoff (0.5s, 1.0s)
  on network errors and HTTP 5xx; never retries HTTP 4xx.
- TTL + ``ETag``/``If-None-Match`` conditional cache (HTTP 304 renews TTL).
- P1 response check: ALWAYS parses JSON and verifies ``status_code == 200`` even
  on HTTP 200, mapping ``404 -> UPSTREAM_NOT_FOUND``, ``400 -> UPSTREAM_BAD_REQUEST``,
  and other non-200 codes to ``UPSTREAM_ERROR`` with sanitized untrusted message.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from maacp._version import USER_AGENT
from maacp.config import PrtsConfig, PrtsTtlConfig
from maacp.errors import ErrorCode, MaacpError
from maacp.prts.cache import CacheEntry, PrtsCache, make_cache_key
from maacp.prts.endpoints import (
    COMMENTS_QUERY,
    COPILOT_GET,
    COPILOT_QUERY,
    COPILOT_RECOMMENDATIONS,
    DEFAULT_API_BASE,
    LEVELS_V2,
    SET_GET,
    SET_QUERY,
    USER_INFO,
    USER_SEARCH,
    EndpointSpec,
    build_comments_query_params,
    build_copilot_query_params,
    build_set_get_params,
    build_set_query_body,
    build_user_info_params,
    build_user_search_params,
)
from maacp.prts.sanitize import sanitize_upstream_message
from maacp.util.platform import format_iso_utc
from maacp.util.ratelimit import AsyncTokenBucket

DEFAULT_TIMEOUT_S: float = 15.0
DEFAULT_BACKOFF_DELAYS: tuple[float, ...] = (0.5, 1.0)


@dataclass(frozen=True, slots=True)
class PrtsResponse:
    """Result envelope returned by :class:`PrtsClient` endpoint methods."""

    data: Any
    fetched_at: str
    cached: bool
    etag: str | None = None
    status_code: int = 200


def _epoch_to_iso_utc(epoch: float) -> str:
    return format_iso_utc(datetime.fromtimestamp(epoch, tz=UTC), timespec="seconds")


def _map_upstream_status(
    *,
    code: int,
    http_status: int,
    raw_message: str | None,
    endpoint_path: str,
) -> MaacpError:
    """Map upstream HTTP or JSON ``status_code`` to a canonical ``MaacpError`` (P1)."""
    safe_msg = sanitize_upstream_message(raw_message)
    details: dict[str, Any] = {
        "http_status": http_status,
        "upstream_status_code": code,
        "upstream_message": safe_msg,
        "untrusted": True,
        "endpoint": endpoint_path,
    }
    if code == 404:
        return MaacpError(
            ErrorCode.UPSTREAM_NOT_FOUND,
            f"prts.plus resource not found ({endpoint_path})",
            details=details,
        )
    if code == 400:
        return MaacpError(
            ErrorCode.UPSTREAM_BAD_REQUEST,
            f"prts.plus rejected request ({endpoint_path})",
            details=details,
        )
    return MaacpError(
        ErrorCode.UPSTREAM_ERROR,
        f"prts.plus returned error status {code} ({endpoint_path})",
        details=details,
    )


class PrtsClient:
    """Async HTTP client for ``https://prts.maa.plus`` with rate limiting and caching."""

    def __init__(
        self,
        *,
        config: PrtsConfig | None = None,
        cache: PrtsCache | None = None,
        rate_limiter: AsyncTokenBucket | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        backoff_delays: tuple[float, ...] = DEFAULT_BACKOFF_DELAYS,
        sleeper: Callable[[float], Awaitable[None]] | None = None,
        clock: Callable[[], float] | None = None,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        cfg = config or PrtsConfig()
        self._api_base: str = cfg.api_base.rstrip("/") or DEFAULT_API_BASE
        self._site_base: str = cfg.site_base.rstrip("/")
        self._ttl: PrtsTtlConfig = cfg.ttl
        self._cache: PrtsCache | None = cache
        self._rate_limiter: AsyncTokenBucket = rate_limiter or AsyncTokenBucket(
            rate=cfg.rps,
            capacity=max(1.0, cfg.rps),
        )
        self._timeout_s: float = timeout_s
        self._backoff_delays: tuple[float, ...] = backoff_delays
        self._sleeper: Callable[[float], Awaitable[None]] = sleeper or asyncio.sleep
        self._clock: Callable[[], float] = clock or time.time

        if http_client is not None:
            self._client = http_client
            self._owns_client = False
        else:
            self._client = httpx.AsyncClient(
                base_url=self._api_base,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json",
                },
                timeout=httpx.Timeout(self._timeout_s),
                transport=transport,
            )
            self._owns_client = True

    @property
    def api_base(self) -> str:
        return self._api_base

    @property
    def site_base(self) -> str:
        return self._site_base

    @property
    def rate_limiter(self) -> AsyncTokenBucket:
        return self._rate_limiter

    @property
    def cache(self) -> PrtsCache | None:
        return self._cache

    async def __aenter__(self) -> PrtsClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying ``httpx.AsyncClient`` if owned by this instance."""
        if self._owns_client:
            await self._client.aclose()

    def _ttl_for(self, endpoint: EndpointSpec) -> int:
        return int(getattr(self._ttl, endpoint.ttl_category, 300))

    async def request_endpoint(
        self,
        endpoint: EndpointSpec,
        *,
        path_params: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        bypass_cache: bool = False,
    ) -> PrtsResponse:
        """Execute a rate-limited, cached, P1-validated request against ``endpoint``."""
        path = endpoint.path.format(**path_params) if path_params else endpoint.path
        full_url = f"{self._api_base}{path}"
        ttl = self._ttl_for(endpoint)
        cache_key = make_cache_key(endpoint.method, full_url, params=params, json_body=json_body)

        stale_entry: CacheEntry | None = None
        if self._cache is not None and not bypass_cache:
            entry = self._cache.get(cache_key)
            if entry is not None:
                if entry.is_fresh:
                    return PrtsResponse(
                        data=entry.data,
                        fetched_at=_epoch_to_iso_utc(entry.fetched_at),
                        cached=True,
                        etag=entry.etag,
                        status_code=200,
                    )
                stale_entry = entry

        extra_headers: dict[str, str] = {}
        if stale_entry is not None and stale_entry.etag:
            extra_headers["If-None-Match"] = stale_entry.etag

        response = await self._send_with_retries(
            endpoint=endpoint,
            path=path,
            params=params,
            json_body=json_body,
            headers=extra_headers,
        )

        # Conditional cache revalidation hit (HTTP 304 Not Modified)
        if response.status_code == 304:
            if stale_entry is not None and self._cache is not None:
                resp_etag = response.headers.get("etag")
                renewed = self._cache.touch(cache_key, ttl=ttl, etag=resp_etag)
                fetched_epoch = renewed.fetched_at if renewed is not None else self._clock()
                return PrtsResponse(
                    data=stale_entry.data,
                    fetched_at=_epoch_to_iso_utc(fetched_epoch),
                    cached=True,
                    etag=resp_etag or stale_entry.etag,
                    status_code=200,
                )
            raise MaacpError(
                ErrorCode.UPSTREAM_ERROR,
                f"Received HTTP 304 without cached entry ({path})",
                details={"http_status": 304, "endpoint": path},
            )

        # HTTP 4xx (not retried) or 5xx (after retries exhausted)
        if response.status_code >= 400:
            raw_msg = self._extract_error_message(response)
            raise _map_upstream_status(
                code=response.status_code,
                http_status=response.status_code,
                raw_message=raw_msg,
                endpoint_path=path,
            )

        # P1: Always parse JSON and verify inner `status_code == 200`
        try:
            body = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise MaacpError(
                ErrorCode.UPSTREAM_ERROR,
                f"prts.plus returned invalid JSON ({path})",
                details={"http_status": response.status_code, "endpoint": path},
            ) from exc

        if not isinstance(body, dict) or "status_code" not in body:
            raise MaacpError(
                ErrorCode.UPSTREAM_ERROR,
                f"prts.plus response missing status_code ({path})",
                details={"http_status": response.status_code, "endpoint": path},
            )

        try:
            inner_status = int(body["status_code"])
        except (TypeError, ValueError) as exc:
            raise MaacpError(
                ErrorCode.UPSTREAM_ERROR,
                f"prts.plus returned non-integer status_code ({path})",
                details={"http_status": response.status_code, "endpoint": path},
            ) from exc

        if inner_status != 200:
            raw_msg = body.get("message")
            raise _map_upstream_status(
                code=inner_status,
                http_status=response.status_code,
                raw_message=str(raw_msg) if raw_msg is not None else None,
                endpoint_path=path,
            )

        data = body.get("data")
        etag = response.headers.get("etag")
        now = self._clock()
        if self._cache is not None and ttl > 0:
            entry = self._cache.put(cache_key, data, ttl=ttl, etag=etag)
            now = entry.fetched_at

        return PrtsResponse(
            data=data,
            fetched_at=_epoch_to_iso_utc(now),
            cached=False,
            etag=etag,
            status_code=inner_status,
        )

    async def _send_with_retries(
        self,
        *,
        endpoint: EndpointSpec,
        path: str,
        params: Mapping[str, Any] | None,
        json_body: Mapping[str, Any] | None,
        headers: Mapping[str, str],
    ) -> httpx.Response:
        total_attempts = 1 + len(self._backoff_delays)
        last_exc: Exception | None = None

        for attempt in range(total_attempts):
            await self._rate_limiter.acquire(1.0)
            try:
                resp = await self._client.request(
                    endpoint.method,
                    path,
                    params=dict(params) if params else None,
                    json=dict(json_body) if json_body is not None else None,
                    headers=dict(headers) if headers else None,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < len(self._backoff_delays):
                    await self._sleeper(self._backoff_delays[attempt])
                    continue
                raise MaacpError(
                    ErrorCode.NETWORK_ERROR,
                    f"Network error contacting prts.plus ({path}): {exc}",
                    details={"endpoint": path, "attempts": total_attempts},
                    hint="Check network connectivity to https://prts.maa.plus and retry.",
                ) from exc

            # Retry HTTP 5xx up to 2 times with exponential backoff; never retry 4xx
            if resp.status_code >= 500 and attempt < len(self._backoff_delays):
                await self._sleeper(self._backoff_delays[attempt])
                continue
            return resp

        # Defensive fallback (loop always returns or raises above)
        raise MaacpError(
            ErrorCode.NETWORK_ERROR,
            f"Failed contacting prts.plus ({path}): {last_exc}",
            details={"endpoint": path},
        )

    @staticmethod
    def _extract_error_message(response: httpx.Response) -> str | None:
        try:
            body = response.json()
            if isinstance(body, dict) and body.get("message") is not None:
                return str(body["message"])
        except (ValueError, json.JSONDecodeError):
            pass
        text = response.text.strip()
        return text if text else None

    # ---- High-level typed endpoint methods (enforcing P5 parameter naming) ----

    async def query_copilots(
        self,
        *,
        level_keyword: str | None = None,
        document: str | None = None,
        operator: str | None = None,
        uploader_id: str | None = None,
        copilot_ids: list[int] | None = None,
        order_by: str = "hot",
        desc: bool = True,
        page: int = 1,
        limit: int = 10,
        bypass_cache: bool = False,
    ) -> PrtsResponse:
        params = build_copilot_query_params(
            level_keyword=level_keyword,
            document=document,
            operator=operator,
            uploader_id=uploader_id,
            copilot_ids=copilot_ids,
            order_by=order_by,
            desc=desc,
            page=page,
            limit=limit,
        )
        return await self.request_endpoint(
            COPILOT_QUERY,
            params=params,
            bypass_cache=bypass_cache,
        )

    async def get_copilot(
        self,
        copilot_id: int,
        *,
        bypass_cache: bool = False,
    ) -> PrtsResponse:
        return await self.request_endpoint(
            COPILOT_GET,
            path_params={"id": copilot_id},
            bypass_cache=bypass_cache,
        )

    async def query_sets(
        self,
        *,
        page: int = 1,
        limit: int = 10,
        keyword: str | None = None,
        creator_id: str | None = None,
        order_by: str | None = "hot",
        bypass_cache: bool = False,
    ) -> PrtsResponse:
        body = build_set_query_body(
            page=page,
            limit=limit,
            keyword=keyword,
            creator_id=creator_id,
            order_by=order_by,
        )
        return await self.request_endpoint(
            SET_QUERY,
            json_body=body,
            bypass_cache=bypass_cache,
        )

    async def get_set(
        self,
        set_id: int,
        *,
        bypass_cache: bool = False,
    ) -> PrtsResponse:
        return await self.request_endpoint(
            SET_GET,
            params=build_set_get_params(set_id),
            bypass_cache=bypass_cache,
        )

    async def get_recommendations(self, *, bypass_cache: bool = False) -> PrtsResponse:
        return await self.request_endpoint(
            COPILOT_RECOMMENDATIONS,
            bypass_cache=bypass_cache,
        )

    async def query_comments(
        self,
        *,
        copilot_id: int,
        page: int = 1,
        limit: int = 20,
        order_by: str | None = None,
        bypass_cache: bool = False,
    ) -> PrtsResponse:
        params = build_comments_query_params(
            copilot_id=copilot_id,
            page=page,
            limit=limit,
            order_by=order_by,
        )
        return await self.request_endpoint(
            COMMENTS_QUERY,
            params=params,
            bypass_cache=bypass_cache,
        )

    async def get_levels(self, *, bypass_cache: bool = False) -> PrtsResponse:
        return await self.request_endpoint(LEVELS_V2, bypass_cache=bypass_cache)

    async def get_user_info(
        self,
        user_id: str,
        *,
        bypass_cache: bool = False,
    ) -> PrtsResponse:
        return await self.request_endpoint(
            USER_INFO,
            params=build_user_info_params(user_id),
            bypass_cache=bypass_cache,
        )

    async def search_users(
        self,
        user_name: str,
        *,
        bypass_cache: bool = False,
    ) -> PrtsResponse:
        return await self.request_endpoint(
            USER_SEARCH,
            params=build_user_search_params(user_name),
            bypass_cache=bypass_cache,
        )


__all__ = [
    "DEFAULT_BACKOFF_DELAYS",
    "DEFAULT_TIMEOUT_S",
    "PrtsClient",
    "PrtsResponse",
]
