"""GOO-961: bounded first-line admission for paid matrix extraction."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from src.api.research import extraction_matrix as matrix_api
from src.api.research import projects as projects_api
from src.core.config import settings
from src.services.research import extraction_forms_service
from src.services.research_engine.project_access import ResearchAction
from src.shared.scispace_schemas import CreateMatrixRequest

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _admission_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "EXTRACTION_MATRIX_MAX_ACTIVE_PER_PROJECT", 10)
    monkeypatch.setattr(settings, "EXTRACTION_MATRIX_MAX_CREATIONS_PER_DAY", 10)
    monkeypatch.setattr(settings, "EXTRACTION_MATRIX_MAX_AUTO_DOCUMENTS", 10)


def _scalar(value: Any) -> MagicMock:
    result = MagicMock()
    result.scalar_one.return_value = value
    return result


def _rows(values: list[Any]) -> MagicMock:
    result = MagicMock()
    result.all.return_value = [(value,) for value in values]
    return result


def _matrix_request() -> CreateMatrixRequest:
    return cast(
        CreateMatrixRequest,
        CreateMatrixRequest.model_validate(
            {"name": "Evidence", "columns": [{"name": "Method"}]}
        ),
    )


@pytest.mark.parametrize(
    ("active", "recent", "documents", "expected_status", "expected_queries"),
    [
        (10, 0, [], 409, 1),
        (0, 10, [], 429, 2),
        (0, 0, [uuid4() for _ in range(11)], 409, 3),
    ],
)
async def test_matrix_rejects_before_persist_or_queue(
    monkeypatch: pytest.MonkeyPatch,
    active: int,
    recent: int,
    documents: list[Any],
    expected_status: int,
    expected_queries: int,
) -> None:
    project_id, user_id = uuid4(), uuid4()
    user: Any = SimpleNamespace(id=user_id)
    db = AsyncMock()
    db.add = MagicMock()
    db.execute.side_effect = [_scalar(active), _scalar(recent), _rows(documents)]
    resolve = AsyncMock(
        return_value=SimpleNamespace(collection=SimpleNamespace(id=project_id))
    )
    create_version = AsyncMock()
    enqueue = MagicMock()
    monkeypatch.setattr(matrix_api, "resolve_project", resolve)
    monkeypatch.setattr(extraction_forms_service, "create_version", create_version)
    monkeypatch.setattr(matrix_api.run_extraction_matrix, "apply_async", enqueue)

    with pytest.raises(HTTPException) as error:
        await matrix_api.create_matrix(project_id, _matrix_request(), user, db)

    assert error.value.status_code == expected_status
    assert db.execute.await_count == expected_queries
    resolve.assert_awaited_once_with(db, project_id, user_id, ResearchAction.EDIT)
    db.add.assert_not_called()
    db.commit.assert_not_awaited()
    create_version.assert_not_awaited()
    enqueue.assert_not_called()

    if expected_queries >= 2:
        recent_query = db.execute.await_args_list[1].args[0]
        recent_sql = str(recent_query)
        assert "created_at" in recent_sql
        # Deleted matrices still debit the creation window.
        assert "is_deleted" not in recent_sql
        cutoff = next(
            value
            for value in recent_query.compile().params.values()
            if isinstance(value, datetime)
        )
        assert cutoff.tzinfo == timezone.utc
    if expected_queries == 3:
        doc_query = db.execute.await_args_list[2].args[0]
        assert (
            doc_query._limit_clause.value
            == settings.EXTRACTION_MATRIX_MAX_AUTO_DOCUMENTS + 1
        )


async def test_matrix_at_document_limit_enqueues_one_bounded_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id, user_id = uuid4(), uuid4()
    user: Any = SimpleNamespace(id=user_id)
    docs = [uuid4() for _ in range(settings.EXTRACTION_MATRIX_MAX_AUTO_DOCUMENTS)]
    db = AsyncMock()
    db.add = MagicMock()
    db.execute.side_effect = [_scalar(0), _scalar(0), _rows(docs)]
    monkeypatch.setattr(matrix_api, "resolve_project", AsyncMock(return_value=object()))

    async def create_version(_db: Any, _context: Any, matrix: Any, *_args: Any) -> None:
        matrix.id = uuid4()
        matrix.created_at = datetime.utcnow()

    task_kwargs = AsyncMock(return_value={"document_ids": [str(doc) for doc in docs]})
    enqueue = MagicMock()
    monkeypatch.setattr(extraction_forms_service, "create_version", create_version)
    monkeypatch.setattr(extraction_forms_service, "extraction_task_kwargs", task_kwargs)
    monkeypatch.setattr(matrix_api.run_extraction_matrix, "apply_async", enqueue)

    result = await matrix_api.create_matrix(project_id, _matrix_request(), user, db)

    assert result["extraction_task_id"] is not None
    db.add.assert_called_once()
    task_kwargs.assert_awaited_once()
    call = task_kwargs.await_args
    assert call is not None and call.args[2] == docs
    enqueue.assert_called_once()


def _project_doc() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        organization_id=uuid4(),
        title="Paper",
        filename="paper.pdf",
        processing_status="completed",
        created_at=datetime.utcnow(),
        content_text="Research text",
    )


@pytest.mark.parametrize(
    ("readded", "linked_count", "matrix_count", "reason"),
    [
        (True, None, None, "readded_document"),
        (False, 10, None, "project_document_limit"),
        (False, 0, 11, "project_matrix_limit"),
        (False, 9, 10, None),
    ],
)
async def test_document_add_bounds_matrix_fanout_and_reports_skips(
    monkeypatch: pytest.MonkeyPatch,
    readded: bool,
    linked_count: int | None,
    matrix_count: int | None,
    reason: str | None,
) -> None:
    project_id, user_id = uuid4(), uuid4()
    document = _project_doc()
    user: Any = SimpleNamespace(id=user_id, organization_id=document.organization_id)
    existing = (
        SimpleNamespace(
            id=uuid4(), is_deleted=True, created_at=datetime.utcnow(), sort_order=0
        )
        if readded
        else None
    )
    db = AsyncMock()
    db.add = MagicMock()
    doc_result = MagicMock()
    doc_result.scalar_one_or_none.return_value = document
    existing_result = MagicMock()
    existing_result.scalar_one_or_none.return_value = existing
    responses = [doc_result, existing_result]
    if linked_count is not None:
        responses.append(_scalar(linked_count))
    if matrix_count is not None:
        matrix_result = MagicMock()
        matrix_result.scalars.return_value.all.return_value = [
            SimpleNamespace(id=uuid4()) for _ in range(matrix_count)
        ]
        responses.append(matrix_result)
    db.execute.side_effect = responses
    monkeypatch.setattr(projects_api, "_get_project_with_auth", AsyncMock())
    monkeypatch.setattr(
        projects_api, "ProcessingJob", lambda **_kwargs: SimpleNamespace(id=uuid4())
    )
    from src.tasks import enqueue as enqueue_module

    monkeypatch.setattr(
        enqueue_module,
        "enqueue_after_commit_apply_async",
        lambda *_args, **_kwargs: SimpleNamespace(task_id="kg-task"),
    )
    monkeypatch.setattr(enqueue_module, "record_dispatched_task_id", AsyncMock())
    task_kwargs = AsyncMock(return_value={})
    model_enqueue = MagicMock()
    monkeypatch.setattr(extraction_forms_service, "extraction_task_kwargs", task_kwargs)
    monkeypatch.setattr(
        projects_api.run_extraction_matrix, "apply_async", model_enqueue
    )

    result = await projects_api.add_document_to_project(
        project_id, document.id, 0, user, db
    )

    assert result["extraction_skipped_reason"] == reason
    assert len(result["extraction_task_ids"]) == (10 if reason is None else 0)
    assert model_enqueue.call_count == (10 if reason is None else 0)
    if readded:
        assert existing is not None
        assert existing.is_deleted is False
    if matrix_count is not None:
        matrix_query = db.execute.await_args_list[3].args[0]
        assert (
            matrix_query._limit_clause.value
            == settings.EXTRACTION_MATRIX_MAX_ACTIVE_PER_PROJECT + 1
        )
