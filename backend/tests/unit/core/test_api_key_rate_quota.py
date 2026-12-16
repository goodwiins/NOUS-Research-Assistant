"""Concurrent API-key quota admission must reserve a slot atomically.

Mutation check: replace the atomic reservation at
``backend/src/core/api_key_auth.py:217`` with the old GET comparison;
the burst test admits both requests (observed 2 instead of 1).
"""

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from src.core.api_key_auth import RedisRateLimiter


class InMemoryRedis:
    def __init__(self, race_reads: bool = False) -> None:
        self.counts: dict[str, int] = {}
        self.expires: dict[str, int] = {}
        self.race_reads = race_reads
        self._readers = 0
        self._both_reading = asyncio.Event()
        self._lock = asyncio.Lock()

    async def get(self, key: str) -> int:
        # Make the old GET-then-INCR race deterministic: both requests observe
        # the same pre-increment count before either may proceed.
        value = self.counts.get(key, 0)
        if not self.race_reads:
            return value
        self._readers += 1
        if self._readers == 2:
            self._both_reading.set()
        await self._both_reading.wait()
        return value

    async def incr(self, key: str) -> int:
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    async def expire(self, key: str, seconds: int) -> None:
        self.expires[key] = seconds

    async def eval(
        self, _script: str, _keys: int, key: str, limit: int, ttl: int
    ) -> int:
        # Redis executes Lua scripts atomically. The fake models that contract
        # while leaving GET independently schedulable for mutation testing.
        async with self._lock:
            count = self.counts.get(key, 0)
            if count >= int(limit):
                return 0
            count = await self.incr(key)
            if count == 1:
                await self.expire(key, int(ttl))
            return count


@pytest.mark.asyncio
async def test_parallel_requests_reserve_only_one_slot() -> None:
    redis_client = InMemoryRedis(race_reads=True)
    limiter = RedisRateLimiter()
    limiter._get_redis = AsyncMock(return_value=redis_client)  # type: ignore[method-assign]

    async def request() -> bool:
        admitted = await limiter.check_rate_limit("key-1", 1)
        if admitted:
            await limiter.track_usage("key-1", "/api/v1/search/authenticated/hybrid")
        return bool(admitted)

    results = await asyncio.wait_for(asyncio.gather(request(), request()), timeout=2)

    assert results.count(True) == 1
    assert sum(redis_client.counts.values()) == 1
    assert list(redis_client.expires.values()) == [3600]


@pytest.mark.asyncio
async def test_new_hour_gets_fresh_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    redis_client = InMemoryRedis()
    limiter = RedisRateLimiter()
    limiter._get_redis = AsyncMock(return_value=redis_client)  # type: ignore[method-assign]

    class Clock:
        current = datetime(2026, 12, 10, 10, 59, 59)

        @classmethod
        def utcnow(cls) -> datetime:
            return cls.current

    monkeypatch.setattr("src.core.api_key_auth.datetime", Clock)
    assert await limiter.check_rate_limit("key-1", 1) is True
    assert await limiter.check_rate_limit("key-1", 1) is False

    Clock.current = datetime(2026, 12, 10, 11, 0, 0)
    assert await limiter.check_rate_limit("key-1", 1) is True
    assert await limiter.check_rate_limit("key-1", 1) is False
    assert sorted(redis_client.counts.values()) == [1, 1]
