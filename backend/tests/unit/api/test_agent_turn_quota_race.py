"""Concurrent agent admissions must share one atomic per-user turn quota.

Mutation check for ``backend/src/api/agent/execute.py:_enforce_rate_limit``:
temporarily restore the separate ``check_rate_limit`` / ``record_attempt``
calls, then run ``pytest -q backend/tests/unit/api/test_agent_turn_quota_race.py``.
Both concurrent turns are admitted at capacity one, so this test fails.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.api.agent.execute import _enforce_rate_limit
from src.core.rate_limit import RedisRateLimiter

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


class _RacingLimiter:
    """Expose the old read/write gap while modeling an atomic reservation."""

    def __init__(self) -> None:
        self.count = 0
        self.atomic_calls = 0
        self.record_calls = 0
        self._lock = asyncio.Lock()
        self._both_reads = asyncio.Event()
        self._readers = 0

    async def is_allowed(self, identifier: str, prefix: str = "") -> bool:
        self.atomic_calls += 1
        async with self._lock:
            if self.count >= 1:
                return False
            self.count += 1
            return True

    async def check_rate_limit(
        self, identifier: str, prefix: str = ""
    ) -> tuple[bool, int]:
        allowed = self.count < 1
        if self.atomic_calls == 0:
            self._readers += 1
            if self._readers == 2:
                self._both_reads.set()
            await asyncio.wait_for(self._both_reads.wait(), timeout=2)
        return allowed, 7

    async def record_attempt(self, identifier: str, prefix: str = "") -> None:
        self.record_calls += 1
        self.count += 1


async def test_parallel_turns_reserve_only_one_slot() -> None:
    limiter = _RacingLimiter()
    results = await asyncio.gather(
        _enforce_rate_limit(limiter, "same-user", "agent_turn"),
        _enforce_rate_limit(limiter, "same-user", "agent_turn"),
        return_exceptions=True,
    )

    assert (
        sum(result is None for result in results) == 1
    ), "two concurrent turns were admitted at capacity one"
    denied = [result for result in results if isinstance(result, HTTPException)]
    assert len(denied) == 1
    assert denied[0].status_code == 429
    assert denied[0].detail == "Rate limit exceeded. Retry after 7s."
    assert limiter.atomic_calls == 2
    assert limiter.record_calls == 0
    assert limiter.count == 1


async def test_retry_read_cannot_override_denied_reservation() -> None:
    limiter = SimpleNamespace(
        is_allowed=AsyncMock(return_value=False),
        check_rate_limit=AsyncMock(return_value=(True, 0)),
    )

    with pytest.raises(HTTPException) as denied:
        await _enforce_rate_limit(limiter, "same-user", "agent_turn")

    assert denied.value.status_code == 429
    assert denied.value.detail == "Rate limit exceeded. Retry after 1s."
    limiter.is_allowed.assert_awaited_once_with("same-user", prefix="agent_turn")
    limiter.check_rate_limit.assert_awaited_once_with("same-user", prefix="agent_turn")


async def test_reservation_error_fails_closed_without_retry_read() -> None:
    limiter = SimpleNamespace(
        is_allowed=AsyncMock(side_effect=RuntimeError("quota backend unavailable")),
        check_rate_limit=AsyncMock(),
    )

    with pytest.raises(RuntimeError, match="quota backend unavailable"):
        await _enforce_rate_limit(limiter, "same-user", "agent_turn")

    limiter.check_rate_limit.assert_not_awaited()


async def test_redis_outage_parallel_turns_still_obey_local_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limiter = RedisRateLimiter(1, 1, redis_url="redis://unused")

    async def _down() -> None:
        raise ConnectionError("redis unavailable")

    monkeypatch.setattr(limiter, "_get_redis", _down)
    results = await asyncio.gather(
        _enforce_rate_limit(limiter, "same-user", "agent_turn"),
        _enforce_rate_limit(limiter, "same-user", "agent_turn"),
        return_exceptions=True,
    )

    assert sum(result is None for result in results) == 1
    assert sum(isinstance(result, HTTPException) for result in results) == 1
    assert (
        await limiter._fallback.get_remaining_attempts("same-user", prefix="agent_turn")
        == 0
    )
