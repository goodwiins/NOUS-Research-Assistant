"""GOO-1060: direct processing must reserve work before creating jobs."""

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
from src.models.document import Document, DocumentType, ProcessingStatus
from src.models.organization import Organization
from src.models.user import User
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
    db = SimpleNamespace(execute=AsyncMock(return_value=result))
    job = SimpleNamespace(id=uuid4(), status=SimpleNamespace(value="queued"))
    service = SimpleNamespace(process_document=AsyncMock(return_value=job))
    reserve_direct = AsyncMock(return_value=True)
    monkeypatch.setattr(
        processing_mod.batch_trigger_admission, "reserve_direct", reserve_direct
    )
    app = FastAPI()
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
async def test_large_text_batch_preflight_transfers_only_id_and_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even 25 large rows are not materialized before Redis admission."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Document.__table__.create)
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
        assert len(statements) == 1
        selected_columns = statements[0].split("FROM documents", 1)[0]
        assert "documents.id" in selected_columns
        assert "documents.processing_status" in selected_columns
        assert "content_text" not in selected_columns
        assert "document_metadata" not in selected_columns
    finally:
        await engine.dispose()
