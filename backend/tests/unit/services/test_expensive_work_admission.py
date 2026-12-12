"""Focused tests for the shared paid-work admission failure policy."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from src.services import expensive_work_admission as admission
from src.shared.utils import RateLimiter, RateLimiterUnavailable


class _UnavailableRedis:
    async def incr(self, _key: str) -> int:
        raise ConnectionError("redis unavailable")

    async def eval(self, *_args: object) -> int:
        raise ConnectionError("redis unavailable")


@pytest.mark.asyncio
async def test_general_rate_limiter_remains_fail_open_on_redis_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limiter = RateLimiter("redis://unused")
    monkeypatch.setattr(limiter, "_redis", _UnavailableRedis())

    allowed, _info = await limiter.is_allowed("ordinary", 5, 60, "actor")

    assert allowed is True


@pytest.mark.asyncio
async def test_expensive_work_denies_when_shared_redis_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(admission, "_local_buckets", {})
    monkeypatch.setattr(admission.time, "time", lambda: 120)
    monkeypatch.setattr(admission._limiter, "_redis", _UnavailableRedis())

    allowed = await admission.admit_expensive_work(
        user_id="user-1",
        organization_id="org-1",
    )

    assert allowed is False


@pytest.mark.asyncio
async def test_paid_batch_reports_unavailable_store_and_refunds_local_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(admission, "_local_buckets", {})
    monkeypatch.setattr(admission.time, "time", lambda: 120)
    monkeypatch.setattr(admission._limiter, "_redis", _UnavailableRedis())

    with pytest.raises(RateLimiterUnavailable):
        await admission.admit_expensive_work_units(
            user_id="user-1", organization_id="org-1", units=3
        )

    assert admission._local_buckets["org:org-1"] == (0, 2)


@pytest.mark.asyncio
async def test_denied_single_unit_reservation_does_not_inflate_shared_counter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Store:
        count = 5

        async def incr(self, _key: str) -> int:
            self.count += 1
            return self.count

        async def eval(self, *_args: object) -> int:
            return 0

    store = Store()
    monkeypatch.setattr(admission, "_local_buckets", {})
    monkeypatch.setattr(admission.time, "time", lambda: 120)
    monkeypatch.setattr(admission._limiter, "_redis", store)

    assert not await admission.admit_expensive_work(
        user_id="user-1", organization_id="org-1"
    )
    assert store.count == 5
    assert admission._local_buckets["org:org-1"] == (0, 2)


@pytest.mark.asyncio
async def test_multi_unit_denial_refunds_local_hold_without_provider_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Mutation-verified guard: services/expensive_work_admission.py:114-115.
    # Replacing _local_refund(...) with pass made this test fail on (3, 2)
    # instead of (0, 2); restoring it passed with:
    # pytest -q tests/unit/services/test_expensive_work_admission.py::test_multi_unit_denial_refunds_local_hold_without_provider_work
    monkeypatch.setattr(admission, "_local_buckets", {})
    monkeypatch.setattr(admission.time, "time", lambda: 120)
    reserve = AsyncMock(return_value=False)
    monkeypatch.setattr(admission._limiter, "reserve_units", reserve)

    denied = await admission.admit_expensive_work_units(
        user_id="user-1", organization_id="org-1", units=3
    )

    assert denied is False
    reserve.assert_awaited_once_with(
        admission.EXPENSIVE_WORK_RATE_KEY,
        admission.EXPENSIVE_WORK_LIMIT,
        admission.EXPENSIVE_WORK_WINDOW_SECONDS,
        3,
        identifier="org:org-1",
    )
    assert admission._local_buckets["org:org-1"] == (0, 2)

    reserve.return_value = True
    accepted = await admission.admit_expensive_work_units(
        user_id="user-1", organization_id="org-1", units=3
    )
    assert accepted is True
    assert admission._local_buckets["org:org-1"] == (3, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("units", [1, 3])
async def test_cancelled_shared_admission_refunds_local_hold(
    monkeypatch: pytest.MonkeyPatch, units: int
) -> None:
    # Mutation-verified guard: services/expensive_work_admission.py:84,121.
    # Removing the cancellation refund makes the local count stay at `units`.
    # pytest -q tests/unit/services/test_expensive_work_admission.py::test_cancelled_shared_admission_refunds_local_hold
    monkeypatch.setattr(admission, "_local_buckets", {})
    monkeypatch.setattr(admission.time, "time", lambda: 120)
    monkeypatch.setattr(
        admission._limiter,
        "reserve_units",
        AsyncMock(side_effect=asyncio.CancelledError),
    )

    with pytest.raises(asyncio.CancelledError):
        await admission.admit_expensive_work_units(
            user_id="user-1", organization_id="org-1", units=units
        )
    assert admission._local_buckets["org:org-1"] == (0, 2)


@pytest.mark.asyncio
async def test_multi_unit_reservation_uses_the_single_unit_redis_window_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limiter = RateLimiter("redis://unused", fail_open=False)
    store = type("Store", (), {"eval": AsyncMock(return_value=1)})()
    monkeypatch.setattr(limiter, "_redis", store)
    monkeypatch.setattr("src.shared.utils.time.time", lambda: 120)

    assert await limiter.reserve_units("research_expensive_work", 5, 60, 3, "org:org-1")

    args = store.eval.await_args.args
    assert args[1:] == (
        1,
        "rate_limit:research_expensive_work:org:org-1:2",
        3,
        5,
        60,
    )
