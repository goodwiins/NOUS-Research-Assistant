"""GOO-1060: direct processing must reserve work before creating jobs."""

import json
from types import SimpleNamespace
from typing import Any, Iterator, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.api.documents import processing as processing_mod
from src.core.database import get_db
from src.core.dependencies import get_current_organization, get_current_user
from src.middleware.path_body_limit import (
    MAX_DIRECT_PROCESSING_BODY_BYTES,
    PathBodyLimitMiddleware,
)
from src.models.document import Document, DocumentType, ProcessingStatus
from src.models.organization import Organization
from src.models.processing import JobType, ProcessingJob
from src.models.user import User
from src.services.processing import job_retry_service as retry_mod
from src.services.processing.batch_trigger_admission import BatchAdmissionError
from src.services.processing.processing_service import (
    ProcessingPipeline,
    get_processing_service,
)

pytestmark = pytest.mark.unit


@pytest.fixture()
def scenario(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    user_id, organization_id, document_id = (uuid4() for _ in range(3))
    user = SimpleNamespace(id=user_id, has_permission=lambda _: False)
    organization = SimpleNamespace(id=organization_id)
    document = SimpleNamespace(
        id=document_id,
        uploaded_by_user_id=user_id,
        processing_status=ProcessingStatus.PENDING,
    )
    result = MagicMock()
    result.all.return_value = [document]
    db = SimpleNamespace(
        execute=AsyncMock(return_value=result),
        scalar=AsyncMock(return_value=None),
        scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [])),
    )
    job = SimpleNamespace(id=uuid4(), status=SimpleNamespace(value="queued"))
    service = SimpleNamespace(process_document=AsyncMock(return_value=job))
    reserve_direct = AsyncMock(return_value=True)
    monkeypatch.setattr(
        processing_mod.batch_trigger_admission, "reserve_direct", reserve_direct
    )

    # Route authorization is covered by PostgreSQL races; this fake DB only
    # supplies the document projection used by quota/response tests.
    async def live_actor(*_args: Any, **_kwargs: Any) -> Any:
        return user

    monkeypatch.setattr(processing_mod, "lock_live_processing_actor", live_actor)
    app = FastAPI()
    app.add_middleware(
        PathBodyLimitMiddleware,
        limits={
            "/processing/batch": MAX_DIRECT_PROCESSING_BODY_BYTES,
            "/processing/retry": MAX_DIRECT_PROCESSING_BODY_BYTES,
        },
        detail="Processing request body too large",
    )
    app.include_router(processing_mod.router)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_current_organization] = lambda: organization
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_processing_service] = lambda: service
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client,
            user=user,
            organization=organization,
            document=document,
            result=result,
            db=db,
            service=service,
            reserve_direct=reserve_direct,
        )


def _authorized_documents(
    scenario: SimpleNamespace, count: int
) -> list[SimpleNamespace]:
    return [
        SimpleNamespace(
            id=uuid4(),
            uploaded_by_user_id=scenario.user.id,
            processing_status=ProcessingStatus.PENDING,
        )
        for _ in range(count)
    ]


@pytest.mark.parametrize(
    ("path", "field"),
    [("/processing/batch", "document_ids"), ("/processing/retry", "job_ids")],
)
def test_oversized_direct_json_rejected_before_db_and_redis(
    scenario: SimpleNamespace, path: str, field: str
) -> None:
    body = json.dumps({field: [str(uuid4())]}) + " " * MAX_DIRECT_PROCESSING_BODY_BYTES

    response = scenario.client.post(
        path, content=body, headers={"Content-Type": "application/json"}
    )

    assert response.status_code == 413
    scenario.db.execute.assert_not_awaited()
    scenario.reserve_direct.assert_not_awaited()


def test_hundred_uuid_batch_fits_under_direct_body_cap(
    scenario: SimpleNamespace,
) -> None:
    ids = [str(uuid4()) for _ in range(100)]
    body = json.dumps({"document_ids": ids})
    assert len(body.encode()) < MAX_DIRECT_PROCESSING_BODY_BYTES
    scenario.result.all.return_value = []

    response = scenario.client.post(
        "/processing/batch", content=body, headers={"Content-Type": "application/json"}
    )

    assert response.status_code == 200
    assert response.json()["total_requested"] == 100
    scenario.reserve_direct.assert_not_awaited()


def test_single_foreign_document_never_reserves_or_starts(
    scenario: SimpleNamespace,
) -> None:
    scenario.result.all.return_value = []
    response = scenario.client.post(
        f"/processing/documents/{scenario.document.id}/process"
    )
    assert response.status_code == 400
    scenario.reserve_direct.assert_not_awaited()
    scenario.service.process_document.assert_not_awaited()


def test_single_exhausted_quota_denies_before_job(scenario: SimpleNamespace) -> None:
    scenario.reserve_direct.return_value = False
    response = scenario.client.post(
        f"/processing/documents/{scenario.document.id}/process"
    )
    assert response.status_code == 429
    scenario.reserve_direct.assert_awaited_once_with(
        user_id=scenario.user.id,
        organization_id=scenario.organization.id,
        document_count=1,
    )
    scenario.service.process_document.assert_not_awaited()


def test_single_redis_outage_denies_before_job(scenario: SimpleNamespace) -> None:
    scenario.reserve_direct.side_effect = BatchAdmissionError(
        503, "Batch admission unavailable"
    )
    response = scenario.client.post(
        f"/processing/documents/{scenario.document.id}/process"
    )
    assert response.status_code == 503
    scenario.service.process_document.assert_not_awaited()


def test_single_active_ingestion_job_denies_before_quota(
    scenario: SimpleNamespace,
) -> None:
    scenario.db.scalar.return_value = uuid4()
    response = scenario.client.post(
        f"/processing/documents/{scenario.document.id}/process"
    )
    assert response.status_code == 400
    scenario.reserve_direct.assert_not_awaited()
    scenario.service.process_document.assert_not_awaited()


def test_batch_preserves_partial_errors_and_charges_only_processable_work(
    scenario: SimpleNamespace,
) -> None:
    foreign_id, completed_id = uuid4(), uuid4()
    completed = SimpleNamespace(
        id=completed_id,
        uploaded_by_user_id=scenario.user.id,
        processing_status=ProcessingStatus.COMPLETED,
    )
    scenario.result.all.return_value = [
        scenario.document,
        completed,
    ]
    response = scenario.client.post(
        "/processing/batch",
        json={
            "document_ids": [
                str(scenario.document.id),
                str(foreign_id),
                str(completed_id),
            ]
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["successful_count"] == 1
    assert body["error_count"] == 2
    assert {error["document_id"] for error in body["errors"]} == {
        str(foreign_id),
        str(completed_id),
    }
    scenario.reserve_direct.assert_awaited_once_with(
        user_id=scenario.user.id,
        organization_id=scenario.organization.id,
        document_count=1,
    )
    scenario.service.process_document.assert_awaited_once()


def test_batch_all_active_jobs_skip_quota_and_enqueue(
    scenario: SimpleNamespace,
) -> None:
    scenario.db.scalars.return_value = SimpleNamespace(
        all=lambda: [scenario.document.id]
    )
    response = scenario.client.post(
        "/processing/batch", json={"document_ids": [str(scenario.document.id)]}
    )
    assert response.status_code == 200
    assert response.json()["successful_count"] == 0
    assert response.json()["errors"] == [
        {"document_id": str(scenario.document.id), "error": "Failed to queue document"}
    ]
    scenario.reserve_direct.assert_not_awaited()
    scenario.service.process_document.assert_not_awaited()


def test_batch_mixed_active_and_free_jobs_charges_only_free(
    scenario: SimpleNamespace,
) -> None:
    free = _authorized_documents(scenario, 1)[0]
    scenario.result.all.return_value = [scenario.document, free]
    scenario.db.scalars.return_value = SimpleNamespace(
        all=lambda: [scenario.document.id]
    )
    response = scenario.client.post(
        "/processing/batch",
        json={"document_ids": [str(scenario.document.id), str(free.id)]},
    )
    assert response.status_code == 200
    assert response.json()["successful_count"] == 1
    assert response.json()["errors"] == [
        {"document_id": str(scenario.document.id), "error": "Failed to queue document"}
    ]
    scenario.reserve_direct.assert_awaited_once_with(
        user_id=scenario.user.id,
        organization_id=scenario.organization.id,
        document_count=1,
    )
    scenario.service.process_document.assert_awaited_once()
    assert scenario.service.process_document.await_args.kwargs["document_id"] == str(
        free.id
    )


@pytest.mark.parametrize("count", [26, 50])
def test_direct_batch_accepts_26_to_50_eligible_documents(
    scenario: SimpleNamespace, count: int
) -> None:
    documents = _authorized_documents(scenario, count)
    scenario.result.all.return_value = documents
    response = scenario.client.post(
        "/processing/batch",
        json={"document_ids": [str(document.id) for document in documents]},
    )
    assert response.status_code == 200
    assert response.json()["successful_count"] == count
    scenario.reserve_direct.assert_awaited_once_with(
        user_id=scenario.user.id,
        organization_id=scenario.organization.id,
        document_count=count,
    )
    assert scenario.service.process_document.await_count == count


def test_direct_batch_accepts_100_ids_when_only_50_are_eligible(
    scenario: SimpleNamespace,
) -> None:
    documents = _authorized_documents(scenario, 50)
    scenario.result.all.return_value = documents
    request_ids = [str(document.id) for document in documents] + [
        str(uuid4()) for _ in range(50)
    ]
    response = scenario.client.post(
        "/processing/batch", json={"document_ids": request_ids}
    )
    assert response.status_code == 200
    assert response.json()["total_requested"] == 100
    assert response.json()["successful_count"] == 50
    assert response.json()["error_count"] == 50
    scenario.reserve_direct.assert_awaited_once_with(
        user_id=scenario.user.id,
        organization_id=scenario.organization.id,
        document_count=50,
    )
    assert scenario.service.process_document.await_count == 50


def test_direct_batch_rejects_51_eligible_before_reservation_or_enqueue(
    scenario: SimpleNamespace,
) -> None:
    documents = _authorized_documents(scenario, 51)
    scenario.result.all.return_value = documents
    response = scenario.client.post(
        "/processing/batch",
        json={"document_ids": [str(document.id) for document in documents]},
    )
    assert response.status_code == 429
    assert response.json()["detail"] == "Processing work limit exceeded"
    scenario.reserve_direct.assert_not_awaited()
    scenario.service.process_document.assert_not_awaited()


def test_batch_exhausted_quota_denies_all_before_first_job(
    scenario: SimpleNamespace,
) -> None:
    scenario.reserve_direct.return_value = False
    response = scenario.client.post(
        "/processing/batch", json={"document_ids": [str(scenario.document.id)]}
    )
    assert response.status_code == 429
    scenario.service.process_document.assert_not_awaited()


def test_batch_redis_outage_denies_all_before_first_job(
    scenario: SimpleNamespace,
) -> None:
    scenario.reserve_direct.side_effect = BatchAdmissionError(
        503, "Batch admission unavailable"
    )
    response = scenario.client.post(
        "/processing/batch", json={"document_ids": [str(scenario.document.id)]}
    )
    assert response.status_code == 503
    scenario.service.process_document.assert_not_awaited()


def test_batch_duplicate_ids_rejected_before_lookup_or_quota(
    scenario: SimpleNamespace,
) -> None:
    response = scenario.client.post(
        "/processing/batch",
        json={"document_ids": [str(scenario.document.id)] * 2},
    )
    assert response.status_code == 400
    scenario.db.execute.assert_not_awaited()
    scenario.reserve_direct.assert_not_awaited()


def test_batch_without_authorized_documents_does_not_debit_work(
    scenario: SimpleNamespace,
) -> None:
    scenario.result.all.return_value = []
    response = scenario.client.post(
        "/processing/batch", json={"document_ids": [str(uuid4())]}
    )
    assert response.status_code == 200
    assert response.json()["successful_count"] == 0
    scenario.reserve_direct.assert_not_awaited()
    scenario.service.process_document.assert_not_awaited()


@pytest.mark.asyncio
async def test_single_revoked_after_reservation_never_dispatches(
    scenario: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def revoked(*_args: Any, **_kwargs: Any) -> Any:
        assert scenario.reserve_direct.await_count == 1
        raise BatchAdmissionError(404, "Processing actor unavailable")

    monkeypatch.setattr(processing_mod, "lock_live_processing_actor", revoked)
    response = scenario.client.post(
        f"/processing/documents/{scenario.document.id}/process"
    )
    assert response.status_code == 404
    scenario.service.process_document.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_revoked_after_reservation_reports_unstarted_rows(
    scenario: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def revoked(*_args: Any, **_kwargs: Any) -> Any:
        assert scenario.reserve_direct.await_count == 1
        raise BatchAdmissionError(404, "Processing actor unavailable")

    monkeypatch.setattr(processing_mod, "lock_live_processing_actor", revoked)
    response = scenario.client.post(
        "/processing/batch", json={"document_ids": [str(scenario.document.id)]}
    )
    assert response.status_code == 200
    assert response.json()["successful_count"] == 0
    assert response.json()["errors"] == [
        {"document_id": str(scenario.document.id), "error": "Failed to queue document"}
    ]
    scenario.service.process_document.assert_not_awaited()


def test_batch_rechecks_actor_after_first_job_commit(
    scenario: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    second = SimpleNamespace(id=uuid4(), processing_status=ProcessingStatus.PENDING)
    scenario.result.all.return_value = [scenario.document, second]
    lock_actor = AsyncMock(
        side_effect=[
            scenario.user,
            BatchAdmissionError(404, "Processing actor unavailable"),
        ]
    )
    monkeypatch.setattr(processing_mod, "lock_live_processing_actor", lock_actor)
    response = scenario.client.post(
        "/processing/batch",
        json={"document_ids": [str(scenario.document.id), str(second.id)]},
    )
    assert response.status_code == 200
    assert response.json()["successful_count"] == 1
    assert response.json()["errors"] == [
        {"document_id": str(second.id), "error": "Failed to queue document"}
    ]
    scenario.service.process_document.assert_awaited_once()
    assert lock_actor.await_count == 2


@pytest.mark.asyncio
async def test_org_wide_retry_refuses_more_than_one_bounded_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = SimpleNamespace(id=uuid4(), has_permission=lambda _: True)
    organization = SimpleNamespace(id=uuid4())
    selected = MagicMock()
    selected.all.return_value = [(uuid4(), None, JobType.CLEANUP) for _ in range(51)]
    db = SimpleNamespace(execute=AsyncMock(return_value=selected), rollback=AsyncMock())
    reserve = AsyncMock(return_value=True)
    queue = AsyncMock(return_value=True)
    monkeypatch.setattr(
        retry_mod, "lock_live_processing_actor", AsyncMock(return_value=actor)
    )
    monkeypatch.setattr(
        processing_mod.batch_trigger_admission, "reserve_direct", reserve
    )
    with pytest.raises(HTTPException) as error:
        await cast(Any, processing_mod.retry_failed_jobs)(
            processing_mod.RetryProcessingRequest(job_ids=None, organization_wide=True),
            current_user=actor,
            organization=organization,
            processing_service=SimpleNamespace(queue_processing_job=queue),
            db=db,
        )
    assert error.value.status_code == 429
    reserve.assert_not_awaited()
    queue.assert_not_awaited()
    query = db.execute.await_args.args[0]
    assert "LIMIT" in str(query)


@pytest.mark.asyncio
async def test_explicit_retry_accepts_100_ids_with_50_eligible_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = SimpleNamespace(id=uuid4(), has_permission=lambda _: True)
    organization = SimpleNamespace(id=uuid4())
    requested_ids = [uuid4() for _ in range(100)]
    eligible_ids = requested_ids[:50]
    selection = MagicMock()
    selection.all.return_value = [
        (job_id, None, JobType.CLEANUP) for job_id in eligible_ids
    ]
    job_rows = [MagicMock() for _ in eligible_ids]
    for row in job_rows:
        row.scalar_one_or_none.return_value = MagicMock(
            can_retry=True, document_id=None, job_type=JobType.CLEANUP
        )
    db = SimpleNamespace(
        execute=AsyncMock(side_effect=[selection, *job_rows]),
        commit=AsyncMock(),
        rollback=AsyncMock(),
    )
    reserve = AsyncMock(return_value=True)
    queue = AsyncMock(return_value=True)
    monkeypatch.setattr(
        retry_mod, "lock_live_processing_actor", AsyncMock(return_value=actor)
    )
    monkeypatch.setattr(
        processing_mod.batch_trigger_admission, "reserve_direct", reserve
    )
    result = await cast(Any, processing_mod.retry_failed_jobs)(
        processing_mod.RetryProcessingRequest(
            job_ids=[str(job_id) for job_id in requested_ids]
        ),
        current_user=actor,
        organization=organization,
        processing_service=SimpleNamespace(queue_processing_job=queue),
        db=db,
    )
    assert result["retried_count"] == 50
    reserve.assert_awaited_once_with(
        user_id=actor.id, organization_id=organization.id, document_count=50
    )
    assert queue.await_count == 50


@pytest.mark.asyncio
async def test_retry_counts_only_published_jobs_after_one_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = SimpleNamespace(id=uuid4(), has_permission=lambda _: True)
    organization = SimpleNamespace(id=uuid4())
    ids = [uuid4(), uuid4()]
    selection = MagicMock()
    selection.all.return_value = [(job_id, None, JobType.CLEANUP) for job_id in ids]
    jobs = [
        MagicMock(can_retry=True, document_id=None, job_type=JobType.CLEANUP)
        for _ in ids
    ]
    rows = [MagicMock() for _ in jobs]
    for row, job in zip(rows, jobs):
        row.scalar_one_or_none.return_value = job
    db = SimpleNamespace(
        execute=AsyncMock(side_effect=[selection, *rows]),
        commit=AsyncMock(),
        rollback=AsyncMock(),
    )
    reserve = AsyncMock(return_value=True)
    queue = AsyncMock(side_effect=[True, False])
    monkeypatch.setattr(
        retry_mod, "lock_live_processing_actor", AsyncMock(return_value=actor)
    )
    monkeypatch.setattr(
        processing_mod.batch_trigger_admission, "reserve_direct", reserve
    )
    result = await cast(Any, processing_mod.retry_failed_jobs)(
        processing_mod.RetryProcessingRequest(job_ids=None, organization_wide=True),
        current_user=actor,
        organization=organization,
        processing_service=SimpleNamespace(queue_processing_job=queue),
        db=db,
    )
    assert result["retried_count"] == 1
    reserve.assert_awaited_once_with(
        user_id=actor.id, organization_id=organization.id, document_count=2
    )
    assert queue.await_count == 2


@pytest.mark.asyncio
async def test_retry_revocation_after_first_job_reports_partial_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = SimpleNamespace(id=uuid4(), has_permission=lambda _: True)
    organization = SimpleNamespace(id=uuid4())
    ids = [uuid4(), uuid4()]
    selection = MagicMock()
    selection.all.return_value = [(job_id, None, JobType.CLEANUP) for job_id in ids]
    first_job = MagicMock(can_retry=True, document_id=None, job_type=JobType.CLEANUP)
    first_row = MagicMock()
    first_row.scalar_one_or_none.return_value = first_job
    db = SimpleNamespace(
        execute=AsyncMock(side_effect=[selection, first_row]),
        commit=AsyncMock(),
        rollback=AsyncMock(),
    )
    lock_actor = AsyncMock(
        side_effect=[
            actor,
            actor,
            BatchAdmissionError(404, "Processing actor unavailable"),
        ]
    )
    queue = AsyncMock(return_value=True)
    monkeypatch.setattr(retry_mod, "lock_live_processing_actor", lock_actor)
    monkeypatch.setattr(
        processing_mod.batch_trigger_admission,
        "reserve_direct",
        AsyncMock(return_value=True),
    )
    result = await cast(Any, processing_mod.retry_failed_jobs)(
        processing_mod.RetryProcessingRequest(job_ids=None, organization_wide=True),
        current_user=actor,
        organization=organization,
        processing_service=SimpleNamespace(queue_processing_job=queue),
        db=db,
    )
    assert result["retried_count"] == 1
    assert "Retried 1" in result["message"]
    queue.assert_awaited_once_with(ids[0])


@pytest.mark.asyncio
async def test_large_text_batch_preflight_transfers_only_id_and_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even 25 large rows are not materialized before Redis admission."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Document.__table__.create)
        await connection.run_sync(ProcessingJob.__table__.create)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id, organization_id = uuid4(), uuid4()
    statements: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def record_select(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _context: Any,
        _many: Any,
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    reserve_direct = AsyncMock(return_value=False)
    monkeypatch.setattr(
        processing_mod.batch_trigger_admission, "reserve_direct", reserve_direct
    )
    service = SimpleNamespace(process_document=AsyncMock())
    try:
        async with factory() as db:
            documents = [
                Document(
                    id=uuid4(),
                    title=f"Large {index}",
                    filename=f"large-{index}.pdf",
                    file_path=f"org/large-{index}.pdf",
                    file_size_bytes=1_000_000,
                    mime_type="application/pdf",
                    document_type=DocumentType.PDF,
                    organization_id=organization_id,
                    uploaded_by_user_id=user_id,
                    processing_status=ProcessingStatus.PENDING,
                    content_text="x" * 1_000_000,
                    document_metadata={"large": "y" * 100_000},
                )
                for index in range(25)
            ]
            db.add_all(documents)
            await db.commit()
            document_ids = [str(document.id) for document in documents]
            db.expunge_all()

            with pytest.raises(HTTPException) as denied:
                await processing_mod.start_batch_processing(
                    request=processing_mod.BatchProcessingRequest(
                        document_ids=document_ids
                    ),
                    current_user=cast(
                        User,
                        SimpleNamespace(id=user_id, has_permission=lambda _: False),
                    ),
                    organization=cast(
                        Organization, SimpleNamespace(id=organization_id)
                    ),
                    processing_service=cast(ProcessingPipeline, service),
                    db=db,
                )
            assert denied.value.status_code == 429
            reserve_direct.assert_awaited_once_with(
                user_id=user_id, organization_id=organization_id, document_count=25
            )
            service.process_document.assert_not_awaited()
        assert len(statements) == 2
        selected_columns = statements[0].split("FROM documents", 1)[0]
        assert "documents.id" in selected_columns
        assert "documents.processing_status" in selected_columns
        assert "content_text" not in selected_columns
        assert "document_metadata" not in selected_columns
        active_columns = statements[1].split("FROM processing_jobs", 1)[0]
        assert "processing_jobs.document_id" in active_columns
        assert "processing_jobs.parameters" not in active_columns
    finally:
        await engine.dispose()
