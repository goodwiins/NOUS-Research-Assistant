"""Offline tests for extraction-task status response normalization."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.research import extraction_matrix as routes
from src.models.user import User

pytestmark = pytest.mark.unit

TASK_NOT_FOUND = (404, "Extraction task not found")
USER_ID = UUID(int=1)
PROJECT_ID = UUID(int=2)
MATRIX_ID = UUID(int=3)


def _task_status() -> dict[str, Any]:
    return {"matrix_id": MATRIX_ID, "status": "running", "total": 0}


def _db_with_matrix(matrix: SimpleNamespace | None) -> AsyncSession:
    run_result = MagicMock()
    run_result.scalar_one_or_none.return_value = None
    matrix_result = MagicMock()
    matrix_result.scalar_one_or_none.return_value = matrix
    return cast(
        AsyncSession,
        SimpleNamespace(execute=AsyncMock(side_effect=[run_result, matrix_result])),
    )


@pytest.mark.parametrize("missing", ["task", "matrix", "policy"])
@pytest.mark.asyncio
async def test_all_missing_paths_return_the_same_generic_404(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    task_status = None if missing == "task" else _task_status()
    monkeypatch.setattr(
        routes.ExtractionMatrixService,
        "get_extraction_status",
        AsyncMock(return_value=task_status),
    )
    matrix = None if missing == "matrix" else SimpleNamespace(project_id=PROJECT_ID)
    policy = AsyncMock()
    if missing == "policy":
        policy.side_effect = HTTPException(status_code=404, detail="Project not found")
    monkeypatch.setattr(routes, "_validate_project_ownership", policy)

    with pytest.raises(HTTPException) as raised:
        await routes.get_extraction_task_status(
            "synthetic-task",
            current_user=cast(User, SimpleNamespace(id=USER_ID)),
            db=_db_with_matrix(matrix),
        )

    assert (raised.value.status_code, raised.value.detail) == TASK_NOT_FOUND
    if missing == "policy":
        policy.assert_awaited_once()
    else:
        policy.assert_not_awaited()


@pytest.mark.asyncio
async def test_authorized_status_returns_the_original_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task_status = _task_status()
    monkeypatch.setattr(
        routes.ExtractionMatrixService,
        "get_extraction_status",
        AsyncMock(return_value=task_status),
    )
    policy = AsyncMock(return_value=object())
    monkeypatch.setattr(routes, "_validate_project_ownership", policy)
    user = cast(User, SimpleNamespace(id=USER_ID))
    db = _db_with_matrix(SimpleNamespace(project_id=PROJECT_ID))

    result = await routes.get_extraction_task_status(
        "synthetic-task", current_user=user, db=db
    )

    assert result is task_status
    policy.assert_awaited_once_with(PROJECT_ID, user, db)


@pytest.mark.parametrize(
    "error",
    [
        HTTPException(status_code=503, detail="Policy unavailable"),
        RuntimeError("policy failure"),
    ],
    ids=["non-404-http-error", "unexpected-error"],
)
@pytest.mark.asyncio
async def test_unrelated_policy_errors_are_propagated(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    monkeypatch.setattr(
        routes.ExtractionMatrixService,
        "get_extraction_status",
        AsyncMock(return_value=_task_status()),
    )
    policy = AsyncMock(side_effect=error)
    monkeypatch.setattr(routes, "_validate_project_ownership", policy)

    with pytest.raises(Exception) as raised:
        await routes.get_extraction_task_status(
            "synthetic-task",
            current_user=cast(User, SimpleNamespace(id=USER_ID)),
            db=_db_with_matrix(SimpleNamespace(project_id=PROJECT_ID)),
        )

    assert raised.value is error
