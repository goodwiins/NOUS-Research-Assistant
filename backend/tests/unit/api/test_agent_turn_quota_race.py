"""Concurrent agent admissions must share one atomic per-user turn quota.

Mutation check for ``backend/src/api/agent/execute.py:_enforce_rate_limit``:
temporarily restore the separate ``check_rate_limit`` / ``record_attempt``
calls, then run ``pytest -q backend/tests/unit/api/test_agent_turn_quota_race.py``.
Both concurrent turns are admitted at capacity one, so this test fails.
"""

import asyncio

import pytest
from fastapi import HTTPException

from src.api.agent.execute import _enforce_rate_limit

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
