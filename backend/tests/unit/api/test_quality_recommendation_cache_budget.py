"""Request-derived recommendation criteria and retained cache data stay bounded."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Iterator, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.quality import quality_recommendations as routes
from src.core.dependencies import get_current_user
from src.models.user import User, UserRole
from src.services.quality.quality_recommendations_service import (
    QualityInsight,
    QualityRecommendationsService,
    RecommendationCapacityExceeded,
    RecommendationCategory,
)

pytestmark = pytest.mark.unit


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/v1/analytics/recommendations")
    app.dependency_overrides[get_current_user] = lambda: cast(
        User,
        SimpleNamespace(id=uuid4(), organization_id=uuid4(), role=UserRole.USER),
    )
    return TestClient(app)


@pytest.mark.parametrize(
    "body",
    [
        {"focus_areas": ["content"] * 7},
        {"days_back": 0},
        {"days_back": 366},
        {"focus_areas": ["unknown"]},
    ],
)
def test_generate_rejects_unbounded_or_invalid_criteria_before_work(
    monkeypatch: pytest.MonkeyPatch, body: dict
) -> None:
    generator = AsyncMock(return_value=[])
    monkeypatch.setattr(
        routes.quality_recommendations_service, "generate_recommendations", generator
    )
    with _client() as client:
        response = client.post("/api/v1/analytics/recommendations/generate", json=body)

    assert response.status_code == 422
    generator.assert_not_awaited()


def test_generate_deduplicates_valid_categories(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generator = AsyncMock(return_value=[])
    monkeypatch.setattr(
        routes.quality_recommendations_service, "generate_recommendations", generator
    )
    with _client() as client:
        response = client.post(
            "/api/v1/analytics/recommendations/generate",
            json={
                "focus_areas": ["content", "content", "indexing"],
                "priority_filter": "high",
                "days_back": 365,
            },
        )

    assert response.status_code == 200
    call = generator.await_args
    assert call is not None
    assert call.kwargs["focus_areas"] == [
        RecommendationCategory.CONTENT,
        RecommendationCategory.INDEXING,
    ]
    assert call.kwargs["days_back"] == 365


async def test_distinct_valid_requests_keep_cache_entries_and_bytes_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = QualityRecommendationsService()
    collect = AsyncMock(return_value=([], True))
    monkeypatch.setattr(service, "_collect_insights", collect)
    monkeypatch.setattr(
        service, "_generate_content_recommendations", AsyncMock(return_value=[])
    )

    for days_back in range(1, 101):
        await service.generate_recommendations(
            "same-org",
            focus_areas=[RecommendationCategory.CONTENT],
            days_back=days_back,
        )

    assert len(service.recommendation_cache) == service._MAX_CACHE_ENTRIES
    assert sum(entry["bytes"] for entry in service.recommendation_cache.values()) <= (
        service._MAX_CACHE_ENTRIES * service._MAX_CACHE_ENTRY_BYTES
    )
    await service.generate_recommendations(
        "same-org",
        focus_areas=[RecommendationCategory.CONTENT, RecommendationCategory.CONTENT],
        days_back=100,
    )
    assert collect.await_count == 100


def test_expired_and_oversized_values_are_not_retained() -> None:
    service = QualityRecommendationsService()
    service.insight_cache["expired"] = {
        "insights": [],
        "timestamp": datetime.utcnow() - timedelta(seconds=service.cache_ttl + 1),
    }
    insight = QualityInsight(
        metric_name="large",
        current_value=0,
        target_value=1,
        gap=1,
        trend="stable",
        impact_area="content",
        root_causes=[],
        related_metrics=[],
        supporting_data={"blob": "x" * (service._MAX_CACHE_ENTRY_BYTES + 1)},
    )

    service._store_bounded_cache(
        service.insight_cache, "too-large", "insights", [insight]
    )
    assert "too-large" not in service.insight_cache
    assert "expired" not in service.insight_cache
    service._store_bounded_cache(service.insight_cache, "small", "insights", [])
    assert list(service.insight_cache) == ["small"]


def test_concurrent_cache_eviction_keeps_one_entry() -> None:
    """Mutation: remove service cache-write lock at line 201.

    Run ``pytest -q backend/tests/unit/api/test_quality_recommendation_cache_budget.py
    -k concurrent_cache_eviction``. The concurrent writers then raise KeyError
    for the already-evicted seed; the restored lock keeps one entry.
    """

    class ContendedCache(dict[str, dict[str, Any]]):
        def __init__(self) -> None:
            super().__init__()
            self.barrier = threading.Barrier(2)

        def __iter__(self) -> Iterator[str]:
            keys = list(super().keys())
            try:
                self.barrier.wait(timeout=0.1)
            except threading.BrokenBarrierError:
                pass  # The guarded path serializes access, so only one arrives.
            return iter(keys)

    service = QualityRecommendationsService()
    service._MAX_CACHE_ENTRIES = 1
    cache = ContendedCache()
    cache["seed"] = {"insights": [], "timestamp": datetime.utcnow()}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(service._store_bounded_cache, cache, key, "insights", [])
            for key in ("first", "second")
        ]
        for future in futures:
            future.result()

    assert len(cache) == 1
    assert next(iter(cache)) in {"first", "second"}


async def test_distinct_keys_and_insights_share_fail_fast_generation_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutation: remove both service decorators at lines 211/312.

    Run ``pytest -q backend/tests/unit/api/test_quality_recommendation_cache_budget.py
    -k distinct_keys_and_insights_share_fail_fast_generation_cap``. The third
    distinct request times out instead of failing fast; restored guard passes.
    """
    service = QualityRecommendationsService()
    monkeypatch.setattr(service, "_MAX_ACTIVE_GENERATIONS", 2)
    entered = asyncio.Event()
    release = asyncio.Event()
    active = 0
    peak = 0

    async def hold_insights(*_args: object) -> tuple[list[QualityInsight], bool]:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active == 2:
            entered.set()
        try:
            await release.wait()
        finally:
            active -= 1
        return [], True

    monkeypatch.setattr(service, "_collect_insights", hold_insights)
    recommendation = asyncio.create_task(
        service.generate_recommendations("org", days_back=1)
    )
    insight = asyncio.create_task(service.analyze_quality_insights("org", days_back=2))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        with pytest.raises(RecommendationCapacityExceeded):
            await asyncio.wait_for(
                service.generate_recommendations("org", days_back=3), timeout=0.1
            )
        assert peak == 2
        assert service._active_generations == 2
    finally:
        release.set()
        await asyncio.gather(recommendation, insight)

    assert service._active_generations == 0
    assert await service.generate_recommendations("org", days_back=4) == []


async def test_warm_cache_hits_survive_generation_saturation_across_tenants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = QualityRecommendationsService()
    monkeypatch.setattr(service, "_MAX_ACTIVE_GENERATIONS", 1)
    for name in (
        "_analyze_relevance_insights",
        "_analyze_precision_insights",
        "_analyze_recall_insights",
        "_analyze_response_time_insights",
        "_analyze_user_satisfaction_insights",
    ):
        monkeypatch.setattr(service, name, AsyncMock(return_value=[]))
    monkeypatch.setattr(
        service, "_generate_content_recommendations", AsyncMock(return_value=[])
    )

    assert await service.analyze_quality_insights("cached-tenant", days_back=31) == []
    assert (
        await service.generate_recommendations(
            "cached-tenant",
            focus_areas=[RecommendationCategory.CONTENT],
            days_back=30,
        )
        == []
    )

    entered = asyncio.Event()
    release = asyncio.Event()

    async def hold_collect(
        _organization_id: str, _days_back: int
    ) -> tuple[list[QualityInsight], bool]:
        entered.set()
        await release.wait()
        return [], True

    monkeypatch.setattr(service, "_collect_insights", hold_collect)
    busy = asyncio.create_task(
        service.generate_recommendations(
            "busy-tenant",
            focus_areas=[RecommendationCategory.CONTENT],
            days_back=32,
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        assert (
            await asyncio.wait_for(
                service.generate_recommendations(
                    "cached-tenant",
                    focus_areas=[RecommendationCategory.CONTENT],
                    days_back=30,
                ),
                timeout=0.2,
            )
            == []
        )
        assert (
            await asyncio.wait_for(
                service.analyze_quality_insights("cached-tenant", days_back=31),
                timeout=0.2,
            )
            == []
        )
        assert service._active_generations == 1
    finally:
        release.set()
        await busy

    assert service._active_generations == 0


async def test_cancelled_generation_releases_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = QualityRecommendationsService()
    monkeypatch.setattr(service, "_MAX_ACTIVE_GENERATIONS", 1)
    entered = asyncio.Event()

    async def hold_insights(*_args: object) -> tuple[list[QualityInsight], bool]:
        entered.set()
        await asyncio.Event().wait()
        return [], True

    monkeypatch.setattr(service, "_collect_insights", hold_insights)
    task = asyncio.create_task(service.generate_recommendations("org"))
    await asyncio.wait_for(entered.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert service._active_generations == 0


async def test_failed_generation_releases_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = QualityRecommendationsService()
    monkeypatch.setattr(service, "_MAX_ACTIVE_GENERATIONS", 1)
    collect = AsyncMock(side_effect=RuntimeError("metrics unavailable"))
    monkeypatch.setattr(service, "_collect_insights", collect)

    with pytest.raises(RuntimeError, match="metrics unavailable"):
        await service.generate_recommendations("org")
    assert service._active_generations == 0

    collect.side_effect = None
    collect.return_value = ([], True)
    assert await service.generate_recommendations("org") == []
    assert service._active_generations == 0


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/recommendations"),
        ("get", "/insights"),
        ("get", "/summary"),
        ("get", "/metrics"),
        ("post", "/generate"),
    ],
)
def test_busy_generation_returns_retryable_response(
    monkeypatch: pytest.MonkeyPatch, method: str, path: str
) -> None:
    generator = AsyncMock(side_effect=RecommendationCapacityExceeded())
    monkeypatch.setattr(
        routes.quality_recommendations_service, "generate_recommendations", generator
    )
    monkeypatch.setattr(
        routes.quality_recommendations_service, "analyze_quality_insights", generator
    )

    with _client() as client:
        response = getattr(client, method)(
            "/api/v1/analytics/recommendations" + path,
            **({"json": {}} if method == "post" else {}),
        )

    assert response.status_code == 503
    assert response.json()["detail"] == "Recommendation generation is busy"
    assert response.headers["Retry-After"] == "1"
