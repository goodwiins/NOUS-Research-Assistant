"""Bound client supplied search evaluation work before it reaches the worker."""

import asyncio
import json
import time
from datetime import datetime, timezone
from threading import Event, Lock
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.api.search import search_quality
from src.core.database import get_db
from src.core.dependencies import get_current_user
from src.models.user import User

pytestmark = pytest.mark.unit


def _result(index: int) -> dict[str, Any]:
    timestamp = datetime(2026, 12, 10, tzinfo=timezone.utc).isoformat()
    return {
        "document_id": str(uuid4()),
        "title": f"Paper {index}",
        "document_type": "pdf",
        "content_preview": "A bounded result preview",
        "relevance_score": 0.8,
        "file_size_bytes": 123,
        "created_at": timestamp,
        "updated_at": timestamp,
        "processing_status": "completed",
        "is_public": False,
        "uploaded_by_user_id": str(uuid4()),
        "organization_id": str(uuid4()),
    }


def _body(
    *, results: int = 0, ground_truth: int = 0, limit: int = 100
) -> dict[str, Any]:
    return {
        "search_query": {"query": "paper", "search_type": "semantic", "limit": limit},
        "search_response": {
            "query": "paper",
            "search_id": str(uuid4()),
            "search_type": "semantic",
            "results": [_result(i) for i in range(results)],
            "total_results": results,
            "returned_results": results,
            "search_time_ms": 20.0,
            "limit": limit,
            "offset": 0,
            "has_more": False,
        },
        "ground_truth_docs": [str(uuid4()) for _ in range(ground_truth)],
    }


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(search_quality.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: cast(
        User, SimpleNamespace(id=uuid4(), organization_id=uuid4())
    )
    app.dependency_overrides[get_db] = lambda: None
    return TestClient(app)


@pytest.mark.parametrize(
    "body",
    [
        _body(results=101),
        _body(ground_truth=101),
        _body(results=2, limit=1),
    ],
    ids=["too-many-results", "too-many-ground-truth", "over-query-limit"],
)
def test_evaluation_rejects_oversized_lists_before_work(
    monkeypatch: pytest.MonkeyPatch, body: dict[str, Any]
) -> None:
    evaluator = Mock(side_effect=AssertionError("evaluation must not run"))
    monkeypatch.setattr(
        search_quality.search_quality_service, "evaluate_search", evaluator
    )

    with _client() as client:
        response = client.post("/api/v1/search-quality/evaluate", json=body)

    assert response.status_code == 422
    evaluator.assert_not_called()


def test_evaluation_rejects_excessive_result_text() -> None:
    body = _body(results=1)
    body["search_response"]["results"][0]["content_preview"] = "x" * 100_001

    with _client() as client:
        response = client.post("/api/v1/search-quality/evaluate", json=body)

    assert response.status_code == 422


def test_evaluation_text_budget_includes_search_query() -> None:
    body = _body()
    body["search_query"]["query"] = "q" * 1000
    body["search_response"]["query"] = "r" * 99_001

    with _client() as client:
        response = client.post("/api/v1/search-quality/evaluate", json=body)

    assert response.status_code == 422


def test_evaluation_rejects_oversized_streamed_body_before_validation() -> None:
    body = _body()
    body["padding"] = "x" * search_quality._MAX_EVALUATION_BODY_BYTES
    raw = json.dumps(body).encode()

    with _client() as client:
        response = client.post(
            "/api/v1/search-quality/evaluate",
            content=iter((raw[:100], raw[100:])),
            headers={"content-type": "application/json"},
        )

    assert response.status_code == 413


def test_maximum_bounded_evaluation_succeeds() -> None:
    body = _body(results=100, ground_truth=100)

    with _client() as client:
        response = client.post("/api/v1/search-quality/evaluate", json=body)

    assert response.status_code == 200
    payload = response.json()
    assert len(payload["results"]) == 100
    assert payload["metrics"]["recall"] == 0.0
    assert set(payload["results"][0]) == {
        "document_id",
        "title",
        "document_type",
        "content_preview",
        "relevance_score",
        "metadata",
    }


async def test_evaluations_leave_event_loop_responsive_and_refuse_third_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Mutation proof: releasing the slot at submission instead of worker
    # completion (src/api/search/search_quality.py:212) fails the 429 assertion.
    # PYTHONPATH=backend python -m pytest -q -c backend/pytest.ini \
    #   backend/tests/unit/api/test_search_quality_evaluation_budget.py::test_evaluations_leave_event_loop_responsive_and_refuse_third_worker
    request = search_quality.SearchEvaluationRequest.model_validate(_body(results=1))
    caller = cast(User, SimpleNamespace(id=uuid4(), organization_id=uuid4()))
    original = search_quality.search_quality_service.evaluate_search
    entered = Event()
    release = Event()
    lock = Lock()
    started = 0

    def paused_evaluation(**kwargs: Any) -> Any:
        nonlocal started
        with lock:
            started += 1
            if started == 2:
                entered.set()
        release.wait(timeout=3)
        return original(**kwargs)

    monkeypatch.setattr(
        search_quality.search_quality_service, "evaluate_search", paused_evaluation
    )
    began = time.monotonic()
    tasks = [
        asyncio.create_task(
            search_quality.evaluate_search_quality(request, current_user=caller)
        )
        for _ in range(2)
    ]
    try:
        assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 2), timeout=2.2)
        assert time.monotonic() - began < 2.5
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        # Canceling the HTTP waiter must not free a slot while its worker runs.
        with pytest.raises(HTTPException) as exc:
            await search_quality.evaluate_search_quality(request, current_user=caller)
        assert exc.value.status_code == 429
        assert started == 2
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_evaluation_failure_does_not_log_private_query(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    private_query = "private-search-query-sentinel"
    body = _body()
    body["search_query"]["query"] = private_query
    request = search_quality.SearchEvaluationRequest.model_validate(body)
    caller = cast(User, SimpleNamespace(id=uuid4(), organization_id=uuid4()))

    def fail(**kwargs: Any) -> None:
        raise ValueError(f"Failed while evaluating {private_query}")

    monkeypatch.setattr(search_quality.search_quality_service, "evaluate_search", fail)

    with pytest.raises(HTTPException) as exc:
        await search_quality.evaluate_search_quality(request, current_user=caller)

    assert exc.value.status_code == 500
    assert exc.value.detail == "Internal server error"
    assert private_query not in caplog.text
    assert "ValueError" in caplog.text
