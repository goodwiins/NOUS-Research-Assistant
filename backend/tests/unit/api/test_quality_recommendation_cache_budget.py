"""Request-derived recommendation criteria and retained cache data stay bounded."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import cast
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
