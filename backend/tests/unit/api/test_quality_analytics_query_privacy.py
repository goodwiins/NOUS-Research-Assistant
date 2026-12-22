"""Organization quality analytics must not expose another user's search text."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.quality import quality_metrics as quality
from src.core.database import get_db
from src.core.dependencies import get_current_user
from src.models.user import User, UserRole

pytestmark = pytest.mark.unit

PRIVATE_QUERY = "coworker's confidential search"
ALERT_MESSAGE = f'Quality threshold violation. Query: "{PRIVATE_QUERY}"'


def _client(role: UserRole) -> TestClient:
    app = FastAPI()
    app.include_router(quality.router, prefix="/api/v1/analytics/quality")
    app.dependency_overrides[get_current_user] = lambda: cast(
        User, SimpleNamespace(id=uuid4(), organization_id=uuid4(), role=role)
    )
    app.dependency_overrides[get_db] = lambda: None
    return TestClient(app)


def _search_analytics() -> dict[str, Any]:
    return {
        "period": {"start": "2026-12-09", "end": "2026-12-10"},
        "total_searches": 7,
        "avg_response_time_ms": 42.0,
        "unique_users": 2,
        "top_queries": [{"query": PRIVATE_QUERY, "count": 1}],
        "search_types": [{"type": "hybrid", "count": 7}],
    }


@pytest.mark.parametrize(
    ("role", "may_read_queries"),
    [(UserRole.USER, False), (UserRole.ANALYST, True)],
)
def test_quality_search_and_dashboard_scope_raw_queries(
    monkeypatch: pytest.MonkeyPatch, role: UserRole, may_read_queries: bool
) -> None:
    analytics = _search_analytics()
    alert = SimpleNamespace(
        id=uuid4(),
        severity="high",
        title="Quality threshold violation",
        message=ALERT_MESSAGE,
        created_at=datetime(2026, 12, 10),
        status="active",
    )
    service = quality.quality_metrics_service
    monkeypatch.setattr(service, "get_search_analytics", Mock(return_value=analytics))
    monkeypatch.setattr(service, "get_quality_metrics", Mock(return_value=[]))
    monkeypatch.setattr(service, "get_metric_aggregations", Mock(return_value=[]))
    monkeypatch.setattr(service, "get_active_alerts", Mock(return_value=[alert]))

    with _client(role) as client:
        direct = client.get("/api/v1/analytics/quality/analytics/search")
        dashboard = client.get("/api/v1/analytics/quality/dashboard")
        dashboard_alias = client.get("/api/v1/analytics/quality/analytics/dashboard")

    assert direct.status_code == 200
    assert dashboard.status_code == 200
    assert dashboard_alias.status_code == 200
    for response in (direct, dashboard, dashboard_alias):
        assert (PRIVATE_QUERY in response.text) is may_read_queries
    assert direct.json()["total_searches"] == 7
    for response in (dashboard, dashboard_alias):
        assert response.json()["search_analytics"]["total_searches"] == 7
        assert response.json()["alerts"][0]["message"] == (
            ALERT_MESSAGE if may_read_queries else "Quality threshold violation"
        )
    assert analytics["top_queries"][0]["query"] == PRIVATE_QUERY
    assert alert.message == ALERT_MESSAGE


@pytest.mark.parametrize(
    ("role", "may_read_queries"),
    [(UserRole.USER, False), (UserRole.ANALYST, True)],
)
def test_quality_metric_rows_and_alerts_scope_raw_queries(
    monkeypatch: pytest.MonkeyPatch, role: UserRole, may_read_queries: bool
) -> None:
    metric = SimpleNamespace(
        id=uuid4(),
        metric_type="response_time",
        metric_value=42.0,
        metric_unit="ms",
        query=PRIVATE_QUERY,
        search_type="hybrid",
        measured_at=datetime(2026, 12, 10),
        is_threshold_violation=True,
        evaluation_metadata={"result_count": 2},
    )
    alert = SimpleNamespace(
        id=uuid4(),
        metric=metric,
        severity="high",
        title="Quality threshold violation",
        message=ALERT_MESSAGE,
        status="active",
        created_at=datetime(2026, 12, 10),
        acknowledged_at=None,
        resolved_at=None,
    )
    service = quality.quality_metrics_service
    monkeypatch.setattr(service, "get_quality_metrics", Mock(return_value=[metric]))
    monkeypatch.setattr(service, "get_active_alerts", Mock(return_value=[alert]))

    with _client(role) as client:
        metrics = client.get("/api/v1/analytics/quality/metrics")
        alerts = client.get("/api/v1/analytics/quality/alerts")

    assert metrics.status_code == 200
    assert alerts.status_code == 200
    assert metrics.json()[0]["metric_value"] == 42.0
    assert metrics.json()[0]["query"] == (PRIVATE_QUERY if may_read_queries else None)
    assert alerts.json()[0]["message"] == (
        ALERT_MESSAGE if may_read_queries else "Quality threshold violation"
    )
    assert metric.query == PRIVATE_QUERY
    assert alert.message == ALERT_MESSAGE
