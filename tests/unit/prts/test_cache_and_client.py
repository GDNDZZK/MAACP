# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for PrtsCache (SQLite + file + ETag/304) and PrtsClient (rate limit, retry, P1)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
import respx

from maacp._version import USER_AGENT
from maacp.config import PrtsConfig, PrtsTtlConfig
from maacp.errors import ErrorCode, MaacpError
from maacp.paths import Paths
from maacp.prts.cache import PrtsCache, make_cache_key
from maacp.prts.client import PrtsClient
from maacp.store.db import Database
from maacp.util.ratelimit import AsyncTokenBucket


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now: float = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_cache_put_get_expire_touch_and_purge(test_db: Database, maacp_paths: Paths) -> None:
    clock = FakeClock()
    cache = PrtsCache(test_db, maacp_paths.prts_cache_dir, clock=clock)

    key = make_cache_key("GET", "https://prts.maa.plus/arknights/level/v2")
    entry = cache.put(key, {"version": "v1", "levels": []}, ttl=60, etag='W/"abc"')
    assert entry.is_fresh is True
    assert entry.body_path.is_file()

    hit = cache.get(key)
    assert hit is not None
    assert hit.is_fresh is True
    assert hit.etag == 'W/"abc"'
    assert hit.data == {"version": "v1", "levels": []}

    # Advance past TTL -> entry returned as stale (eligible for If-None-Match)
    clock.advance(61.0)
    stale = cache.get(key)
    assert stale is not None
    assert stale.is_fresh is False
    assert stale.etag == 'W/"abc"'

    # 304 touch renews TTL without rewriting body
    renewed = cache.touch(key, ttl=60, etag='W/"abc-2"')
    assert renewed is not None
    assert renewed.is_fresh is True
    assert renewed.etag == 'W/"abc-2"'

    # Corrupt file recovers gracefully
    Path(renewed.body_path).write_text("{corrupt", encoding="utf-8")
    assert cache.get(key) is None

    # Purge expired removes stale rows
    cache.put(key, {"ok": 1}, ttl=10)
    clock.advance(15.0)
    assert cache.purge_expired() == 1
    assert cache.get(key) is None


@pytest.mark.asyncio
async def test_client_headers_etag_304_and_cache_hit(
    test_db: Database,
    maacp_paths: Paths,
) -> None:
    clock = FakeClock()
    cache = PrtsCache(test_db, maacp_paths.prts_cache_dir, clock=clock)
    cfg = PrtsConfig(ttl=PrtsTtlConfig(levels=60))

    with respx.mock(base_url="https://prts.maa.plus", assert_all_called=True) as router:
        route = router.get("/arknights/level/v2").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={"status_code": 200, "data": {"version": "v1", "levels": []}},
                    headers={"ETag": 'W/"etag-1"'},
                ),
                httpx.Response(304, headers={"ETag": 'W/"etag-1"'}),
            ]
        )

        async with PrtsClient(config=cfg, cache=cache, clock=clock) as client:
            # 1st call: network fetch
            r1 = await client.get_levels()
            assert r1.cached is False
            assert r1.etag == 'W/"etag-1"'
            assert route.calls[0].request.headers["User-Agent"] == USER_AGENT
            assert route.calls[0].request.headers["Accept"] == "application/json"

            # 2nd call within TTL: fresh cache hit, zero extra HTTP calls
            r2 = await client.get_levels()
            assert r2.cached is True
            assert len(route.calls) == 1

            # Advance past TTL -> sends If-None-Match -> receives 304 -> renews TTL!
            clock.advance(65.0)
            r3 = await client.get_levels()
            assert r3.cached is True
            assert r3.data == {"version": "v1", "levels": []}
            assert len(route.calls) == 2
            assert route.calls[1].request.headers["If-None-Match"] == 'W/"etag-1"'

            # 4th call within renewed TTL -> fresh cache hit again
            r4 = await client.get_levels()
            assert r4.cached is True
            assert len(route.calls) == 2


@pytest.mark.asyncio
async def test_client_p1_inner_status_code_mapping() -> None:
    with respx.mock(base_url="https://prts.maa.plus") as router:
        router.get("/copilot/get/999999999").mock(
            return_value=httpx.Response(
                200,
                json={"status_code": 404, "message": "作业不存在\u202e"},
            )
        )
        router.get("/comments/query").mock(
            return_value=httpx.Response(
                200,
                json={"status_code": 400, "message": "bad param " + ("x" * 400)},
            )
        )
        router.get("/user/info").mock(
            return_value=httpx.Response(
                200,
                json={"status_code": 500, "message": "internal boom"},
            )
        )

        async with PrtsClient() as client:
            with pytest.raises(MaacpError) as e404:
                await client.get_copilot(999999999)
            assert e404.value.code == ErrorCode.UPSTREAM_NOT_FOUND
            assert e404.value.details is not None
            assert e404.value.details["upstream_message"] == "作业不存在"
            assert e404.value.details["untrusted"] is True

            with pytest.raises(MaacpError) as e400:
                await client.query_comments(copilot_id=1)
            assert e400.value.code == ErrorCode.UPSTREAM_BAD_REQUEST
            assert e400.value.details is not None
            assert len(e400.value.details["upstream_message"]) == 300
            assert e400.value.details["upstream_message"].endswith("…")

            with pytest.raises(MaacpError) as e500:
                await client.get_user_info("1")
            assert e500.value.code == ErrorCode.UPSTREAM_ERROR


@pytest.mark.asyncio
async def test_client_retries_5xx_and_network_errors_but_never_4xx() -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    with respx.mock(base_url="https://prts.maa.plus") as router:
        # 503 twice then 200 -> succeeds after 2 retries (0.5s, 1.0s)
        route_503 = router.get("/copilot/get/1").mock(
            side_effect=[
                httpx.Response(503, text="unavailable"),
                httpx.Response(502, text="bad gateway"),
                httpx.Response(200, json={"status_code": 200, "data": {"id": 1}}),
            ]
        )
        # HTTP 400 -> must NOT retry
        route_400 = router.get("/copilot/get/2").mock(
            return_value=httpx.Response(400, json={"message": "bad"})
        )
        # Network timeout -> retries twice then raises NETWORK_ERROR
        route_net = router.get("/copilot/get/3").mock(
            side_effect=httpx.ReadTimeout("timed out")
        )

        limiter = AsyncTokenBucket(rate=100.0, capacity=100.0)
        async with PrtsClient(
            rate_limiter=limiter,
            backoff_delays=(0.5, 1.0),
            sleeper=fake_sleep,
        ) as client:
            res = await client.get_copilot(1)
            assert res.data == {"id": 1}
            assert len(route_503.calls) == 3
            assert sleeps == [0.5, 1.0]

            sleeps.clear()
            with pytest.raises(MaacpError) as exc400:
                await client.get_copilot(2)
            assert exc400.value.code == ErrorCode.UPSTREAM_BAD_REQUEST
            assert len(route_400.calls) == 1
            assert sleeps == []

            sleeps.clear()
            with pytest.raises(MaacpError) as exc_net:
                await client.get_copilot(3)
            assert exc_net.value.code == ErrorCode.NETWORK_ERROR
            assert len(route_net.calls) == 3
            assert sleeps == [0.5, 1.0]


@pytest.mark.asyncio
async def test_client_rate_limiter_enforces_max_2_rps() -> None:
    """10 concurrent requests through 2 rps / burst 2 bucket must take >= 4.0s simulated time."""
    sim_now = 0.0

    def sim_clock() -> float:
        return sim_now

    async def sim_sleep(delay: float) -> None:
        nonlocal sim_now
        sim_now += delay
        await asyncio.sleep(0)

    bucket = AsyncTokenBucket(rate=2.0, capacity=2.0, clock=sim_clock, sleeper=sim_sleep)
    timestamps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        timestamps.append(sim_now)
        return httpx.Response(200, json={"status_code": 200, "data": {"ok": True}})

    with respx.mock(base_url="https://prts.maa.plus") as router:
        router.get("/user/info").mock(side_effect=handler)
        async with PrtsClient(rate_limiter=bucket) as client:
            await asyncio.gather(*(client.get_user_info(str(i)) for i in range(10)))

    assert len(timestamps) == 10
    total_elapsed = timestamps[-1] - timestamps[0]
    # Burst 2 consumes 2 tokens at t=0, remaining 8 tokens at 2/s -> 4.0s total
    assert total_elapsed == pytest.approx(4.0, abs=1e-6)
    # Effective steady-state rate after burst: 8 requests over 4.0s == 2.0 rps
    assert (len(timestamps) - 2) / total_elapsed <= 2.0 + 1e-6
