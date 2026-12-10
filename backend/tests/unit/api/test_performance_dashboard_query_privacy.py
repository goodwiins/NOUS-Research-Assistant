"""Ordinary members must not receive coworkers' raw search query text."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.quality import performance_dashboard as dashboard
from src.core.dependencies import get_current_user
from src.models.user import User, UserRole

pytestmark = pytest.mark.unit

PRIVATE_QUERY = "coworker private research topic"


def _client(role: UserRole) -> TestClient:
    app = FastAPI()
    app.include_router(dashboard.router, prefix="/api/v1/analytics/performance")
    app.dependency_overrides[get_current_user] = lambda: cast(
        User, SimpleNamespace(id=uuid4(), organization_id=uuid4(), role=role)
    )
    return TestClient(app)


@pytest.mark.parametrize(
    ("role", "may_read_queries"),
    [(UserRole.USER, False), (UserRole.ANALYST, True), (UserRole.ADMIN, True)],
)
def test_overview_and_exports_scope_raw_queries(
    monkeypatch: pytest.MonkeyPatch, role: UserRole, may_read_queries: bool
) -> None:
    cached: dict[str, Any] = {
        "timestamp": "2026-12-10T00:00:00Z",
        "time_range": "24h",
        "search_performance": {
            "total_searches": 1,
            "top_queries": [{"query": PRIVATE_QUERY, "count": 1}],
        },
    }
    monkeypatch.setattr(
        dashboard.performance_dashboard_service,
        "get_dashboard_overview",
        AsyncMock(return_value=cached),
    )

    with _client(role) as client:
        overview = client.get("/api/v1/analytics/performance/overview")
        json_export = client.get("/api/v1/analytics/performance/export?format=json")
        csv_export = client.get("/api/v1/analytics/performance/export?format=csv")

    assert overview.status_code == 200
    assert json_export.status_code == 200
    assert csv_export.status_code == 200
    for response in (overview, json_export):
        assert (PRIVATE_QUERY in response.text) is may_read_queries
    # The current CSV formatter writes a list length rather than its rows.
    assert ("search_performance_top_queries" in csv_export.text) is may_read_queries
    # A shared cached overview must retain its complete data for authorized users.
    assert cached["search_performance"]["top_queries"][0]["query"] == PRIVATE_QUERY


@pytest.mark.parametrize(
    ("role", "may_read_queries"),
    [(UserRole.USER, False), (UserRole.ANALYST, True)],
)
def test_search_performance_scopes_raw_queries(
    monkeypatch: pytest.MonkeyPatch, role: UserRole, may_read_queries: bool
) -> None:
    performance = SimpleNamespace(
        total_searches=1,
        avg_response_time=None,
        p95_response_time=0,
        success_rate=1,
        no_results_rate=0,
        top_queries=[{"query": PRIVATE_QUERY, "count": 1}],
        search_types=[],
        errors=[],
    )
    monkeypatch.setattr(
        dashboard.performance_dashboard_service,
        "get_search_performance_metrics",
        AsyncMock(return_value=performance),
    )

    with _client(role) as client:
        response = client.get("/api/v1/analytics/performance/search-performance")

    assert response.status_code == 200
    assert (PRIVATE_QUERY in response.text) is may_read_queries
    assert performance.top_queries[0]["query"] == PRIVATE_QUERY


@pytest.mark.parametrize(
    ("role", "expected_status"),
    [(UserRole.USER, 403), (UserRole.ANALYST, 200)],
)
def test_top_queries_widget_requires_analytics_role(
    monkeypatch: pytest.MonkeyPatch, role: UserRole, expected_status: int
) -> None:
    create = AsyncMock(return_value=[])
    monkeypatch.setattr(
        dashboard.performance_dashboard_service, "create_dashboard_widgets", create
    )
    config = {
        "title": "Top Queries",
        "widget_type": "table",
        "metrics": ["top_queries"],
        "time_range": "24h",
        "position": {"x": 0, "y": 0},
        "size": {"width": 4, "height": 4},
    }

    with _client(role) as client:
        response = client.post("/api/v1/analytics/performance/widgets", json=[config])

    assert response.status_code == expected_status
    assert create.await_count == (1 if expected_status == 200 else 0)


@pytest.mark.parametrize(
    ("role", "may_read_queries"),
    [(UserRole.USER, False), (UserRole.ANALYST, True)],
)
def test_default_widgets_only_offer_top_queries_to_analytics_roles(
    role: UserRole, may_read_queries: bool
) -> None:
    with _client(role) as client:
        response = client.get("/api/v1/analytics/performance/widgets/defaults")

    assert response.status_code == 200
    widget_ids = {item["id"] for item in response.json()["default_widgets"]}
    assert ("top_queries_table" in widget_ids) is may_read_queries
