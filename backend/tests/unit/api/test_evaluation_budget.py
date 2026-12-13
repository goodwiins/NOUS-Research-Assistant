"""GOO-950: bounded evaluation payloads and pre-enqueue admission."""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Callable, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from kombu.exceptions import OperationalError
from pydantic import BaseModel, ValidationError

from src.api.infrastructure import evaluation
from src.core.database import get_db_sync
from src.core.dependencies import get_current_user
from src.core.thread_offload import to_thread_finish_on_cancel
from src.models.evaluation import EvaluationJob
from src.models.user import User

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def isolate_capacity_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route unit tests use synthetic sessions; PostgreSQL covers preflight."""
    monkeypatch.setattr(evaluation, "_preflight_for_user", lambda *_args: None)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["dataset", "batch", "real_time"])
@pytest.mark.parametrize("dispatch_fails", [False, True])
async def test_cancellation_after_commit_still_dispatches_job(
    monkeypatch: pytest.MonkeyPatch, kind: str, dispatch_fails: bool
) -> None:
    """A cancelled request cannot strand a committed PENDING capacity row."""
    user = cast(User, SimpleNamespace(id=uuid4(), organization_id=uuid4()))
    db = MagicMock()
    db.info = {}
    job = SimpleNamespace(id=uuid4())
    committed = threading.Event()
    dispatch_entered = threading.Event()
    release_dispatch = threading.Event()
    dispatched: list[str] = []
    cleanups: list[str] = []
    monkeypatch.setattr(
        evaluation, "_fail_job_quietly", lambda job_id: cleanups.append(job_id)
    )

    def persist(*_args: object) -> SimpleNamespace:
        committed.set()
        return job

    def dispatch(job_id: str) -> None:
        assert committed.is_set()
        dispatch_entered.set()
        assert release_dispatch.wait(3)
        if dispatch_fails:
            raise OperationalError("broker down")
        dispatched.append(job_id)

    operation: Callable[..., Any]
    args: tuple[Any, ...]
    if kind == "dataset":
        monkeypatch.setattr(evaluation, "_reserve_for_user", lambda *_args: None)
        monkeypatch.setattr(
            evaluation.rag_evaluation_service, "_create_evaluation_job_sync", persist
        )
        monkeypatch.setattr(evaluation.run_rag_triad_evaluation, "delay", dispatch)
        operation = evaluation._accept_and_dispatch_dataset
        args = (db, user, MagicMock())
    else:
        monkeypatch.setattr(evaluation, "_persist_admitted_job", persist)
        operation = evaluation._accept_and_dispatch_job
        args = (db, user, MagicMock(), dispatch)

    task = asyncio.create_task(
        to_thread_finish_on_cancel(operation, *args, guard_session=db)
    )
    assert await asyncio.to_thread(dispatch_entered.wait, 3)
    task.cancel()
    await asyncio.sleep(0)
    release_dispatch.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    if dispatch_fails:
        assert dispatched == []
        assert cleanups == [str(job.id)]
    else:
        assert dispatched == [str(job.id)]
        assert cleanups == []


@pytest.mark.parametrize("kind", ["dataset", "batch", "real_time"])
def test_refresh_failure_rolls_back_before_dispatch(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from src.models.evaluation import EvaluationType
    from src.services.evaluation.rag_evaluation_service import (
        EvaluationRequest,
        RAGEvaluationInput,
    )

    db = MagicMock()
    db.refresh.side_effect = RuntimeError("refresh unavailable")
    user = cast(User, SimpleNamespace(id=uuid4(), organization_id=uuid4()))
    monkeypatch.setattr(evaluation, "_reserve_for_user", lambda *_args: None)
    dispatch = MagicMock()
    if kind == "dataset":
        request = EvaluationRequest(
            name="test",
            evaluation_type=EvaluationType.RAG_TRIAD,
            dataset=[
                RAGEvaluationInput(query="q", generated_answer="", retrieved_context=[])
            ],
            parameters={},
            user_id=str(user.id),
            organization_id=str(user.organization_id),
        )
        with pytest.raises(RuntimeError, match="refresh unavailable"):
            evaluation._accept_and_dispatch_dataset(db, user, request)
        db.rollback.assert_called_once()
    else:
        job = EvaluationJob(
            name="test",
            evaluation_type=EvaluationType.BATCH_EVALUATION.value,
            user_id=user.id,
            organization_id=user.organization_id,
        )
        with pytest.raises(RuntimeError, match="refresh unavailable"):
            evaluation._accept_and_dispatch_job(db, user, job, dispatch)
        dispatch.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.parametrize(
    ("model", "payload"),
    [
        (evaluation.DatasetEvaluationRequest, {"name": "n", "questions": ["q"] * 11}),
        (evaluation.BatchEvaluationRequest, {"name": "n", "queries": ["q"] * 11}),
        (
            evaluation.DatasetEvaluationRequest,
            {"name": "n", "questions": ["q"], "contexts": [["x" * 4000] * 11]},
        ),
        (
            evaluation.RealTimeEvaluationRequest,
            {
                "query": "q",
                "generated_answer": "a",
                "retrieved_context": ["x" * 4000] * 9,
            },
        ),
    ],
)
def test_paid_input_budget_rejects_oversized_work(
    model: type[BaseModel], payload: dict
) -> None:
    with pytest.raises(ValidationError):
        model.model_validate(payload)


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/evaluation/jobs", {"name": "n", "questions": ["q"]}),
        ("/evaluation/jobs/batch", {"name": "n", "queries": ["q"]}),
    ],
)
def test_search_type_over_64_characters_returns_422_before_admission(
    monkeypatch: pytest.MonkeyPatch, path: str, payload: dict
) -> None:
    user = SimpleNamespace(id=uuid4(), organization_id=uuid4())
    app = FastAPI()
    app.include_router(evaluation.router)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_sync] = lambda: MagicMock()
    preflight = MagicMock()
    gate = AsyncMock(return_value=True)
    monkeypatch.setattr(evaluation, "_preflight_for_user", preflight)
    monkeypatch.setattr(evaluation, "admit_expensive_work", gate)

    response = TestClient(app, raise_server_exceptions=False).post(
        path, json={**payload, "search_type": "x" * 65}
    )

    assert response.status_code == 422
    preflight.assert_not_called()
    gate.assert_not_awaited()


def test_oversized_evaluation_type_returns_short_400_without_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = SimpleNamespace(id=uuid4(), organization_id=uuid4())
    db = MagicMock()
    app = FastAPI()
    app.include_router(evaluation.router)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_sync] = lambda: db
    preflight = MagicMock()
    gate = AsyncMock(return_value=True)
    task = MagicMock()
    monkeypatch.setattr(evaluation, "_preflight_for_user", preflight)
    monkeypatch.setattr(evaluation, "admit_expensive_work", gate)
    monkeypatch.setattr(evaluation, "run_rag_triad_evaluation", task)
    huge_type = "secret-marker-" + "x" * (2 * 1024 * 1024)

    response = TestClient(app, raise_server_exceptions=False).post(
        "/evaluation/jobs",
        json={"name": "n", "questions": ["q"], "evaluation_type": huge_type},
    )

    assert response.status_code == 400
    assert len(response.content) < 2048
    assert b"secret-marker" not in response.content
    preflight.assert_not_called()
    gate.assert_not_awaited()
    db.add.assert_not_called()
    task.delay.assert_not_called()


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/evaluation/jobs", {"name": "n", "questions": ["q"]}),
        ("/evaluation/jobs/batch", {"name": "n", "queries": ["q"]}),
        (
            "/evaluation/real-time",
            {"query": "q", "generated_answer": "a", "retrieved_context": ["c"]},
        ),
    ],
)
def test_shared_budget_denies_before_persistence_or_enqueue(
    monkeypatch: pytest.MonkeyPatch, path: str, payload: dict
) -> None:
    user = SimpleNamespace(id=uuid4(), organization_id=uuid4())
    db = MagicMock()
    app = FastAPI()
    app.include_router(evaluation.router)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_sync] = lambda: db
    gate = AsyncMock(return_value=False)
    monkeypatch.setattr(evaluation, "admit_expensive_work", gate)
    dataset_task = MagicMock()
    batch_task = MagicMock()
    real_time_task = MagicMock()
    monkeypatch.setattr(evaluation, "run_rag_triad_evaluation", dataset_task)
    monkeypatch.setattr(evaluation, "run_batch_evaluation", batch_task)
    monkeypatch.setattr(evaluation, "run_real_time_evaluation", real_time_task)

    response = TestClient(app, raise_server_exceptions=False).post(path, json=payload)

    assert response.status_code == 429
    db.add.assert_not_called()
    dataset_task.delay.assert_not_called()
    batch_task.delay.assert_not_called()
    real_time_task.delay.assert_not_called()


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/evaluation/jobs", {"name": "n", "questions": ["q"]}),
        ("/evaluation/jobs/batch", {"name": "n", "queries": ["q"]}),
        (
            "/evaluation/real-time",
            {"query": "q", "generated_answer": "a", "retrieved_context": ["c"]},
        ),
    ],
)
def test_capacity_denies_before_persistence_or_enqueue(
    monkeypatch: pytest.MonkeyPatch, path: str, payload: dict
) -> None:
    user = SimpleNamespace(id=uuid4(), organization_id=uuid4())
    db = MagicMock()
    app = FastAPI()
    app.include_router(evaluation.router)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_sync] = lambda: db
    monkeypatch.setattr(
        evaluation, "admit_expensive_work", AsyncMock(return_value=True)
    )

    def deny_capacity(_db: object, _user: object) -> None:
        raise HTTPException(status_code=429, detail="Evaluation capacity reached")

    monkeypatch.setattr(evaluation, "_reserve_for_user", deny_capacity)
    dataset_task = MagicMock()
    batch_task = MagicMock()
    real_time_task = MagicMock()
    monkeypatch.setattr(evaluation, "run_rag_triad_evaluation", dataset_task)
    monkeypatch.setattr(evaluation, "run_batch_evaluation", batch_task)
    monkeypatch.setattr(evaluation, "run_real_time_evaluation", real_time_task)

    response = TestClient(app, raise_server_exceptions=False).post(path, json=payload)

    assert response.status_code == 429
    db.add.assert_not_called()
    dataset_task.delay.assert_not_called()
    batch_task.delay.assert_not_called()
    real_time_task.delay.assert_not_called()


def test_real_time_reserves_a_job_before_enqueue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = SimpleNamespace(id=uuid4(), organization_id=uuid4())
    db = MagicMock()

    def refresh(job: EvaluationJob) -> None:
        setattr(job, "id", uuid4())
        setattr(job, "created_at", datetime.now(timezone.utc))

    db.refresh.side_effect = refresh
    app = FastAPI()
    app.include_router(evaluation.router)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_sync] = lambda: db
    monkeypatch.setattr(
        evaluation, "admit_expensive_work", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(evaluation, "_reserve_for_user", lambda _db, _user: None)
    task = MagicMock()
    task.delay.return_value = SimpleNamespace(id="celery-1")
    monkeypatch.setattr(evaluation, "run_real_time_evaluation", task)

    response = TestClient(app, raise_server_exceptions=False).post(
        "/evaluation/real-time",
        json={"query": "q", "generated_answer": "a", "retrieved_context": ["c"]},
    )

    assert response.status_code == 200, response.text
    job = db.add.call_args.args[0]
    assert job.user_id == user.id
    assert job.organization_id == user.organization_id
    assert job.status == "pending"
    assert task.delay.call_args.kwargs["job_id"] == str(job.id)
    db.commit.assert_called_once()
