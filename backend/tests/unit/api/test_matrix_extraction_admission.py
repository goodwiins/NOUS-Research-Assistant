"""GOO-961: bounded first-line admission for paid matrix extraction."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import func, text
from sqlalchemy.ext.asyncio import create_async_engine

from src.api.research import extraction_matrix as matrix_api
from src.api.research import projects as projects_api
from src.core.config import settings
from src.models.document import Document
from src.services.research import extraction_forms_service
from src.services.research.matrix_extraction_admission import Admission
from src.services.research_engine.project_access import (
    ResearchAction,
    project_documents_query,
)
from src.shared.scispace_schemas import (
    CreateMatrixRequest,
    CreateMatrixResult,
    TriggerExtractionRequest,
)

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
    reserve = AsyncMock()
    monkeypatch.setattr(matrix_api, "resolve_project", resolve)
    monkeypatch.setattr(extraction_forms_service, "create_version", create_version)
    monkeypatch.setattr(matrix_api.admission, "reserve", reserve)

    with pytest.raises(HTTPException) as error:
        await matrix_api.create_matrix(project_id, _matrix_request(), user, db)

    assert error.value.status_code == expected_status
    assert db.execute.await_count == expected_queries
    resolve.assert_awaited_once_with(db, project_id, user_id, ResearchAction.EDIT)
    db.add.assert_not_called()
    db.commit.assert_not_awaited()
    create_version.assert_not_awaited()
    reserve.assert_not_awaited()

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


@pytest.mark.parametrize("dispatch_ok", [True, False])
async def test_matrix_at_document_limit_enqueues_one_bounded_batch(
    monkeypatch: pytest.MonkeyPatch, dispatch_ok: bool
) -> None:
    project_id, user_id = uuid4(), uuid4()
    user: Any = SimpleNamespace(id=user_id, organization_id=uuid4())
    docs = [uuid4() for _ in range(settings.EXTRACTION_MATRIX_MAX_AUTO_DOCUMENTS)]
    db = AsyncMock()
    db.add = MagicMock()
    db.execute.side_effect = [_scalar(0), _scalar(0), _rows(docs)]
    monkeypatch.setattr(matrix_api, "resolve_project", AsyncMock(return_value=object()))

    async def create_version(_db: Any, _context: Any, matrix: Any, *_args: Any) -> None:
        matrix.id = uuid4()
        matrix.created_at = datetime.utcnow()

    task_kwargs = AsyncMock(return_value={"document_ids": [str(doc) for doc in docs]})
    reserve = AsyncMock(return_value=Admission("accepted", "reserved-task", len(docs)))
    dispatch = AsyncMock(return_value=dispatch_ok)
    monkeypatch.setattr(extraction_forms_service, "create_version", create_version)
    monkeypatch.setattr(extraction_forms_service, "extraction_task_kwargs", task_kwargs)
    monkeypatch.setattr(matrix_api.admission, "reserve", reserve)
    monkeypatch.setattr(matrix_api.admission, "dispatch", dispatch)

    result = await matrix_api.create_matrix(project_id, _matrix_request(), user, db)

    assert result["extraction_task_id"] is not None
    CreateMatrixResult.model_validate(result)
    db.add.assert_called_once()
    task_kwargs.assert_awaited_once()
    call = task_kwargs.await_args
    assert call is not None and call.args[2] == docs
    reserve.assert_awaited_once()
    dispatch.assert_awaited_once_with("reserved-task")


async def test_matrix_create_response_keeps_saved_categorical_field_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = uuid4()
    user: Any = SimpleNamespace(id=uuid4())
    db = AsyncMock()
    db.add = MagicMock()
    db.execute.side_effect = [_scalar(0), _scalar(0), _rows([])]
    monkeypatch.setattr(matrix_api, "resolve_project", AsyncMock(return_value=object()))

    async def create_version(_db: Any, _context: Any, matrix: Any, *_args: Any) -> None:
        matrix.id = uuid4()
        matrix.created_at = datetime.now(timezone.utc)
        # The stored matrix is only a display summary; the form retains the
        # categorical definition from the validated request.
        matrix.columns = [{"name": "Design", "description": None}]

    monkeypatch.setattr(extraction_forms_service, "create_version", create_version)
    request = CreateMatrixRequest.model_validate(
        {
            "name": "Evidence",
            "columns": [
                {"name": "Design", "type": "categorical", "categories": ["RCT"]}
            ],
        }
    )

    result = await matrix_api.create_matrix(project_id, request, user, db)
    serialized = CreateMatrixResult.model_validate(result).model_dump()

    assert serialized["columns"][0]["type"] == "categorical"
    assert serialized["columns"][0]["categories"] == ["RCT"]


async def test_matrix_create_reports_budget_skip_after_persist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = uuid4()
    user: Any = SimpleNamespace(id=uuid4(), organization_id=uuid4())
    db = AsyncMock()
    db.add = MagicMock()
    db.execute.side_effect = [_scalar(0), _scalar(0), _rows([uuid4()])]
    monkeypatch.setattr(matrix_api, "resolve_project", AsyncMock(return_value=object()))

    async def create_version(_db: Any, _context: Any, matrix: Any, *_args: Any) -> None:
        matrix.id = uuid4()
        matrix.created_at = datetime.utcnow()

    monkeypatch.setattr(extraction_forms_service, "create_version", create_version)
    monkeypatch.setattr(
        extraction_forms_service, "extraction_task_kwargs", AsyncMock(return_value={})
    )
    monkeypatch.setattr(
        matrix_api.admission,
        "reserve",
        AsyncMock(return_value=Admission("budget_exceeded", None)),
    )
    dispatch = AsyncMock()
    monkeypatch.setattr(matrix_api.admission, "dispatch", dispatch)

    result = await matrix_api.create_matrix(project_id, _matrix_request(), user, db)

    assert result["id"] and result["extraction_task_id"] is None
    assert result["extraction_skipped_reason"] == "paid_work_budget"
    CreateMatrixResult.model_validate(result)
    db.add.assert_called_once()
    dispatch.assert_not_awaited()


async def test_manual_extraction_budget_denial_is_429(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    matrix_id, project_id = uuid4(), uuid4()
    user: Any = SimpleNamespace(id=uuid4(), organization_id=uuid4())
    matrix = SimpleNamespace(id=matrix_id, project_id=project_id)
    result = MagicMock()
    result.scalar_one_or_none.return_value = matrix
    db = AsyncMock()
    db.execute.return_value = result
    monkeypatch.setattr(
        matrix_api, "_validate_project_ownership", AsyncMock(return_value=object())
    )
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-provider-key")
    monkeypatch.setattr(
        extraction_forms_service, "extraction_task_kwargs", AsyncMock(return_value={})
    )
    monkeypatch.setattr(
        matrix_api.admission,
        "reserve",
        AsyncMock(return_value=Admission("budget_exceeded", None)),
    )
    dispatch = AsyncMock()
    monkeypatch.setattr(matrix_api.admission, "dispatch", dispatch)

    with pytest.raises(HTTPException) as error:
        await matrix_api.trigger_extraction(
            matrix_id,
            TriggerExtractionRequest(document_ids=[uuid4()]),
            user,
            db,
        )

    assert error.value.status_code == 429
    assert error.value.detail == "Extraction budget exceeded; try again later"
    dispatch.assert_not_awaited()


@pytest.mark.parametrize(
    ("all_pending", "dispatch_ok"),
    [(False, True), (False, False), (True, True)],
)
async def test_manual_extraction_reports_pending_documents_separately(
    monkeypatch: pytest.MonkeyPatch, all_pending: bool, dispatch_ok: bool
) -> None:
    matrix_id, project_id, first_id, second_id = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )
    user: Any = SimpleNamespace(id=uuid4(), organization_id=uuid4())
    matrix = SimpleNamespace(id=matrix_id, project_id=project_id)
    query_result = MagicMock()
    query_result.scalar_one_or_none.return_value = matrix
    db = AsyncMock()
    db.execute.return_value = query_result
    monkeypatch.setattr(
        matrix_api, "_validate_project_ownership", AsyncMock(return_value=object())
    )
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-provider-key")
    monkeypatch.setattr(
        extraction_forms_service,
        "extraction_task_kwargs",
        AsyncMock(return_value={"document_ids": [str(first_id), str(second_id)]}),
    )
    pending_ids = (str(first_id), str(second_id)) if all_pending else (str(first_id),)
    reservation = Admission(
        "already_pending" if all_pending else "accepted",
        "existing-task" if all_pending else "new-task",
        0 if all_pending else 1,
        pending_ids,
    )
    monkeypatch.setattr(
        matrix_api.admission, "reserve", AsyncMock(return_value=reservation)
    )
    dispatch = AsyncMock(return_value=dispatch_ok)
    monkeypatch.setattr(matrix_api.admission, "dispatch", dispatch)
    seed_status = AsyncMock()
    monkeypatch.setattr(
        matrix_api.ExtractionMatrixService, "set_extraction_status", seed_status
    )

    result = await matrix_api.trigger_extraction(
        matrix_id,
        TriggerExtractionRequest(document_ids=[first_id, second_id]),
        user,
        db,
    )

    assert result["task_id"] == reservation.task_id
    assert result["status"] == reservation.status
    assert result["document_ids"] == ([] if all_pending else [str(second_id)])
    assert result["already_pending_document_ids"] == list(pending_ids)
    if all_pending:
        assert result["message"] == "Extraction already pending for 2 document(s)"
        seed_status.assert_not_awaited()
    else:
        assert result["message"] == (
            "Extraction accepted for 1 document(s); 1 already pending"
        )
        seed_status.assert_awaited_once()
    dispatch.assert_awaited_once_with(reservation.task_id)


async def test_durable_task_status_still_checks_matrix_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    matrix_id, project_id = uuid4(), uuid4()
    user: Any = SimpleNamespace(id=uuid4())
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = SimpleNamespace(
        id=matrix_id, project_id=project_id
    )
    db.execute.return_value = result
    monkeypatch.setattr(
        matrix_api.admission,
        "durable_status",
        AsyncMock(return_value={"matrix_id": str(matrix_id), "status": "pending"}),
    )
    check_access = AsyncMock(side_effect=HTTPException(404, "Project not found"))
    monkeypatch.setattr(matrix_api, "_validate_project_ownership", check_access)

    with pytest.raises(HTTPException) as error:
        await matrix_api.get_extraction_task_status("durable-task", user, db)

    assert error.value.status_code == 404
    check_access.assert_awaited_once()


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
    ("readded", "eligible_count", "matrix_count", "reason"),
    [
        (True, None, None, "readded_document"),
        (False, 10, None, "project_document_limit"),
        (False, 0, 11, "project_matrix_limit"),
        (False, 9, 10, "paid_work_budget"),
        (False, 9, 10, None),
    ],
)
async def test_document_add_bounds_matrix_fanout_and_reports_skips(
    monkeypatch: pytest.MonkeyPatch,
    readded: bool,
    eligible_count: int | None,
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
    if eligible_count is not None:
        responses.append(_scalar(eligible_count))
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

    async def make_task_kwargs(*args: Any) -> dict[str, Any]:
        return {"task_id": args[-1]}

    task_kwargs = AsyncMock(side_effect=make_task_kwargs)

    async def reserve_for_task(*_args: Any, **kwargs: Any) -> Admission:
        if reason == "paid_work_budget":
            return Admission("budget_exceeded", None)
        return Admission("accepted", kwargs["task_kwargs"]["task_id"], 1)

    model_reserve = AsyncMock(side_effect=reserve_for_task)
    model_dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr(extraction_forms_service, "extraction_task_kwargs", task_kwargs)
    monkeypatch.setattr(projects_api.admission, "reserve", model_reserve)
    monkeypatch.setattr(projects_api.admission, "dispatch", model_dispatch)

    result = await projects_api.add_document_to_project(
        project_id, document.id, 0, user, db
    )

    assert result["extraction_skipped_reason"] == reason
    assert len(result["extraction_task_ids"]) == (10 if reason is None else 0)
    if eligible_count is not None:
        eligible_query = db.execute.await_args_list[2].args[0]
        eligible_sql = str(eligible_query)
        assert "documents.is_deleted" in eligible_sql
        assert "documents.organization_id" in eligible_sql
        assert "collection_documents.is_deleted" in eligible_sql
        assert "workspaces.is_deleted" in eligible_sql
    assert model_reserve.await_count == (
        1 if reason == "paid_work_budget" else 10 if reason is None else 0
    )
    assert model_dispatch.await_count == (10 if reason is None else 0)
    if readded:
        assert existing is not None
        assert existing.is_deleted is False
    if matrix_count is not None:
        matrix_query = db.execute.await_args_list[3].args[0]
        assert (
            matrix_query._limit_clause.value
            == settings.EXTRACTION_MATRIX_MAX_ACTIVE_PER_PROJECT + 1
        )


async def test_document_count_uses_live_organization_scoped_documents() -> None:
    """Deleted and foreign linked rows cannot consume a live document slot."""
    project_id, workspace_id, owner_id = uuid4(), uuid4(), uuid4()
    organization_id, foreign_organization_id = uuid4(), uuid4()
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as db:
            for ddl in (
                "CREATE TABLE users (id VARCHAR(32) PRIMARY KEY, organization_id VARCHAR(32))",
                "CREATE TABLE workspaces (id VARCHAR(32) PRIMARY KEY, owner_id VARCHAR(32), organization_id VARCHAR(32), is_deleted BOOLEAN NOT NULL)",
                "CREATE TABLE collections (id VARCHAR(32) PRIMARY KEY, workspace_id VARCHAR(32), is_deleted BOOLEAN NOT NULL)",
                "CREATE TABLE documents (id VARCHAR(32) PRIMARY KEY, organization_id VARCHAR(32), is_deleted BOOLEAN NOT NULL)",
                "CREATE TABLE collection_documents (id VARCHAR(32) PRIMARY KEY, collection_id VARCHAR(32), document_id VARCHAR(32), is_deleted BOOLEAN NOT NULL)",
            ):
                await db.execute(text(ddl))
            await db.execute(
                text("INSERT INTO users (id, organization_id) VALUES (:id, :org)"),
                {"id": str(owner_id), "org": str(organization_id)},
            )
            await db.execute(
                text(
                    "INSERT INTO workspaces (id, owner_id, organization_id, is_deleted) VALUES (:id, :owner, :org, 0)"
                ),
                {
                    "id": str(workspace_id),
                    "owner": str(owner_id),
                    "org": str(organization_id),
                },
            )
            await db.execute(
                text(
                    "INSERT INTO collections (id, workspace_id, is_deleted) VALUES (:id, :workspace, 0)"
                ),
                {"id": str(project_id), "workspace": str(workspace_id)},
            )

            live_ids = [str(uuid4()) for _ in range(9)]
            deleted_id, foreign_id = str(uuid4()), str(uuid4())
            documents: list[dict[str, Any]] = [
                {"id": doc_id, "org": str(organization_id), "deleted": 0}
                for doc_id in live_ids
            ]
            documents.extend(
                [
                    {"id": deleted_id, "org": str(organization_id), "deleted": 1},
                    {
                        "id": foreign_id,
                        "org": str(foreign_organization_id),
                        "deleted": 0,
                    },
                ]
            )
            await db.execute(
                text(
                    "INSERT INTO documents (id, organization_id, is_deleted) VALUES (:id, :org, :deleted)"
                ),
                documents,
            )
            await db.execute(
                text(
                    "INSERT INTO collection_documents (id, collection_id, document_id, is_deleted) VALUES (:id, :project, :document, 0)"
                ),
                [
                    {
                        "id": str(uuid4()),
                        "project": str(project_id),
                        "document": doc["id"],
                    }
                    for doc in documents
                ],
            )

            eligible_query = project_documents_query(project_id).with_only_columns(
                func.count(Document.id)
            )
            assert (await db.execute(eligible_query)).scalar_one() == 9
            assert 9 < settings.EXTRACTION_MATRIX_MAX_AUTO_DOCUMENTS

            tenth_id = str(uuid4())
            await db.execute(
                text(
                    "INSERT INTO documents (id, organization_id, is_deleted) VALUES (:id, :org, 0)"
                ),
                {"id": tenth_id, "org": str(organization_id)},
            )
            await db.execute(
                text(
                    "INSERT INTO collection_documents (id, collection_id, document_id, is_deleted) VALUES (:id, :project, :document, 0)"
                ),
                {"id": str(uuid4()), "project": str(project_id), "document": tenth_id},
            )
            assert (await db.execute(eligible_query)).scalar_one() == 10
            assert 10 >= settings.EXTRACTION_MATRIX_MAX_AUTO_DOCUMENTS
    finally:
        await engine.dispose()
