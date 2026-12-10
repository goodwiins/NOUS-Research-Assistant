"""Search analytics may not reveal another member's retained query strings."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.search import search
from src.core.dependencies import get_current_user
from src.models.user import User, UserRole

pytestmark = pytest.mark.unit

PRIVATE_QUERY = "coworker's confidential search"


def _client(role: UserRole) -> TestClient:
    app = FastAPI()
    app.include_router(search.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: cast(
        User, SimpleNamespace(id=uuid4(), organization_id=uuid4(), role=role)
    )
    return TestClient(app)


@pytest.mark.parametrize(
    ("role", "may_read_queries"),
    [(UserRole.USER, False), (UserRole.ANALYST, True)],
)
def test_search_analytics_scopes_common_and_zero_result_queries(
    monkeypatch: pytest.MonkeyPatch, role: UserRole, may_read_queries: bool
) -> None:
    cached: dict[str, Any] = {
        "total_searches": 2,
        "average_search_time_ms": 42.0,
        "most_common_queries": [{"query": PRIVATE_QUERY, "count": 2}],
        "search_types_distribution": {"hybrid": 2},
        "zero_result_queries": [PRIVATE_QUERY],
        "average_results_per_search": 0.0,
    }
    loader = AsyncMock(return_value=cached)
    monkeypatch.setattr(search, "run_in_threadpool", loader)

    with _client(role) as client:
        response = client.get("/api/v1/search/analytics")

    assert response.status_code == 200
    assert (PRIVATE_QUERY in response.text) is may_read_queries
    assert response.json()["total_searches"] == 2
    assert response.json()["most_common_queries"] == (
        cached["most_common_queries"] if may_read_queries else []
    )
    assert response.json()["zero_result_queries"] == (
        cached["zero_result_queries"] if may_read_queries else []
    )
    assert cached["most_common_queries"][0]["query"] == PRIVATE_QUERY
    assert cached["zero_result_queries"][0] == PRIVATE_QUERY
    loader.assert_awaited_once()
