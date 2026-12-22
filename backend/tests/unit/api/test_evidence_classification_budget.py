"""Paid evidence classification must be admitted before provider fan-out."""

import asyncio
from threading import BoundedSemaphore, Event
from types import SimpleNamespace
from typing import Any, Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from starlette.responses import Response

from src.api.evidence import router as evidence
from src.middleware.rate_limiting import (
    ApiRateLimiter,
    ApiRateLimitMiddleware,
    resolve_bucket,
)
from src.services.evidence.source_loader import SourceTooLargeError
from src.shared.utils import RateLimiterUnavailable

pytestmark = pytest.mark.unit


def _user() -> SimpleNamespace:
    return SimpleNamespace(id=uuid4(), organization_id=uuid4())


def _sources(count: int) -> list[dict]:
    return [
        {"source_id": uuid4(), "excerpt": "grounded evidence", "content_hash": "h"}
        for _ in range(count)
    ]


def test_meter_and_classify_share_a_verified_user_bucket() -> None:
    classify = resolve_bucket("/api/v1/evidence/classify", "POST")
    meter = resolve_bucket("/api/v1/evidence/meter", "GET")
    assert classify.name == meter.name == "evidence_paid"
    assert (classify.requests, meter.requests) == (3, 3)
    assert (classify.window, meter.window) == (60, 60)


def test_user_bucket_blocks_fourth_call_across_both_paid_routes() -> None:
    app = FastAPI()
    admitted: list[str] = []

    @app.post("/api/v1/evidence/classify")
    async def classify(request: Request) -> dict[str, bool]:
        admitted.append(request.state.user_id)
        return {"ok": True}

    @app.get("/api/v1/evidence/meter")
    async def meter(request: Request) -> dict[str, bool]:
        admitted.append(request.state.user_id)
        return {"ok": True}

    app.add_middleware(ApiRateLimitMiddleware, limiter=ApiRateLimiter(use_redis=False))

    @app.middleware("http")
    async def verified_user(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request.state.user_id = request.headers["x-test-user"]
        return await call_next(request)

    client = TestClient(app)
    first = {"x-test-user": "user-one"}
    assert client.post("/api/v1/evidence/classify", headers=first).status_code == 200
    assert client.get("/api/v1/evidence/meter", headers=first).status_code == 200
    assert client.post("/api/v1/evidence/classify", headers=first).status_code == 200

    denied = client.get("/api/v1/evidence/meter", headers=first)
    assert denied.status_code == 429
    assert denied.headers["Retry-After"]
    assert admitted == ["user-one"] * 3

    assert (
        client.post(
            "/api/v1/evidence/classify", headers={"x-test-user": "user-two"}
        ).status_code
        == 200
    )
    assert admitted[-1] == "user-two"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source_ids",
    [",".join(str(uuid4()) for _ in range(26)), "x" * 2049],
)
async def test_meter_rejects_raw_query_before_uuid_parsing_or_source_load(
    monkeypatch: pytest.MonkeyPatch, source_ids: str
) -> None:
    parse_uuid = MagicMock(side_effect=AssertionError("UUID parsing should not run"))
    loader = AsyncMock()
    monkeypatch.setattr(evidence, "UUID", parse_uuid)
    monkeypatch.setattr(evidence, "to_thread_finish_on_cancel", loader)

    with pytest.raises(HTTPException) as rejected:
        await evidence.get_evidence_meter(
            claim="A grounded classification claim",
            source_ids=source_ids,
            query_id=None,
            _rate_limit=True,
            current_user=_user(),
            db=MagicMock(),
        )

    assert rejected.value.status_code == 400
    parse_uuid.assert_not_called()
    loader.assert_not_awaited()


@pytest.mark.asyncio
async def test_classify_rejects_exhausted_org_budget_before_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loaded = AsyncMock(return_value=(SimpleNamespace(), _sources(1)))
    provider = AsyncMock()
    admission = AsyncMock(return_value=False)
    monkeypatch.setattr(evidence, "to_thread_finish_on_cancel", loaded)
    monkeypatch.setattr(evidence, "admit_expensive_work_units", admission)
    monkeypatch.setattr(evidence.stance_classifier, "classify_sources_batch", provider)
    user = _user()

    with pytest.raises(HTTPException) as denied:
        await evidence.classify_sources_for_claim(
            claim="A grounded classification claim",
            source_ids=[uuid4()],
            current_user=user,
            db=MagicMock(),
        )

    assert denied.value.status_code == 429
    admission.assert_awaited_once_with(
        user_id=user.id, organization_id=user.organization_id, units=1
    )
    provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_meter_cache_miss_rejects_exhausted_org_budget_before_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loaded = SimpleNamespace(revisions=["revision"], withdrawn_source_ids=[])
    provider = AsyncMock()
    monkeypatch.setattr(
        evidence,
        "to_thread_finish_on_cancel",
        AsyncMock(return_value=(loaded, _sources(1))),
    )
    monkeypatch.setattr(
        evidence.cache_service, "get_evidence_meter", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        evidence, "admit_expensive_work_units", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(evidence.stance_classifier, "classify_sources_batch", provider)

    with pytest.raises(HTTPException) as denied:
        await evidence.get_evidence_meter(
            claim="A grounded classification claim",
            source_ids=str(uuid4()),
            query_id=None,
            _rate_limit=True,
            current_user=_user(),
            db=MagicMock(),
        )

    assert denied.value.status_code == 429
    provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_size_and_claim_length_reject_before_source_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loader = AsyncMock()
    monkeypatch.setattr(evidence, "to_thread_finish_on_cancel", loader)
    for claim, count in (("A grounded classification claim", 26), ("x" * 1001, 1)):
        with pytest.raises(HTTPException) as rejected:
            await evidence.classify_sources_for_claim(
                claim=claim,
                source_ids=[uuid4() for _ in range(count)],
                current_user=_user(),
                db=MagicMock(),
            )
        assert rejected.value.status_code == 400
    loader.assert_not_awaited()


@pytest.mark.asyncio
async def test_source_count_reserves_five_shared_units_atomically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admission = AsyncMock(return_value=True)
    monkeypatch.setattr(evidence, "admit_expensive_work_units", admission)
    user = _user()

    await evidence._admit_paid_classification(user, source_count=25)

    admission.assert_awaited_once_with(
        user_id=user.id, organization_id=user.organization_id, units=5
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [TimeoutError(), RateLimiterUnavailable("private store detail")]
)
async def test_unconfirmed_shared_admission_returns_safe_503_for_budget_window(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    monkeypatch.setattr(
        evidence, "admit_expensive_work_units", AsyncMock(side_effect=failure)
    )
    monkeypatch.setattr(evidence.time, "time", lambda: 125)

    with pytest.raises(HTTPException) as denied:
        await evidence._admit_paid_classification(_user(), source_count=1)

    assert denied.value.status_code == 503
    assert denied.value.detail == "Classification admission temporarily unavailable"
    assert denied.value.headers == {"Retry-After": "55"}


@pytest.mark.asyncio
async def test_full_worker_capacity_rejects_without_debit_or_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Mutation-verified guard: api/evidence/router.py:156. Replacing the
    # acquire condition with `if False:` failed with "saturated worker admitted
    # and charged paid classification"; restoring it passed with:
    # pytest -q tests/unit/api/test_evidence_classification_budget.py::test_full_worker_capacity_rejects_without_debit_or_provider
    slots = SimpleNamespace(acquire=MagicMock(return_value=False), release=MagicMock())
    weighted = AsyncMock(return_value=True)
    provider = AsyncMock()
    monkeypatch.setattr(evidence, "_paid_batch_slots", slots)
    monkeypatch.setattr(evidence, "admit_expensive_work_units", weighted)
    monkeypatch.setattr(evidence.stance_classifier, "classify_sources_batch", provider)

    try:
        await evidence._classify_with_budget(
            user=_user(),
            claim="A grounded classification claim",
            claim_hash="hash",
            sources=_sources(1),
        )
    except HTTPException as denied:
        assert denied.status_code == 429
    else:
        pytest.fail("saturated worker admitted and charged paid classification")

    weighted.assert_not_awaited()
    provider.assert_not_awaited()
    slots.release.assert_not_called()


def test_default_batch_concurrency_is_four() -> None:
    assert evidence.stance_classifier.max_concurrent_classifications == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["meter", "classify"])
async def test_full_capacity_rejects_before_source_loading(
    monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    slots = SimpleNamespace(acquire=MagicMock(return_value=False), release=MagicMock())
    loader = AsyncMock(side_effect=AssertionError("source loading must not start"))
    monkeypatch.setattr(evidence, "_source_load_slots", slots)
    monkeypatch.setattr(evidence, "to_thread_finish_on_cancel", loader)
    source_id = uuid4()

    with pytest.raises(HTTPException) as denied:
        if endpoint == "meter":
            await evidence.get_evidence_meter(
                claim="A grounded classification claim",
                source_ids=str(source_id),
                query_id=None,
                _rate_limit=True,
                current_user=_user(),
                db=MagicMock(),
            )
        else:
            await evidence.classify_sources_for_claim(
                claim="A grounded classification claim",
                source_ids=[source_id],
                current_user=_user(),
                db=MagicMock(),
            )

    assert denied.value.status_code == 429
    assert denied.value.headers == {"Retry-After": "5"}
    loader.assert_not_awaited()
    slots.release.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["meter", "classify"])
async def test_cancelled_unstarted_source_loading_releases_capacity(
    monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    # Mutation-verified: ignoring _SourceLoadPermit.start's released guard in
    # api/evidence/router.py makes the queued worker touch db.get_bind.
    slots = SimpleNamespace(acquire=MagicMock(return_value=True), release=MagicMock())
    queued: dict[str, Any] = {}

    async def queue_then_cancel(
        fn: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> Any:
        queued.update(fn=fn, args=args, kwargs=kwargs)
        raise asyncio.CancelledError

    monkeypatch.setattr(evidence, "_source_load_slots", slots)
    monkeypatch.setattr(evidence, "to_thread_finish_on_cancel", queue_then_cancel)
    source_id = uuid4()
    db = MagicMock()

    with pytest.raises(asyncio.CancelledError):
        if endpoint == "meter":
            await evidence.get_evidence_meter(
                claim="A grounded classification claim",
                source_ids=str(source_id),
                query_id=None,
                _rate_limit=True,
                current_user=_user(),
                db=db,
            )
        else:
            await evidence.classify_sources_for_claim(
                claim="A grounded classification claim",
                source_ids=[source_id],
                current_user=_user(),
                db=db,
            )

    slots.release.assert_called_once_with()
    queued["kwargs"].pop("guard_session")
    with pytest.raises(RuntimeError, match="cancelled before its worker started"):
        queued["fn"](*queued["args"], **queued["kwargs"])
    db.get_bind.assert_not_called()
    slots.release.assert_called_once_with()


def test_oversized_source_error_releases_loader_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = MagicMock()
    monkeypatch.setattr(
        evidence.source_loader,
        "load",
        MagicMock(side_effect=SourceTooLargeError("source too large")),
    )
    slots = BoundedSemaphore(1)
    assert slots.acquire(blocking=False)
    permit = evidence._SourceLoadPermit(slots)

    with pytest.raises(HTTPException) as denied:
        evidence._load_sources_and_release(
            db,
            load_permit=permit,
            organization_id=uuid4(),
            source_ids=[uuid4()],
            claim="A grounded classification claim",
        )

    assert denied.value.status_code == 413
    db.rollback.assert_called_once_with()
    assert slots.acquire(blocking=False)
    slots.release()


@pytest.mark.asyncio
async def test_cached_meter_does_not_wait_for_paid_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paid_slots = SimpleNamespace(
        acquire=MagicMock(return_value=False), release=MagicMock()
    )
    load_slots = SimpleNamespace(
        acquire=MagicMock(return_value=True), release=MagicMock()
    )
    loaded = SimpleNamespace(revisions=["revision"], withdrawn_source_ids=[])
    monkeypatch.setattr(evidence, "_paid_batch_slots", paid_slots)
    monkeypatch.setattr(evidence, "_source_load_slots", load_slots)
    monkeypatch.setattr(
        evidence,
        "to_thread_finish_on_cancel",
        AsyncMock(return_value=(loaded, _sources(1))),
    )
    monkeypatch.setattr(
        evidence.cache_service,
        "get_evidence_meter",
        AsyncMock(
            return_value={
                "claim": "A grounded classification claim",
                "claim_hash": "cached_claim_hash",
                "total_sources": 1,
                "supporting": 1,
                "opposing": 0,
                "neutral": 0,
                "not_addressed": 0,
                "consensus_level": "insufficient_data",
                "average_confidence": 0.9,
                "retracted_sources": 0,
                "cached": True,
                "reproducibility_hash": "cached_revisions",
            }
        ),
    )

    result = await evidence.get_evidence_meter(
        claim="A grounded classification claim",
        source_ids=str(uuid4()),
        query_id=None,
        _rate_limit=True,
        current_user=_user(),
        db=MagicMock(),
    )

    assert result.cached is True
    paid_slots.acquire.assert_not_called()
    load_slots.release.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["meter", "classify"])
async def test_abandoned_db_worker_keeps_source_load_capacity(
    monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    # Mutation-verified: releasing the slot before db.rollback in
    # api/evidence/router.py admits a second request during rollback.
    slots = BoundedSemaphore(1)
    entered = Event()
    unblock = Event()
    rollback_entered = Event()
    unblock_rollback = Event()
    first_db = MagicMock()

    def blocked_rollback() -> None:
        rollback_entered.set()
        assert unblock_rollback.wait(5), "test rollback was not released"

    first_db.rollback.side_effect = blocked_rollback

    def blocked_load(*_args: object, **_kwargs: object) -> None:
        entered.set()
        assert unblock.wait(5), "test worker was not released"
        raise SourceTooLargeError("source too large")

    real_offload = evidence.to_thread_finish_on_cancel

    async def fast_cancel(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return await real_offload(fn, *args, max_wait=0.02, **kwargs)

    monkeypatch.setattr(evidence, "_source_load_slots", slots)
    monkeypatch.setattr(evidence, "to_thread_finish_on_cancel", fast_cancel)
    monkeypatch.setattr(evidence.source_loader, "load", blocked_load)
    source_id = uuid4()

    async def route(db: MagicMock) -> object:
        if endpoint == "meter":
            return await evidence.get_evidence_meter(
                claim="A grounded classification claim",
                source_ids=str(source_id),
                query_id=None,
                _rate_limit=True,
                current_user=_user(),
                db=db,
            )
        return await evidence.classify_sources_for_claim(
            claim="A grounded classification claim",
            source_ids=[source_id],
            current_user=_user(),
            db=db,
        )

    task = asyncio.create_task(route(first_db))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not slots.acquire(blocking=False)
        with pytest.raises(HTTPException) as denied:
            await route(MagicMock())
        assert denied.value.status_code == 429
    finally:
        unblock.set()
        try:
            assert await asyncio.to_thread(rollback_entered.wait, 5)
            assert not slots.acquire(blocking=False)
            with pytest.raises(HTTPException) as denied_during_rollback:
                await route(MagicMock())
            assert denied_during_rollback.value.status_code == 429
        finally:
            unblock_rollback.set()

    for _ in range(500):
        if slots.acquire(blocking=False):
            slots.release()
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("worker did not release source-load capacity")
