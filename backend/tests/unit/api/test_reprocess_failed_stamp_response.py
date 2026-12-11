"""GOO-463: a failed task-id stamp must not break the reprocess responses.

``reprocess_document`` and ``reprocess_file`` commit the job, publish its task,
then stamp the dispatched task id (best effort) and build their response from
the ``document`` they loaded. The stamp runs on its own session, so a stamp
that fails after its transaction began must not expire that ``document``:
reading it would be an implicit async lazy load and turn an already committed
and published job into an HTTP 500 (documents) or 400 (files).
"""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import event, func, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.models.document import Document, DocumentType, ProcessingStatus
from src.models.processing import JobStatus, ProcessingJob
from src.services.processing.batch_trigger_admission import batch_trigger_admission

pytestmark = pytest.mark.unit

ORG_ID = uuid.uuid4()
USER_ID = uuid.uuid4()


@pytest.fixture(autouse=True)
def stub_live_actor(monkeypatch: pytest.MonkeyPatch) -> None:
    """The SQLite stamp fixture omits identity tables; PG races test the guard."""
    from src.api.documents import documents as documents_mod
    from src.api.documents import files as files_mod

    async def live_actor(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(id=USER_ID, has_permission=lambda _: False)

    monkeypatch.setattr(documents_mod, "lock_live_processing_actor", live_actor)
    monkeypatch.setattr(files_mod, "lock_live_processing_actor", live_actor)


@pytest_asyncio.fixture
async def db(tmp_path: Path) -> AsyncIterator[AsyncSession]:
    # File-backed so the stamp's own session (a second connection) sees the
    # same database as the producer's session.
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'reprocess.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Document.__table__.create)
        await conn.run_sync(ProcessingJob.__table__.create)
        # Fail the stamp's UPDATE inside the database, after its transaction
        # began. The endpoints only INSERT the job, so nothing else trips it.
        await conn.execute(
            text(
                "CREATE TRIGGER fail_stamp BEFORE UPDATE ON processing_jobs "
                "BEGIN SELECT RAISE(ABORT, 'stamp failed'); END"
            )
        )
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


async def _seed_document(db: AsyncSession) -> Document:
    document = Document(
        id=uuid.uuid4(),
        title="Paper",
        filename="paper.pdf",
        file_path="org/paper.pdf",
        file_size_bytes=10,
        mime_type="application/pdf",
        document_type=DocumentType.PDF,
        organization_id=ORG_ID,
        processing_status=ProcessingStatus.FAILED,
    )
    db.add(document)
    await db.commit()
    return document


async def _call(
    endpoint: Any, db: AsyncSession, document: Document, **kwargs: Any
) -> Any:
    """Run ``endpoint`` with the document lock and the broker stubbed."""

    async def lock_document(*_args: Any, **_kwargs: Any) -> Document:
        return document

    with (
        patch(
            "src.services.documents.file_service.FileService."
            "lock_document_for_reprocessing",
            side_effect=lock_document,
        ),
        patch(
            "src.tasks.processing_tasks.process_document_ingestion.delay",
            return_value=MagicMock(id="published-task-id"),
        ) as delay,
        patch.object(
            batch_trigger_admission, "reserve_direct", new_callable=AsyncMock
        ) as reserve,
    ):
        reserve.return_value = True
        response = await endpoint(
            current_user=SimpleNamespace(id=USER_ID),
            organization=SimpleNamespace(id=ORG_ID),
            db=db,
            **kwargs,
        )
    delay.assert_called_once()
    reserve.assert_awaited_once_with(
        user_id=USER_ID, organization_id=ORG_ID, document_count=1
    )
    return response


async def _only_job(db: AsyncSession) -> ProcessingJob:
    job: ProcessingJob = (await db.execute(select(ProcessingJob))).scalar_one()
    return job


async def test_reprocess_document_responds_when_the_stamp_fails(
    db: AsyncSession,
) -> None:
    from src.api.documents.documents import reprocess_document

    document = await _seed_document(db)

    response = await _call(
        reprocess_document,
        db,
        document,
        document_id=str(document.id),
        force_reprocess=False,
    )

    job = await _only_job(db)
    assert response == {
        "message": "Document queued for reprocessing",
        "document_id": str(document.id),
        "processing_status": "pending",
        "job_id": str(job.id),
    }
    # The stamp did fail: the committed, published job keeps a NULL task id.
    assert job.status is JobStatus.PENDING
    assert job.celery_task_id is None


async def test_reprocess_file_responds_when_the_stamp_fails(db: AsyncSession) -> None:
    from src.api.documents.files import reprocess_file

    document = await _seed_document(db)

    response = await _call(reprocess_file, db, document, file_id=document.id)

    job = await _only_job(db)
    assert response == {
        "message": "File queued for reprocessing",
        "processing_status": "pending",
        "job_id": str(job.id),
    }
    assert job.status is JobStatus.PENDING
    assert job.celery_task_id is None


@pytest.mark.parametrize("route", ["document", "file"])
async def test_reprocess_repeat_cannot_start_after_shared_budget_exhaustion(
    db: AsyncSession, route: str
) -> None:
    from src.api.documents.documents import reprocess_document
    from src.api.documents.files import reprocess_file

    document = await _seed_document(db)
    endpoint = reprocess_document if route == "document" else reprocess_file
    kwargs = (
        {"document_id": str(document.id), "force_reprocess": True}
        if route == "document"
        else {"file_id": document.id}
    )
    await _call(endpoint, db, document, **kwargs)

    async def lock_document(*_args: Any, **_kwargs: Any) -> Document:
        return document

    with (
        patch(
            "src.services.documents.file_service.FileService."
            "lock_document_for_reprocessing",
            side_effect=lock_document,
        ),
        patch.object(
            batch_trigger_admission, "reserve_direct", new_callable=AsyncMock
        ) as reserve,
        patch("src.tasks.processing_tasks.process_document_ingestion.delay") as delay,
    ):
        reserve.return_value = False
        with pytest.raises(HTTPException) as denied:
            await endpoint(
                current_user=SimpleNamespace(id=USER_ID),
                organization=SimpleNamespace(id=ORG_ID),
                db=db,
                **kwargs,
            )
    assert denied.value.status_code == 429
    reserve.assert_awaited_once()
    delay.assert_not_called()
    assert (await db.scalar(select(func.count()).select_from(ProcessingJob))) == 1


async def test_completed_document_without_force_never_spends_budget(
    db: AsyncSession,
) -> None:
    from src.api.documents.documents import reprocess_document

    document = await _seed_document(db)
    document.processing_status = ProcessingStatus.COMPLETED

    async def lock_document(*_args: Any, **_kwargs: Any) -> Document:
        return document

    with (
        patch(
            "src.services.documents.file_service.FileService."
            "lock_document_for_reprocessing",
            side_effect=lock_document,
        ),
        patch.object(
            batch_trigger_admission, "reserve_direct", new_callable=AsyncMock
        ) as reserve,
    ):
        response = await reprocess_document(
            document_id=str(document.id),
            force_reprocess=False,
            current_user=SimpleNamespace(id=USER_ID),
            organization=SimpleNamespace(id=ORG_ID),
            db=db,
        )
    assert response["processing_status"] == "completed"
    reserve.assert_not_awaited()
    assert (await db.scalar(select(func.count()).select_from(ProcessingJob))) == 0


@pytest.mark.parametrize("route", ["document", "file"])
async def test_inaccessible_reprocess_document_never_spends_budget(
    db: AsyncSession, route: str
) -> None:
    from src.api.documents.documents import reprocess_document
    from src.api.documents.files import reprocess_file

    async def deny_lock(*_args: Any, **_kwargs: Any) -> Document:
        raise HTTPException(status_code=404, detail="Document not found")

    endpoint = reprocess_document if route == "document" else reprocess_file
    kwargs = (
        {"document_id": str(uuid.uuid4()), "force_reprocess": True}
        if route == "document"
        else {"file_id": uuid.uuid4()}
    )
    with (
        patch(
            "src.services.documents.file_service.FileService."
            "lock_document_for_reprocessing",
            side_effect=deny_lock,
        ),
        patch.object(
            batch_trigger_admission, "reserve_direct", new_callable=AsyncMock
        ) as reserve,
    ):
        with pytest.raises(HTTPException) as denied:
            await endpoint(
                current_user=SimpleNamespace(id=USER_ID),
                organization=SimpleNamespace(id=ORG_ID),
                db=db,
                **kwargs,
            )
    assert denied.value.status_code == 404
    reserve.assert_not_awaited()


async def test_large_completed_reprocess_noop_loads_only_small_columns(
    db: AsyncSession,
) -> None:
    """The row lock must not fetch a megabyte of text for a no-op request."""
    from src.api.documents.documents import reprocess_document
    from src.services.documents.file_service import FileService

    document = await _seed_document(db)
    document.processing_status = ProcessingStatus.COMPLETED
    document.uploaded_by_user_id = USER_ID
    document.content_text = "x" * 1_000_000
    document.document_metadata = {"large": "y" * 100_000}
    await db.commit()
    document_id = document.id
    db.expunge_all()

    statements: list[str] = []
    engine = db.bind
    assert engine is not None

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def record_select(_conn, _cursor, statement, _params, _context, _many) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    original_lock = FileService.lock_document_for_reprocessing
    loaded_documents: list[Document] = []

    async def capture_lock(self, *args, **kwargs) -> Document:
        loaded = await original_lock(self, *args, **kwargs)
        loaded_documents.append(loaded)
        return loaded

    with (
        patch.object(FileService, "lock_document_for_reprocessing", capture_lock),
        patch.object(
            batch_trigger_admission, "reserve_direct", new_callable=AsyncMock
        ) as reserve,
    ):
        response = await reprocess_document(
            document_id=str(document_id),
            force_reprocess=False,
            current_user=SimpleNamespace(id=USER_ID, has_permission=lambda _: False),
            organization=SimpleNamespace(id=ORG_ID),
            db=db,
        )
    assert response["processing_status"] == "completed"
    reserve.assert_not_awaited()
    document_selects = [
        statement for statement in statements if "FROM documents" in statement
    ]
    assert len(document_selects) == 1
    selected_columns = document_selects[0].split("FROM documents", 1)[0]
    assert "documents.processing_status" in selected_columns
    assert "content_text" not in selected_columns
    assert "document_metadata" not in selected_columns
    loaded_document = loaded_documents[0]
    assert {"content_text", "document_metadata"}.issubset(
        inspect(loaded_document).unloaded
    )


@pytest.mark.parametrize("route", ["document", "file"])
async def test_large_reprocess_job_starts_without_loading_text(
    db: AsyncSession, route: str
) -> None:
    from src.api.documents.documents import reprocess_document
    from src.api.documents.files import reprocess_file

    document = await _seed_document(db)
    document.uploaded_by_user_id = USER_ID
    document.content_text = "x" * 1_000_000
    document.document_metadata = {"large": "y" * 100_000}
    await db.commit()
    document_id = document.id
    db.expunge_all()

    statements: list[str] = []
    engine = db.bind
    assert engine is not None

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def record_select(_conn, _cursor, statement, _params, _context, _many) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    endpoint = reprocess_document if route == "document" else reprocess_file
    kwargs = (
        {"document_id": str(document_id), "force_reprocess": True}
        if route == "document"
        else {"file_id": document_id}
    )
    with (
        patch.object(
            batch_trigger_admission, "reserve_direct", new_callable=AsyncMock
        ) as reserve,
        patch(
            "src.tasks.processing_tasks.process_document_ingestion.delay",
            return_value=MagicMock(id="published-task-id"),
        ) as delay,
    ):
        reserve.return_value = True
        response = await endpoint(
            current_user=SimpleNamespace(id=USER_ID, has_permission=lambda _: False),
            organization=SimpleNamespace(id=ORG_ID),
            db=db,
            **kwargs,
        )
    assert response["job_id"]
    reserve.assert_awaited_once()
    delay.assert_called_once()
    document_selects = [
        statement for statement in statements if "FROM documents" in statement
    ]
    assert len(document_selects) == 1
    selected_columns = document_selects[0].split("FROM documents", 1)[0]
    assert "documents.file_path" in selected_columns
    assert "content_text" not in selected_columns
    assert "document_metadata" not in selected_columns
