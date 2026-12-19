# SPDX-License-Identifier: AGPL-3.0-only
"""Async token bucket rate limiter (used by prts.plus client at 2 rps / burst 2)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from types import TracebackType


class AsyncTokenBucket:
    """Coroutine-safe token bucket rate limiter.

    Args:
        rate: Token refill rate in tokens per second (e.g. `2.0`).
        capacity: Maximum burst size in tokens (default: `max(1.0, rate)`).
        clock: Optional monotonic clock callable for deterministic testing.
        sleeper: Optional async sleep callable for deterministic testing.
    """

    def __init__(
        self,
        rate: float = 2.0,
        capacity: float | None = None,
        *,
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        if rate <= 0:
            raise ValueError("rate must be positive")
        cap = max(1.0, float(rate)) if capacity is None else float(capacity)
        if cap <= 0:
            raise ValueError("capacity must be positive")

        self._rate: float = float(rate)
        self._capacity: float = cap
        self._clock: Callable[[], float] = clock or time.monotonic
        self._sleeper: Callable[[float], Awaitable[None]] = sleeper or asyncio.sleep
        self._tokens: float = cap
        self._last_refill: float = self._clock()
        self._lock = asyncio.Lock()

    @property
    def rate(self) -> float:
        return self._rate

    @property
    def capacity(self) -> float:
        return self._capacity

    def _refill_locked(self, now: float) -> None:
        elapsed = max(0.0, now - self._last_refill)
        if elapsed > 0.0:
            self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
            self._last_refill = now

    @property
    def available_tokens(self) -> float:
        """Current estimated available tokens without mutating state."""
        elapsed = max(0.0, self._clock() - self._last_refill)
        return min(self._capacity, self._tokens + elapsed * self._rate)

    def try_acquire(self, tokens: float = 1.0) -> bool:
        """Attempt to consume `tokens` immediately without waiting."""
        if tokens <= 0:
            raise ValueError("tokens must be positive")
        if tokens > self._capacity:
            raise ValueError("requested tokens exceed bucket capacity")
        now = self._clock()
        self._refill_locked(now)
        if self._tokens >= tokens:
            self._tokens -= tokens
            return True
        return False

    async def acquire(self, tokens: float = 1.0) -> float:
        """Wait until `tokens` are available and consume them.

        Returns the total wait duration in seconds.
        """
        if tokens <= 0:
            raise ValueError("tokens must be positive")
        if tokens > self._capacity:
            raise ValueError("requested tokens exceed bucket capacity")

        waited = 0.0
        async with self._lock:
            while True:
                now = self._clock()
                self._refill_locked(now)
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return waited
                deficit = tokens - self._tokens
                delay = deficit / self._rate
                await self._sleeper(delay)
                waited += delay

    async def __aenter__(self) -> AsyncTokenBucket:
        await self.acquire(1.0)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        return None


__all__ = ["AsyncTokenBucket"]
