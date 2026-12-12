"""A widget request must have bounded, deduplicated database work."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send

from src.api.quality import performance_dashboard as dashboard
from src.core.dependencies import get_current_user
from src.middleware.path_body_limit import (
    DASHBOARD_WIDGETS_PATH,
    MAX_DASHBOARD_WIDGET_BODY_BYTES,
    PathBodyLimitMiddleware,
)
from src.models.user import User, UserRole
from src.services.quality.performance_dashboard_service import (
    PerformanceDashboardService,
)

pytestmark = pytest.mark.unit


def _config(
    *, metrics: list[str] | None = None, time_range: str = "24h"
) -> dict[str, Any]:
    return {
        "title": "Search chart",
        "widget_type": "line_chart",
        "metrics": metrics if metrics is not None else ["search_volume"],
        "time_range": time_range,
        "position": {"x": 0, "y": 0},
        "size": {"width": 4, "height": 2},
    }


def _client() -> TestClient:
    app = FastAPI()
    app.add_middleware(
        PathBodyLimitMiddleware,
        limits={DASHBOARD_WIDGETS_PATH: MAX_DASHBOARD_WIDGET_BODY_BYTES},
        detail="Widget request body too large",
    )
    app.include_router(dashboard.router, prefix="/api/v1/analytics/performance")
    app.dependency_overrides[get_current_user] = lambda: cast(
        User,
        SimpleNamespace(id=uuid4(), organization_id=uuid4(), role=UserRole.ADMIN),
    )
    return TestClient(app)


@pytest.mark.parametrize(
    "configs",
    [
        [_config() for _ in range(13)],
        [_config(metrics=[f"metric_{index}" for index in range(9)])],
        [_config(metrics=[f"metric_{index}" for index in range(8)]) for _ in range(4)],
        [{**_config(), "metrics": "search_volume"}],
        [_config(metrics=[])],
        [_config(metrics=[" "])],
        [{"metrics": ["search_volume"]}],
    ],
)
def test_widget_request_rejects_unbounded_or_invalid_metrics(
    monkeypatch: pytest.MonkeyPatch, configs: list[dict[str, Any]]
) -> None:
    create = AsyncMock(return_value=[])
    monkeypatch.setattr(
        dashboard.performance_dashboard_service, "create_dashboard_widgets", create
    )

    with _client() as client:
        response = client.post("/api/v1/analytics/performance/widgets", json=configs)

    assert response.status_code == 422
    create.assert_not_awaited()


def test_widget_request_accepts_the_exact_request_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create = AsyncMock(return_value=[])
    monkeypatch.setattr(
        dashboard.performance_dashboard_service, "create_dashboard_widgets", create
    )
    configs = [_config(metrics=["search_volume", "response_time"]) for _ in range(12)]

    with _client() as client:
        response = client.post("/api/v1/analytics/performance/widgets", json=configs)

    assert response.status_code == 200
    create.assert_awaited_once()


@pytest.mark.parametrize(
    "change",
    [
        {"title": "x" * 257},
        {"id": "x" * 129},
        {"position": {"x": {"nested": 1}}},
        {"position": {f"key_{index}": index for index in range(9)}},
        {"size": {"width": [1, 2, 3]}},
    ],
)
def test_widget_request_rejects_unbounded_metadata(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, Any]
) -> None:
    create = AsyncMock(return_value=[])
    monkeypatch.setattr(
        dashboard.performance_dashboard_service, "create_dashboard_widgets", create
    )

    with _client() as client:
        response = client.post(DASHBOARD_WIDGETS_PATH, json=[{**_config(), **change}])

    assert response.status_code == 422
    create.assert_not_awaited()


def test_widget_request_rejects_large_valid_json_before_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create = AsyncMock(return_value=[])
    monkeypatch.setattr(
        dashboard.performance_dashboard_service, "create_dashboard_widgets", create
    )
    body = " " * MAX_DASHBOARD_WIDGET_BODY_BYTES + json.dumps([_config()])

    with _client() as client:
        response = client.post(
            DASHBOARD_WIDGETS_PATH,
            content=body,
            headers={"Content-Type": "application/json"},
        )

    assert response.status_code == 413
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_widget_request_counts_chunked_bytes_without_content_length() -> None:
    inner_called = False

    async def inner(_scope: Scope, _receive: Receive, _send: Send) -> None:
        nonlocal inner_called
        inner_called = True

    middleware = PathBodyLimitMiddleware(
        inner,
        limits={DASHBOARD_WIDGETS_PATH: MAX_DASHBOARD_WIDGET_BODY_BYTES},
        detail="Widget request body too large",
    )
    chunks = iter(
        [
            {
                "type": "http.request",
                "body": b" " * MAX_DASHBOARD_WIDGET_BODY_BYTES,
                "more_body": True,
            },
            {"type": "http.request", "body": b"[]", "more_body": False},
        ]
    )
    sent: list[Message] = []

    async def receive() -> Message:
        return next(chunks)

    async def send(message: Message) -> None:
        sent.append(message)

    await middleware(
        {
            "type": "http",
            "method": "POST",
            "path": DASHBOARD_WIDGETS_PATH,
            "headers": [],
        },
        receive,
        send,
    )

    assert not inner_called
    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 413


def test_main_app_registers_widget_body_limit() -> None:
    from src.main import app

    assert any(
        middleware.cls is PathBodyLimitMiddleware
        and middleware.kwargs.get("limits")
        == {DASHBOARD_WIDGETS_PATH: MAX_DASHBOARD_WIDGET_BODY_BYTES}
        for middleware in app.user_middleware
    )


@pytest.mark.asyncio
async def test_direct_widget_call_rejects_excessive_widget_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create = AsyncMock(return_value=[])
    monkeypatch.setattr(
        dashboard.performance_dashboard_service, "create_dashboard_widgets", create
    )
    user = cast(
        User,
        SimpleNamespace(id=uuid4(), organization_id=uuid4(), role=UserRole.ADMIN),
    )

    with pytest.raises(HTTPException) as error:
        await dashboard.create_dashboard_widgets(
            widget_configs=[_config() for _ in range(13)], current_user=user
        )

    assert error.value.status_code == 422
    create.assert_not_awaited()


def test_widget_request_deduplicates_metric_names_before_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create = AsyncMock(return_value=[])
    monkeypatch.setattr(
        dashboard.performance_dashboard_service, "create_dashboard_widgets", create
    )

    with _client() as client:
        response = client.post(
            "/api/v1/analytics/performance/widgets",
            json=[
                _config(metrics=["search_volume", " search_volume ", "response_time"])
            ],
        )

    assert response.status_code == 200
    create.assert_awaited_once()
    call = create.await_args
    assert call is not None
    assert call.kwargs["widget_configs"][0]["metrics"] == [
        "search_volume",
        "response_time",
    ]


@pytest.mark.parametrize("id_field", [{}, {"id": None}])
def test_widget_response_generates_an_id_when_none_is_provided(
    monkeypatch: pytest.MonkeyPatch, id_field: dict[str, Any]
) -> None:
    chart = AsyncMock(return_value=[{"value": 1}])
    monkeypatch.setattr(
        dashboard.performance_dashboard_service, "get_metric_chart_data", chart
    )
    config = _config()
    config.update(id_field)

    with _client() as client:
        response = client.post("/api/v1/analytics/performance/widgets", json=[config])

    assert response.status_code == 200
    assert response.json()["total_count"] == 1
    assert UUID(response.json()["widgets"][0]["id"])


@pytest.mark.asyncio
async def test_repeated_chart_metrics_share_one_query_per_time_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = PerformanceDashboardService()
    chart = AsyncMock(return_value=[{"value": 1}])
    monkeypatch.setattr(service, "get_metric_chart_data", chart)
    widgets = [
        _config(metrics=["search_volume", "search_volume"]),
        _config(metrics=["search_volume"]),
        _config(metrics=["search_volume"], time_range="7d"),
    ]

    result = await service.create_dashboard_widgets("org-a", widgets)

    assert len(result) == 3
    assert chart.await_count == 2
