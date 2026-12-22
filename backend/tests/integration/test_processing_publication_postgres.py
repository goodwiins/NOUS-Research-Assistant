"""GOO-355: real PostgreSQL publication/worker interleavings.

Set INGESTION_TEST_DATABASE_URL to a disposable PostgreSQL database, or use
the shared postgres_container fixture. Each test owns an isolated schema.
Only broker transport is mocked; reservation, worker claim and commits are real.

Verification receipt (2026-10-02; base 4e47ec0d66bf76b08a14da502049041c3cc8107c):
Before repair, worker COMPLETED/RUNNING/CANCELLED became QUEUED, duplicate
producers sent twice, and broker errors overwrote worker/new-attempt state.
Independent review also reproduced same-session MissingGreenlet on no-op
rollback; the caller-response regression pins its repair.

Mutation verification: 18 isolated processes recompiled this method's source
with one guard removed, each named regression failed for the intended defect,
then the original method was restored. Tracked source stayed byte-identical.
Source: backend/src/services/processing/processing_service.py (queue method).
Use the following exact focused command with each listed test selector after
temporarily disabling its listed guard; restore source, rerun, require PASS:
  PYTHONPATH=backend pytest -q backend/tests/integration/test_processing_publication_postgres.py::<test>
Unit selectors (U) instead use:
  PYTHONPATH=backend pytest -q backend/tests/services/processing/test_processing_service_async.py::<test>

Guard line(s) -> named selector (all 18 guard removals observed failing):
171 reservation commit -> U:test_queue_processing_job_sends_and_commits
154 fresh status -> U:test_queue_processing_job_rejects_dispatched_or_deleted
153 deleted reservation -> U:test_queue_processing_job_rejects_dispatched_or_deleted
155 existing pending task ID -> U:test_queue_processing_job_rejects_dispatched_or_deleted
144 reservation lock -> test_reservation_locks_job_before_commit
145 populate_existing -> test_cached_pending_job_is_refreshed_before_reserving
212 failure status -> test_broker_error_after_acceptance_preserves_worker_state
213 failure task ID -> test_broker_error_cannot_fail_superseding_attempt
211 failure deletion -> test_broker_error_preserves_deleted_job
192 document tenant -> test_broker_error_preserves_foreign_rows[Document]
203 job tenant -> test_broker_error_preserves_foreign_rows[ProcessingJob]
193 document deletion -> test_broker_failure_preserves_terminal_or_deleted_document
218 document active state -> test_broker_failure_preserves_terminal_or_deleted_document
242 competing attempt -> test_broker_failure_preserves_another_active_ingestion
195 document lock -> test_dispatch_failure_locks_document_and_job
205 failure job lock -> test_dispatch_failure_locks_document_and_job
157 read-only completion -> test_noop_publication_preserves_caller_response_fields[False]
215 read-only completion -> test_noop_publication_preserves_caller_response_fields[True]

GOO-1060 retry guard mutation receipt (2026-12-12): With
ORCHESTRATION_TEST_DATABASE_URL and INGESTION_TEST_DATABASE_URL set to the
disposable PostgreSQL 16 database, each guard removal below failed its exact
focused command (one failed test); byte-identical restoration passed the same
command (one passed test). The restored processing.py SHA-256 was
9efee671d06bc0f44ae926564347c4d04af1dd7f31518444754599764ecc3448.

backend/src/api/documents/processing.py:761 active-sibling preflight:
  PYTHONPATH=backend pytest -q backend/tests/integration/test_processing_publication_postgres.py::test_retry_skips_failed_ingestion_with_active_sibling_before_quota
backend/src/api/documents/processing.py:762 earlier-failed-sibling deduplication:
  PYTHONPATH=backend pytest -q backend/tests/integration/test_processing_publication_postgres.py::test_retry_two_failed_ingestion_jobs_for_one_document_reserves_one
backend/src/api/documents/processing.py:733 requested-ID scope for explicit retry:
  PYTHONPATH=backend pytest -q backend/tests/integration/test_processing_publication_postgres.py::test_retry_explicit_later_failed_job_is_not_hidden_by_unrequested_older
backend/src/api/documents/processing.py:760 processable-document preflight:
  PYTHONPATH=backend pytest -q backend/tests/integration/test_processing_publication_postgres.py::test_retry_old_failure_skips_completed_document_before_quota
backend/src/api/documents/processing.py:822 locked document-state recheck:
  PYTHONPATH=backend pytest -q backend/tests/integration/test_processing_publication_postgres.py::test_retry_rechecks_document_completion_after_reservation
backend/src/api/documents/processing.py:870 locked active-sibling recheck:
  PYTHONPATH=backend pytest -q backend/tests/integration/test_processing_publication_postgres.py::test_retry_rechecks_new_ingestion_sibling_after_reservation

GOO-1087 amendment (2026-12-17): the retry transaction moved unchanged, in
the same statement order, from processing.py into
backend/src/services/processing/job_retry_service.py. The guards above now
sit at job_retry_service.py:168 (active-sibling preflight), :169
(earlier-failed-sibling deduplication), :141 (requested-ID scope), :167
(processable-document preflight), :225 (locked document-state recheck) and
:273 (locked active-sibling recheck). The focused commands are unchanged;
retry tests patch ``lock_live_processing_actor`` on the service module.

Completion of a real broker/worker process lifecycle belongs to GOO-360;
this file proves PostgreSQL publication/claim transitions, not deployed health.
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, AsyncIterator, cast
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

from src.api.documents import processing as processing_mod
from src.api.documents.processing import cleanup_old_jobs
from src.models import Base
from src.models.document import Document, DocumentType, ProcessingStatus
from src.models.processing import JobStatus, JobType, ProcessingJob
from src.services.processing import job_retry_service as retry_mod
from src.services.processing.batch_trigger_admission import authorize_batch_documents
from src.services.processing.processing_service import ProcessingPipeline
from src.tasks.replay_guard import claim_job_for_processing

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_postgres,
    pytest.mark.asyncio,
]


@pytest.fixture
async def publication_db(request: pytest.FixtureRequest) -> AsyncIterator[Any]:
    configured = os.getenv("INGESTION_TEST_DATABASE_URL")
    url = make_url(configured or request.getfixturevalue("postgres_container")["url"])
    assert url.get_backend_name() == "postgresql"
    schema = f"test_publication_{uuid4().hex}"
    admin = create_async_engine(url.set(drivername="postgresql+asyncpg"))
    engine = create_async_engine(
        url.set(drivername="postgresql+asyncpg"),
        connect_args={"server_settings": {"search_path": schema}},
    )
    sync_engine = create_engine(
        url.set(drivername="postgresql+psycopg2"),
        connect_args={"options": f"-csearch_path={schema}"},
    )
    try:
        async with admin.begin() as connection:
            await connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        async with engine.begin() as connection:
            await connection.exec_driver_sql(
                "CREATE TABLE organizations (id UUID PRIMARY KEY)"
            )
            await connection.exec_driver_sql("CREATE TABLE users (id UUID PRIMARY KEY)")
            await connection.run_sync(
                lambda conn: Base.metadata.create_all(
                    conn, tables=[Document.__table__, ProcessingJob.__table__]
                )
            )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        org_id, doc_id, job_id = uuid4(), uuid4(), uuid4()
        async with factory() as db:
            await db.execute(
                text("INSERT INTO organizations VALUES (:id)"), {"id": org_id}
            )
            db.add(
                Document(
                    id=doc_id,
                    organization_id=org_id,
                    title="Publication fixture",
                    filename="fixture.txt",
                    file_path="/unused/fixture.txt",
                    file_size_bytes=1,
                    mime_type="text/plain",
                    document_type=DocumentType.TEXT,
                    processing_status=ProcessingStatus.PENDING,
                )
            )
            await db.flush()
            db.add(
                ProcessingJob(
                    id=job_id,
                    organization_id=org_id,
                    document_id=doc_id,
                    job_type=JobType.DOCUMENT_INGESTION,
                    status=JobStatus.PENDING,
                    total_steps=1,
                )
            )
            await db.commit()
        yield SimpleNamespace(
            factory=factory,
            sync_factory=sessionmaker(sync_engine, expire_on_commit=False),
            job_id=job_id,
            doc_id=doc_id,
        )
    finally:
        sync_engine.dispose()
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.exec_driver_sql(
                f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'
            )
        await admin.dispose()


def _pipeline(db: Any) -> ProcessingPipeline:
    pipeline = ProcessingPipeline.__new__(ProcessingPipeline)
    pipeline.db = db
    return pipeline


async def test_batch_admission_rejects_queued_ingestion_before_quota(
    publication_db: Any,
) -> None:
    """A document may remain PENDING after its ingestion job is queued."""
    async with publication_db.factory() as db:
        job = await db.get(ProcessingJob, publication_db.job_id)
        assert job is not None
        kwargs = {
            "document_ids": [publication_db.doc_id],
            "user_id": uuid4(),
            "organization_id": job.organization_id,
            "is_admin": True,
        }
        assert await authorize_batch_documents(db, **kwargs) is False
        job.status = JobStatus.FAILED
        await db.commit()
        assert await authorize_batch_documents(db, **kwargs) is True


async def test_direct_single_foreign_document_never_reserves_or_starts(
    publication_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real document query excludes another tenant before any work debit.

    Mutation proof: remove ``Document.organization_id == organization_id`` at
    backend/src/services/processing/batch_trigger_admission.py:147 and run
    ``PYTHONPATH=backend pytest -q backend/tests/integration/test_processing_publication_postgres.py::test_direct_single_foreign_document_never_reserves_or_starts``.
    The route wrongly starts the foreign document; restoring source passes.
    """
    foreign_org_id = uuid4()
    with publication_db.sync_factory() as setup:
        job = setup.get(ProcessingJob, publication_db.job_id)
        assert job is not None
        job.status = JobStatus.FAILED
        setup.execute(
            text("INSERT INTO organizations VALUES (:id)"), {"id": foreign_org_id}
        )
        setup.commit()

    reserve = AsyncMock(return_value=True)
    start = AsyncMock(
        return_value=SimpleNamespace(id=uuid4(), status=SimpleNamespace(value="queued"))
    )
    actor = SimpleNamespace(id=uuid4(), has_permission=lambda _role: True)
    monkeypatch.setattr(
        processing_mod.batch_trigger_admission, "reserve_direct", reserve
    )
    monkeypatch.setattr(
        processing_mod, "lock_live_processing_actor", AsyncMock(return_value=actor)
    )
    async with publication_db.factory() as db:
        with pytest.raises(HTTPException) as error:
            await processing_mod.start_document_processing(
                document_id=publication_db.doc_id,
                current_user=cast(Any, actor),
                organization=cast(Any, SimpleNamespace(id=foreign_org_id)),
                processing_service=cast(Any, SimpleNamespace(process_document=start)),
                db=db,
            )
    assert error.value.status_code == 400
    assert error.value.detail == "Invalid processing request"
    reserve.assert_not_awaited()
    start.assert_not_awaited()


@pytest.mark.parametrize("days", [0, -1])
async def test_cleanup_keeps_live_capability_jobs_and_prior_days_contract(
    publication_db: Any, days: int
) -> None:
    now = datetime.utcnow()
    async with publication_db.factory() as db:
        seeded = await db.get(ProcessingJob, publication_db.job_id)
        assert seeded is not None
        org_id = seeded.organization_id
        seeded.status = JobStatus.FAILED
        fresh_tagged = ProcessingJob(
            organization_id=org_id,
            document_id=publication_db.doc_id,
            job_type=JobType.DOCUMENT_INGESTION,
            status=JobStatus.FAILED,
            parameters={"trigger_batch_capability_hash": "a" * 64},
            created_at=now - timedelta(hours=1),
        )
        old_tagged = ProcessingJob(
            organization_id=org_id,
            document_id=publication_db.doc_id,
            job_type=JobType.DOCUMENT_INGESTION,
            status=JobStatus.FAILED,
            parameters={"trigger_batch_capability_hash": "b" * 64},
            created_at=now - timedelta(hours=3),
        )
        ordinary = ProcessingJob(
            organization_id=org_id,
            document_id=publication_db.doc_id,
            job_type=JobType.DOCUMENT_INGESTION,
            status=JobStatus.FAILED,
            parameters={},
            created_at=now - timedelta(hours=1),
        )
        db.add_all([fresh_tagged, old_tagged, ordinary])
        await db.commit()
        expected_deleted_ids = (seeded.id, old_tagged.id, ordinary.id)
        protected_id = fresh_tagged.id
        outcome = await cleanup_old_jobs(
            days=days,
            current_user=cast(Any, None),
            organization=cast(Any, SimpleNamespace(id=org_id)),
            db=db,
        )
        assert outcome["cleaned_count"] == 3

    async with publication_db.factory() as observer:
        for deleted_id in expected_deleted_ids:
            assert await observer.get(ProcessingJob, deleted_id) is None
        assert await observer.get(ProcessingJob, protected_id) is not None


async def test_direct_batch_reserves_only_free_org_scoped_documents(
    publication_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A queued job can coexist with PENDING; it must not spend batch quota."""
    actor = SimpleNamespace(id=uuid4(), has_permission=lambda _: True)
    reserve = AsyncMock(return_value=True)
    service = SimpleNamespace(
        process_document=AsyncMock(return_value=SimpleNamespace(id=uuid4()))
    )
    monkeypatch.setattr(
        processing_mod, "lock_live_processing_actor", AsyncMock(return_value=actor)
    )
    monkeypatch.setattr(
        processing_mod.batch_trigger_admission, "reserve_direct", reserve
    )

    async with publication_db.factory() as db:
        busy_job = await db.get(ProcessingJob, publication_db.job_id)
        assert busy_job is not None
        busy_job.status = JobStatus.QUEUED
        org_id = busy_job.organization_id
        await db.commit()
        org = SimpleNamespace(id=org_id)
        busy_request = processing_mod.BatchProcessingRequest(
            document_ids=[str(publication_db.doc_id)]
        )
        busy_response = await processing_mod.start_batch_processing(
            busy_request,
            current_user=cast(Any, actor),
            organization=cast(Any, org),
            processing_service=cast(Any, service),
            db=db,
        )
        assert busy_response["successful_count"] == 0
        assert busy_response["errors"] == [
            {
                "document_id": str(publication_db.doc_id),
                "error": "Failed to queue document",
            }
        ]
        reserve.assert_not_awaited()
        service.process_document.assert_not_awaited()

        foreign_org_id, free_id, foreign_id = uuid4(), uuid4(), uuid4()
        await db.execute(
            text("INSERT INTO organizations VALUES (:id)"), {"id": foreign_org_id}
        )
        for document_id, document_org in (
            (free_id, org_id),
            (foreign_id, foreign_org_id),
        ):
            db.add(
                Document(
                    id=document_id,
                    organization_id=document_org,
                    title="Batch candidate",
                    filename="batch.txt",
                    file_path="/unused/batch.txt",
                    file_size_bytes=1,
                    mime_type="text/plain",
                    document_type=DocumentType.TEXT,
                    processing_status=ProcessingStatus.PENDING,
                )
            )
        await db.commit()
        mixed_request = processing_mod.BatchProcessingRequest(
            document_ids=[str(publication_db.doc_id), str(free_id), str(foreign_id)]
        )
        mixed_response = await processing_mod.start_batch_processing(
            mixed_request,
            current_user=cast(Any, actor),
            organization=cast(Any, org),
            processing_service=cast(Any, service),
            db=db,
        )
        assert mixed_response["successful_count"] == 1
        assert {error["document_id"] for error in mixed_response["errors"]} == {
            str(publication_db.doc_id),
            str(foreign_id),
        }
        reserve.assert_awaited_once_with(
            user_id=actor.id, organization_id=org_id, document_count=1
        )
        service.process_document.assert_awaited_once()
        assert service.process_document.await_args.kwargs["document_id"] == str(free_id)


# Mutation proof: remove the correlated active-sibling prefilter in
# retry_failed_jobs; this test fails because reserve_direct is called once.
# Restore the source byte-for-byte and it passes against real PostgreSQL.
async def test_retry_skips_failed_ingestion_with_active_sibling_before_quota(
    publication_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retrying an old failure cannot race a newer queued ingestion."""
    actor = SimpleNamespace(id=uuid4(), has_permission=lambda _: True)
    reserve = AsyncMock(return_value=True)
    queue = AsyncMock(return_value=True)
    monkeypatch.setattr(
        retry_mod, "lock_live_processing_actor", AsyncMock(return_value=actor)
    )
    monkeypatch.setattr(
        processing_mod.batch_trigger_admission, "reserve_direct", reserve
    )
    async with publication_db.factory() as db:
        failed = await db.get(ProcessingJob, publication_db.job_id)
        assert failed is not None
        failed.status = JobStatus.FAILED
        org_id = failed.organization_id
        db.add(
            ProcessingJob(
                id=uuid4(),
                organization_id=org_id,
                document_id=publication_db.doc_id,
                job_type=JobType.DOCUMENT_INGESTION,
                status=JobStatus.QUEUED,
            )
        )
        await db.commit()
        response = await processing_mod.retry_failed_jobs(
            processing_mod.RetryProcessingRequest(job_ids=[str(failed.id)]),
            current_user=cast(Any, actor),
            organization=cast(Any, SimpleNamespace(id=org_id)),
            processing_service=cast(Any, SimpleNamespace(queue_processing_job=queue)),
            db=db,
        )
        assert response["retried_count"] == 0
        reserve.assert_not_awaited()
        queue.assert_not_awaited()
        await db.refresh(failed)
        assert failed.status == JobStatus.FAILED
        assert failed.retry_count == 0


async def test_retry_mixed_busy_and_free_ingestion_reserves_only_free(
    publication_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A busy sibling never consumes the free failed job's quota slot."""
    actor = SimpleNamespace(id=uuid4(), has_permission=lambda _: True)
    reserve = AsyncMock(return_value=True)
    queue = AsyncMock(return_value=True)
    monkeypatch.setattr(
        retry_mod, "lock_live_processing_actor", AsyncMock(return_value=actor)
    )
    monkeypatch.setattr(
        processing_mod.batch_trigger_admission, "reserve_direct", reserve
    )
    async with publication_db.factory() as db:
        busy_failed = await db.get(ProcessingJob, publication_db.job_id)
        assert busy_failed is not None
        busy_failed.status = JobStatus.FAILED
        org_id, free_doc_id, free_job_id = busy_failed.organization_id, uuid4(), uuid4()
        db.add_all(
            [
                Document(
                    id=free_doc_id,
                    organization_id=org_id,
                    title="Free retry candidate",
                    filename="free.txt",
                    file_path="/unused/free.txt",
                    file_size_bytes=1,
                    mime_type="text/plain",
                    document_type=DocumentType.TEXT,
                    processing_status=ProcessingStatus.FAILED,
                ),
                ProcessingJob(
                    id=uuid4(),
                    organization_id=org_id,
                    document_id=publication_db.doc_id,
                    job_type=JobType.DOCUMENT_INGESTION,
                    status=JobStatus.QUEUED,
                ),
                ProcessingJob(
                    id=free_job_id,
                    organization_id=org_id,
                    document_id=free_doc_id,
                    job_type=JobType.DOCUMENT_INGESTION,
                    status=JobStatus.FAILED,
                ),
            ]
        )
        await db.commit()
        response = await processing_mod.retry_failed_jobs(
            processing_mod.RetryProcessingRequest(
                job_ids=[str(busy_failed.id), str(free_job_id)]
            ),
            current_user=cast(Any, actor),
            organization=cast(Any, SimpleNamespace(id=org_id)),
            processing_service=cast(Any, SimpleNamespace(queue_processing_job=queue)),
            db=db,
        )
        assert response["retried_count"] == 1
        reserve.assert_awaited_once_with(
            user_id=actor.id, organization_id=org_id, document_count=1
        )
        queue.assert_awaited_once_with(free_job_id)
        await db.refresh(busy_failed)
        free_job = await db.get(ProcessingJob, free_job_id)
        assert busy_failed.status == JobStatus.FAILED
        assert free_job is not None and free_job.status == JobStatus.RETRYING


# Mutation proof: remove the earlier-failed-sibling filter; this test observes
# document_count=2 instead of 1. Restored code reserves one unit.
async def test_retry_two_failed_ingestion_jobs_for_one_document_reserves_one(
    publication_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first retry makes its failed sibling busy, so reserve only one."""
    actor = SimpleNamespace(id=uuid4(), has_permission=lambda _: True)
    reserve = AsyncMock(return_value=True)
    queue = AsyncMock(return_value=True)
    monkeypatch.setattr(
        retry_mod, "lock_live_processing_actor", AsyncMock(return_value=actor)
    )
    monkeypatch.setattr(
        processing_mod.batch_trigger_admission, "reserve_direct", reserve
    )
    async with publication_db.factory() as db:
        first = await db.get(ProcessingJob, publication_db.job_id)
        assert first is not None
        first.status = JobStatus.FAILED
        org_id, later_id = first.organization_id, uuid4()
        await db.commit()
        db.add(
            ProcessingJob(
                id=later_id,
                organization_id=org_id,
                document_id=publication_db.doc_id,
                job_type=JobType.DOCUMENT_INGESTION,
                status=JobStatus.FAILED,
            )
        )
        await db.commit()
        response = await processing_mod.retry_failed_jobs(
            processing_mod.RetryProcessingRequest(
                job_ids=[str(first.id), str(later_id)]
            ),
            current_user=cast(Any, actor),
            organization=cast(Any, SimpleNamespace(id=org_id)),
            processing_service=cast(Any, SimpleNamespace(queue_processing_job=queue)),
            db=db,
        )
        assert response["retried_count"] == 1
        reserve.assert_awaited_once_with(
            user_id=actor.id, organization_id=org_id, document_count=1
        )
        queue.assert_awaited_once_with(first.id)
        await db.refresh(first)
        later = await db.get(ProcessingJob, later_id)
        assert first.status == JobStatus.RETRYING
        assert later is not None and later.status == JobStatus.FAILED


# Mutation proof: remove the requested-ID scope from earlier-sibling dedup;
# the explicit later retry returns zero instead of one.
async def test_retry_explicit_later_failed_job_is_not_hidden_by_unrequested_older(
    publication_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dedup considers only the admin's requested job IDs for explicit retry."""
    actor = SimpleNamespace(id=uuid4(), has_permission=lambda _: True)
    reserve = AsyncMock(return_value=True)
    queue = AsyncMock(return_value=True)
    monkeypatch.setattr(
        retry_mod, "lock_live_processing_actor", AsyncMock(return_value=actor)
    )
    monkeypatch.setattr(
        processing_mod.batch_trigger_admission, "reserve_direct", reserve
    )
    async with publication_db.factory() as db:
        older = await db.get(ProcessingJob, publication_db.job_id)
        assert older is not None
        older.status = JobStatus.FAILED
        org_id, later_id = older.organization_id, uuid4()
        await db.commit()
        db.add(
            ProcessingJob(
                id=later_id,
                organization_id=org_id,
                document_id=publication_db.doc_id,
                job_type=JobType.DOCUMENT_INGESTION,
                status=JobStatus.FAILED,
            )
        )
        await db.commit()
        response = await processing_mod.retry_failed_jobs(
            processing_mod.RetryProcessingRequest(job_ids=[str(later_id)]),
            current_user=cast(Any, actor),
            organization=cast(Any, SimpleNamespace(id=org_id)),
            processing_service=cast(Any, SimpleNamespace(queue_processing_job=queue)),
            db=db,
        )
        assert response["retried_count"] == 1
        reserve.assert_awaited_once_with(
            user_id=actor.id, organization_id=org_id, document_count=1
        )
        queue.assert_awaited_once_with(later_id)
        await db.refresh(older)
        later = await db.get(ProcessingJob, later_id)
        assert older.status == JobStatus.FAILED
        assert later is not None and later.status == JobStatus.RETRYING


# Mutation proof: remove the retryable-document prefilter; the completed
# document consumes a reservation before this test fails.
async def test_retry_old_failure_skips_completed_document_before_quota(
    publication_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An old failed job cannot overwrite a newly completed document."""
    actor = SimpleNamespace(id=uuid4(), has_permission=lambda _: True)
    reserve = AsyncMock(return_value=True)
    queue = AsyncMock(return_value=True)
    monkeypatch.setattr(
        retry_mod, "lock_live_processing_actor", AsyncMock(return_value=actor)
    )
    monkeypatch.setattr(
        processing_mod.batch_trigger_admission, "reserve_direct", reserve
    )
    async with publication_db.factory() as db:
        failed = await db.get(ProcessingJob, publication_db.job_id)
        document = await db.get(Document, publication_db.doc_id)
        assert failed is not None and document is not None
        failed.status = JobStatus.FAILED
        document.processing_status = ProcessingStatus.COMPLETED
        org_id = failed.organization_id
        db.add(
            ProcessingJob(
                id=uuid4(),
                organization_id=org_id,
                document_id=publication_db.doc_id,
                job_type=JobType.DOCUMENT_INGESTION,
                status=JobStatus.COMPLETED,
            )
        )
        await db.commit()
        response = await processing_mod.retry_failed_jobs(
            processing_mod.RetryProcessingRequest(organization_wide=True),
            current_user=cast(Any, actor),
            organization=cast(Any, SimpleNamespace(id=org_id)),
            processing_service=cast(Any, SimpleNamespace(queue_processing_job=queue)),
            db=db,
        )
        assert response["retried_count"] == 0
        reserve.assert_not_awaited()
        queue.assert_not_awaited()
        await db.refresh(failed)
        assert failed.status == JobStatus.FAILED


# Mutation proof: remove the locked document-state recheck; this test retries
# the old failed job once after completion and fails.
async def test_retry_rechecks_document_completion_after_reservation(
    publication_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Document state can change after selection but before its row lock."""
    actor = SimpleNamespace(id=uuid4(), has_permission=lambda _: True)
    queue = AsyncMock(return_value=True)
    monkeypatch.setattr(
        retry_mod, "lock_live_processing_actor", AsyncMock(return_value=actor)
    )
    async with publication_db.factory() as db:
        failed = await db.get(ProcessingJob, publication_db.job_id)
        assert failed is not None
        failed.status = JobStatus.FAILED
        org_id = failed.organization_id
        await db.commit()

        async def complete_document(**_kwargs: Any) -> bool:
            async with publication_db.factory() as concurrent:
                document = await concurrent.get(Document, publication_db.doc_id)
                assert document is not None
                document.processing_status = ProcessingStatus.COMPLETED
                await concurrent.commit()
            return True

        reserve = AsyncMock(side_effect=complete_document)
        monkeypatch.setattr(
            processing_mod.batch_trigger_admission, "reserve_direct", reserve
        )
        response = await processing_mod.retry_failed_jobs(
            processing_mod.RetryProcessingRequest(job_ids=[str(failed.id)]),
            current_user=cast(Any, actor),
            organization=cast(Any, SimpleNamespace(id=org_id)),
            processing_service=cast(Any, SimpleNamespace(queue_processing_job=queue)),
            db=db,
        )
        assert response["retried_count"] == 0
        reserve.assert_awaited_once_with(
            user_id=actor.id, organization_id=org_id, document_count=1
        )
        queue.assert_not_awaited()
        await db.refresh(failed)
        assert failed.status == JobStatus.FAILED


# Mutation proof: bypass the locked sibling recheck in retry_failed_jobs;
# this test fails with retried_count=1. Restoring the source makes it pass.
async def test_retry_rechecks_new_ingestion_sibling_after_reservation(
    publication_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sibling appearing after selection is caught under the Document lock."""
    actor = SimpleNamespace(id=uuid4(), has_permission=lambda _: True)
    queue = AsyncMock(return_value=True)
    monkeypatch.setattr(
        retry_mod, "lock_live_processing_actor", AsyncMock(return_value=actor)
    )
    async with publication_db.factory() as db:
        failed = await db.get(ProcessingJob, publication_db.job_id)
        assert failed is not None
        failed.status = JobStatus.FAILED
        org_id = failed.organization_id
        await db.commit()

        async def add_sibling(**_kwargs: Any) -> bool:
            async with publication_db.factory() as concurrent:
                concurrent.add(
                    ProcessingJob(
                        id=uuid4(),
                        organization_id=org_id,
                        document_id=publication_db.doc_id,
                        job_type=JobType.DOCUMENT_INGESTION,
                        status=JobStatus.QUEUED,
                    )
                )
                await concurrent.commit()
            return True

        reserve = AsyncMock(side_effect=add_sibling)
        monkeypatch.setattr(
            processing_mod.batch_trigger_admission, "reserve_direct", reserve
        )
        response = await processing_mod.retry_failed_jobs(
            processing_mod.RetryProcessingRequest(job_ids=[str(failed.id)]),
            current_user=cast(Any, actor),
            organization=cast(Any, SimpleNamespace(id=org_id)),
            processing_service=cast(Any, SimpleNamespace(queue_processing_job=queue)),
            db=db,
        )
        assert response["retried_count"] == 0
        reserve.assert_awaited_once_with(
            user_id=actor.id, organization_id=org_id, document_count=1
        )
        queue.assert_not_awaited()
        await db.refresh(failed)
        assert failed.status == JobStatus.FAILED
        assert failed.retry_count == 0


async def test_trigger_batch_retry_recovers_committed_job_after_ambiguous_publish(
    publication_db: Any,
) -> None:
    """The durable cap hash survives a producer timeout without a second job.

    Mutation proof: force the previous-job return guard at
    backend/src/services/processing/processing_service.py:177 to false.
    With INGESTION_TEST_DATABASE_URL set to disposable PostgreSQL 16, run:
    PYTHONPATH=backend pytest -q backend/tests/integration/test_processing_publication_postgres.py::test_trigger_batch_retry_recovers_committed_job_after_ambiguous_publish
    The retry publishes again and fails with ``TimeoutError: broker outcome
    unknown``. Restore the source byte-for-byte; the same selector passes.
    """
    actor_id = uuid4()
    cap_hash = "a" * 64
    async with publication_db.factory() as db:
        await db.execute(text("INSERT INTO users VALUES (:id)"), {"id": actor_id})
        # The shared publication fixture starts with an unrelated active job.
        # This case needs a free document to test a new capability's publish.
        fixture_job = await db.get(ProcessingJob, publication_db.job_id)
        assert fixture_job is not None
        fixture_job.status = JobStatus.FAILED
        await db.commit()
        document = await db.get(Document, publication_db.doc_id)
        assert document is not None
        org_id = document.organization_id

    publish = AsyncMock(side_effect=TimeoutError("broker outcome unknown"))
    async with publication_db.factory() as db:
        pipeline = _pipeline(db)
        pipeline.queue_processing_job = publish
        with pytest.raises(TimeoutError, match="broker outcome unknown"):
            await pipeline.process_document(
                document_id=str(publication_db.doc_id),
                user_id=str(actor_id),
                organization_id=str(org_id),
                is_admin=True,
                trigger_batch_capability_hash=cap_hash,
            )

    # A worker may fail this committed job while the scoped capability is
    # still valid. Its row remains the durable binding for a claimed retry.
    async with publication_db.factory() as db:
        document = await db.get(Document, publication_db.doc_id)
        assert document is not None
        document.processing_status = ProcessingStatus.FAILED
        rows = (
            (
                await db.execute(
                    select(ProcessingJob).where(
                        ProcessingJob.document_id == publication_db.doc_id,
                        ProcessingJob.parameters[
                            "trigger_batch_capability_hash"
                        ].as_string()
                        == cap_hash,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1
        rows[0].status = JobStatus.FAILED
        await db.commit()

    async with publication_db.factory() as db:
        pipeline = _pipeline(db)
        pipeline.queue_processing_job = publish
        original = await pipeline.process_document(
            document_id=str(publication_db.doc_id),
            user_id=str(actor_id),
            organization_id=str(org_id),
            is_admin=True,
            trigger_batch_capability_hash=cap_hash,
        )
        assert original.parameters["trigger_batch_capability_hash"] == cap_hash
        assert original.status == JobStatus.FAILED

    async with publication_db.factory() as db:
        rows = (
            (
                await db.execute(
                    select(ProcessingJob).where(
                        ProcessingJob.document_id == publication_db.doc_id,
                        ProcessingJob.parameters[
                            "trigger_batch_capability_hash"
                        ].as_string()
                        == cap_hash,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1
        assert rows[0].id == original.id
    publish.assert_awaited_once()


async def test_distinct_capabilities_cannot_publish_two_active_jobs_for_one_document(
    publication_db: Any,
) -> None:
    """The document lock and active-job check serialize different keys.

    Mutation proof: removing the active-job query/guard at
    processing_service.py:193-212 makes this selector fail with
    ``DID NOT RAISE ValueError``. Restore source byte-for-byte and rerun:
    ``pytest -q backend/tests/integration/test_processing_publication_postgres.py::test_distinct_capabilities_cannot_publish_two_active_jobs_for_one_document``.
    """
    actor_id = uuid4()
    async with publication_db.factory() as setup:
        await setup.execute(text("INSERT INTO users VALUES (:id)"), {"id": actor_id})
        document = await setup.get(Document, publication_db.doc_id)
        assert document is not None
        organization_id = str(document.organization_id)
        fixture_job = await setup.get(ProcessingJob, publication_db.job_id)
        assert fixture_job is not None
        fixture_job.status = JobStatus.FAILED
        await setup.commit()

    first_commit_started = asyncio.Event()
    allow_first_commit = asyncio.Event()
    async with (
        publication_db.factory() as first_db,
        publication_db.factory() as second_db,
    ):
        first = _pipeline(first_db)
        second = _pipeline(second_db)
        first_publish = AsyncMock(return_value=True)
        second_publish = AsyncMock(return_value=True)
        first.queue_processing_job = first_publish
        second.queue_processing_job = second_publish
        real_commit = first_db.commit

        async def paused_commit() -> None:
            first_commit_started.set()
            await allow_first_commit.wait()
            await real_commit()

        first_db.commit = paused_commit
        kwargs = {
            "document_id": str(publication_db.doc_id),
            "user_id": str(actor_id),
            "organization_id": organization_id,
            "is_admin": True,
        }
        first_task = asyncio.create_task(
            first.process_document(**kwargs, trigger_batch_capability_hash="a" * 64)
        )
        await asyncio.wait_for(first_commit_started.wait(), timeout=5)
        second_task = asyncio.create_task(
            second.process_document(**kwargs, trigger_batch_capability_hash="b" * 64)
        )
        await asyncio.sleep(0.1)
        assert not second_task.done(), "second key bypassed the document lock"
        allow_first_commit.set()
        first_job = await asyncio.wait_for(first_task, timeout=5)
        with pytest.raises(ValueError, match="active job"):
            await asyncio.wait_for(second_task, timeout=5)

    async with publication_db.factory() as replay_db:
        replay = _pipeline(replay_db)
        replay_publish = AsyncMock(return_value=True)
        replay.queue_processing_job = replay_publish
        same_key_job = await replay.process_document(
            **kwargs, trigger_batch_capability_hash="a" * 64
        )
        rows = (
            (
                await replay_db.execute(
                    select(ProcessingJob).where(
                        ProcessingJob.document_id == publication_db.doc_id,
                        ProcessingJob.job_type == JobType.DOCUMENT_INGESTION,
                        ProcessingJob.parameters["trigger_batch_capability_hash"]
                        .as_string()
                        .in_(("a" * 64, "b" * 64)),
                    )
                )
            )
            .scalars()
            .all()
        )

    assert len(rows) == 1
    assert same_key_job.id == first_job.id
    first_publish.assert_awaited_once_with(first_job.id)
    second_publish.assert_not_awaited()
    replay_publish.assert_not_awaited()


def _worker_transition(fixture: Any, status: JobStatus, task_id: str) -> None:
    with fixture.sync_factory() as worker:
        job = worker.get(ProcessingJob, fixture.job_id)
        claim = claim_job_for_processing(worker, job, celery_task_id=task_id)
        assert claim.proceed
        document = worker.get(Document, fixture.doc_id)
        if status == JobStatus.COMPLETED:
            job.complete_job()
            document.processing_status = ProcessingStatus.COMPLETED
        elif status == JobStatus.CANCELLED:
            job.cancel_job()
            document.processing_status = ProcessingStatus.FAILED
            document.processing_error = "Cancelled"
        elif status == JobStatus.FAILED:
            job.fail_job("Worker failure")
            document.processing_status = ProcessingStatus.FAILED
        else:
            document.processing_status = ProcessingStatus.PROCESSING
        worker.commit()


@pytest.mark.parametrize(
    "status", [JobStatus.COMPLETED, JobStatus.RUNNING, JobStatus.CANCELLED]
)
async def test_publish_preserves_worker_terminal_state(
    publication_db: Any, status: JobStatus
) -> None:
    def send(_name: str, **kwargs: Any) -> SimpleNamespace:
        task_id = kwargs.get("task_id", "old-producer-task")
        _worker_transition(publication_db, status, task_id)
        return SimpleNamespace(id=task_id)

    async with publication_db.factory() as producer:
        with patch(
            "src.tasks.celery_app.celery_app.send_task", side_effect=send
        ) as broker:
            await _pipeline(producer).queue_processing_job(str(publication_db.job_id))
            with publication_db.sync_factory() as observer:
                job = observer.get(ProcessingJob, publication_db.job_id)
                assert (
                    job.status == status
                ), "Producer regressed the worker's state after publication"
                replay = claim_job_for_processing(
                    observer, job, celery_task_id=job.celery_task_id
                )
                assert (
                    not replay.proceed
                ), "Redelivery must not redo running or terminal work"
            await _pipeline(producer).queue_processing_job(str(publication_db.job_id))
    assert broker.call_count == 1


@pytest.mark.parametrize(
    "status",
    [JobStatus.RUNNING, JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED],
)
async def test_broker_error_after_acceptance_preserves_worker_state(
    publication_db: Any, status: JobStatus
) -> None:
    def accepted_then_error(_name: str, **kwargs: Any) -> None:
        _worker_transition(
            publication_db, status, kwargs.get("task_id", "accepted-task")
        )
        raise RuntimeError("Broker response lost after acceptance")

    async with publication_db.factory() as producer:
        with patch(
            "src.tasks.celery_app.celery_app.send_task", side_effect=accepted_then_error
        ):
            await _pipeline(producer).queue_processing_job(str(publication_db.job_id))
    with publication_db.sync_factory() as observer:
        job = observer.get(ProcessingJob, publication_db.job_id)
        document = observer.get(Document, publication_db.doc_id)
        assert job.status == status, "Dispatch error overwrote a worker-owned state"
        expected = {
            JobStatus.RUNNING: ProcessingStatus.PROCESSING,
            JobStatus.COMPLETED: ProcessingStatus.COMPLETED,
            JobStatus.FAILED: ProcessingStatus.FAILED,
            JobStatus.CANCELLED: ProcessingStatus.FAILED,
        }[status]
        assert document.processing_status == expected
        if status == JobStatus.FAILED:
            assert job.error_message == "Worker failure"
        assert (
            not document.processing_error or "Broker" not in document.processing_error
        )


@pytest.mark.parametrize("accepted_then_error", [False, True])
async def test_noop_publication_preserves_caller_response_fields(
    publication_db: Any, accepted_then_error: bool
) -> None:
    def send(_name: str, **kwargs: Any) -> SimpleNamespace:
        if accepted_then_error:
            _worker_transition(publication_db, JobStatus.RUNNING, kwargs["task_id"])
            raise RuntimeError("Broker response lost after acceptance")
        return SimpleNamespace(id=kwargs["task_id"])

    async with publication_db.factory() as producer:
        job = await producer.get(ProcessingJob, publication_db.job_id)
        with patch("src.tasks.celery_app.celery_app.send_task", side_effect=send):
            await _pipeline(producer).queue_processing_job(str(publication_db.job_id))
            if not accepted_then_error:
                await _pipeline(producer).queue_processing_job(
                    str(publication_db.job_id)
                )
        # HTTP response shaping reads these synchronously in the same session.
        assert job.id == publication_db.job_id
        expected = JobStatus.RUNNING if accepted_then_error else JobStatus.QUEUED
        assert job.status == expected


async def test_duplicate_producers_publish_once_with_stale_identity_map(
    publication_db: Any,
) -> None:
    async with publication_db.factory() as first, publication_db.factory() as second:
        stale = await second.get(ProcessingJob, publication_db.job_id)
        await second.commit()
        with patch("src.tasks.celery_app.celery_app.send_task") as broker:
            broker.return_value = SimpleNamespace(id="duplicate-producer-task")
            results = await asyncio.wait_for(
                asyncio.gather(
                    _pipeline(first).queue_processing_job(str(publication_db.job_id)),
                    _pipeline(second).queue_processing_job(str(publication_db.job_id)),
                    return_exceptions=True,
                ),
                timeout=10,
            )
        assert all(isinstance(r, bool) for r in results), results
        # Exactly one producer reports it dispatched; the loser no-ops.
        assert sorted(results) == [False, True]
        assert (
            broker.call_count == 1
        ), "Concurrent producers published the same attempt twice"
        await second.refresh(stale)
        assert stale.status == JobStatus.QUEUED


async def test_cached_pending_job_is_refreshed_before_reserving(
    publication_db: Any,
) -> None:
    async with publication_db.factory() as first, publication_db.factory() as second:
        stale = await second.get(ProcessingJob, publication_db.job_id)
        await second.commit()
        with patch("src.tasks.celery_app.celery_app.send_task") as broker:
            await _pipeline(first).queue_processing_job(str(publication_db.job_id))
            assert stale.status == JobStatus.PENDING
            await _pipeline(second).queue_processing_job(str(publication_db.job_id))
            assert broker.call_count == 1, "Cached PENDING bypassed the dispatch guard"


async def test_reservation_locks_job_before_commit(publication_db: Any) -> None:
    async with publication_db.factory() as producer:
        commit = producer.commit

        async def check_lock_then_commit() -> None:
            with publication_db.sync_factory() as competitor:
                with pytest.raises(OperationalError) as blocked:
                    competitor.execute(
                        select(ProcessingJob)
                        .where(ProcessingJob.id == publication_db.job_id)
                        .with_for_update(nowait=True)
                    )
                assert (
                    cast(Any, blocked.value.orig).pgcode == "55P03"
                ), "Expected PostgreSQL lock denial"
            await commit()

        with patch.object(producer, "commit", side_effect=check_lock_then_commit):
            with patch("src.tasks.celery_app.celery_app.send_task") as broker:
                await _pipeline(producer).queue_processing_job(
                    str(publication_db.job_id)
                )
                broker.assert_called_once()


async def test_broker_failure_fails_reserved_attempt_and_document(
    publication_db: Any,
) -> None:
    async with publication_db.factory() as producer:
        with patch(
            "src.tasks.celery_app.celery_app.send_task",
            side_effect=RuntimeError("Broker unavailable"),
        ):
            await _pipeline(producer).queue_processing_job(str(publication_db.job_id))
    with publication_db.sync_factory() as observer:
        job = observer.get(ProcessingJob, publication_db.job_id)
        document = observer.get(Document, publication_db.doc_id)
        assert job.status == JobStatus.FAILED
        assert job.celery_task_id, "Failure must retain the reserved attempt identifier"
        assert job.can_retry
        assert document.processing_status == ProcessingStatus.FAILED
        assert "Broker unavailable" in job.error_message


async def test_dispatch_failure_locks_document_and_job(publication_db: Any) -> None:
    async with publication_db.factory() as producer:
        commit = producer.commit
        commits = 0

        async def check_locks_then_commit() -> None:
            nonlocal commits
            commits += 1
            if commits == 2:
                for model, row_id in (
                    (Document, publication_db.doc_id),
                    (ProcessingJob, publication_db.job_id),
                ):
                    with publication_db.sync_factory() as competitor:
                        with pytest.raises(OperationalError) as blocked:
                            competitor.execute(
                                select(model)
                                .where(model.id == row_id)
                                .with_for_update(nowait=True)
                            )
                        assert cast(Any, blocked.value.orig).pgcode == "55P03"
            await commit()

        with patch.object(producer, "commit", side_effect=check_locks_then_commit):
            with patch(
                "src.tasks.celery_app.celery_app.send_task",
                side_effect=RuntimeError("Broker unavailable"),
            ):
                await _pipeline(producer).queue_processing_job(
                    str(publication_db.job_id)
                )
        assert commits == 2


async def test_broker_error_cannot_fail_superseding_attempt(
    publication_db: Any,
) -> None:
    def supersede_then_error(_name: str, **kwargs: Any) -> None:
        with publication_db.sync_factory() as retry:
            job = retry.get(ProcessingJob, publication_db.job_id)
            job.celery_task_id = "newer-attempt"
            job.queue_job("document_processing")
            retry.commit()
        raise RuntimeError("Old publication failed")

    async with publication_db.factory() as producer:
        with patch(
            "src.tasks.celery_app.celery_app.send_task",
            side_effect=supersede_then_error,
        ):
            await _pipeline(producer).queue_processing_job(str(publication_db.job_id))
    with publication_db.sync_factory() as observer:
        job = observer.get(ProcessingJob, publication_db.job_id)
        assert (
            job.status == JobStatus.QUEUED
        ), "Old producer failed the new queued attempt"
        assert job.celery_task_id == "newer-attempt"


async def test_broker_error_preserves_deleted_job(publication_db: Any) -> None:
    def delete_then_error(_name: str, **kwargs: Any) -> None:
        with publication_db.sync_factory() as session:
            session.get(ProcessingJob, publication_db.job_id).is_deleted = True
            session.get(Document, publication_db.doc_id).is_deleted = True
            session.commit()
        raise RuntimeError("Broker unavailable")

    async with publication_db.factory() as producer:
        with patch(
            "src.tasks.celery_app.celery_app.send_task", side_effect=delete_then_error
        ):
            await _pipeline(producer).queue_processing_job(str(publication_db.job_id))
    with publication_db.sync_factory() as observer:
        job = observer.get(ProcessingJob, publication_db.job_id)
        assert job.is_deleted
        assert job.status == JobStatus.QUEUED


@pytest.mark.parametrize("model", [Document, ProcessingJob])
async def test_broker_error_preserves_foreign_rows(
    publication_db: Any, model: Any
) -> None:
    def change_scope_then_error(_name: str, **kwargs: Any) -> None:
        with publication_db.sync_factory() as session:
            foreign_org = uuid4()
            session.execute(
                text("INSERT INTO organizations VALUES (:id)"), {"id": foreign_org}
            )
            row_id = (
                publication_db.doc_id if model is Document else publication_db.job_id
            )
            session.get(model, row_id).organization_id = foreign_org
            session.commit()
        raise RuntimeError("Broker unavailable")

    async with publication_db.factory() as producer:
        with patch(
            "src.tasks.celery_app.celery_app.send_task",
            side_effect=change_scope_then_error,
        ):
            await _pipeline(producer).queue_processing_job(str(publication_db.job_id))
    with publication_db.sync_factory() as observer:
        document = observer.get(Document, publication_db.doc_id)
        assert document.processing_status == ProcessingStatus.PENDING
        if model is ProcessingJob:
            assert (
                observer.get(ProcessingJob, publication_db.job_id).status
                == JobStatus.QUEUED
            )


@pytest.mark.parametrize(
    "deleted,status",
    [(False, ProcessingStatus.COMPLETED), (True, ProcessingStatus.PENDING)],
)
async def test_broker_failure_preserves_terminal_or_deleted_document(
    publication_db: Any, deleted: bool, status: ProcessingStatus
) -> None:
    def change_document_then_error(_name: str, **kwargs: Any) -> None:
        with publication_db.sync_factory() as session:
            document = session.get(Document, publication_db.doc_id)
            document.processing_status = status
            document.is_deleted = deleted
            session.commit()
        raise RuntimeError("Broker unavailable")

    async with publication_db.factory() as producer:
        with patch(
            "src.tasks.celery_app.celery_app.send_task",
            side_effect=change_document_then_error,
        ):
            await _pipeline(producer).queue_processing_job(str(publication_db.job_id))
    with publication_db.sync_factory() as observer:
        document = observer.get(Document, publication_db.doc_id)
        assert document.processing_status == status
        assert document.is_deleted == deleted
        assert document.processing_error is None


async def test_broker_failure_preserves_another_active_ingestion(
    publication_db: Any,
) -> None:
    def start_other_attempt_then_error(_name: str, **kwargs: Any) -> None:
        with publication_db.sync_factory() as session:
            current = session.get(ProcessingJob, publication_db.job_id)
            session.add(
                ProcessingJob(
                    organization_id=current.organization_id,
                    document_id=publication_db.doc_id,
                    job_type=JobType.DOCUMENT_INGESTION,
                    status=JobStatus.QUEUED,
                    celery_task_id="other-active-attempt",
                )
            )
            session.commit()
        raise RuntimeError("Broker unavailable")

    async with publication_db.factory() as producer:
        with patch(
            "src.tasks.celery_app.celery_app.send_task",
            side_effect=start_other_attempt_then_error,
        ):
            await _pipeline(producer).queue_processing_job(str(publication_db.job_id))
    with publication_db.sync_factory() as observer:
        assert (
            observer.get(ProcessingJob, publication_db.job_id).status
            == JobStatus.FAILED
        )
        assert (
            observer.get(Document, publication_db.doc_id).processing_status
            == ProcessingStatus.PENDING
        )


async def test_reservation_commit_failure_sends_nothing(publication_db: Any) -> None:
    async with publication_db.factory() as producer:
        with patch.object(
            producer, "commit", side_effect=RuntimeError("Commit failed")
        ):
            with patch("src.tasks.celery_app.celery_app.send_task") as broker:
                with pytest.raises(RuntimeError, match="Commit failed"):
                    await _pipeline(producer).queue_processing_job(
                        str(publication_db.job_id)
                    )
                broker.assert_not_called()
    with publication_db.sync_factory() as observer:
        job = observer.get(ProcessingJob, publication_db.job_id)
        assert job.status == JobStatus.PENDING
        assert job.celery_task_id is None


async def test_reserved_but_unsent_attempt_is_recovered_by_sweeper(
    publication_db: Any,
) -> None:
    async with publication_db.factory() as producer:
        with patch(
            "src.tasks.celery_app.celery_app.send_task",
            side_effect=SystemExit("Producer stopped"),
        ):
            with pytest.raises(SystemExit):
                await _pipeline(producer).queue_processing_job(
                    str(publication_db.job_id)
                )
    with publication_db.sync_factory() as observer:
        job = observer.get(ProcessingJob, publication_db.job_id)
        assert job.status == JobStatus.QUEUED
        assert job.celery_task_id
        job.updated_at = datetime.utcnow() - timedelta(hours=1)
        observer.commit()
    from src.tasks.processing_tasks import sweep_stuck_processing_jobs

    settings = SimpleNamespace(
        SWEEPERS_ENABLED=True, PROCESSING_JOB_STUCK_AFTER_SECONDS=1800
    )
    with patch("src.tasks.processing_tasks.SessionLocal", publication_db.sync_factory):
        with patch("src.core.config.get_settings", return_value=settings):
            assert sweep_stuck_processing_jobs.run() == {"swept": 1}
    with publication_db.sync_factory() as observer:
        job = observer.get(ProcessingJob, publication_db.job_id)
        assert job.status == JobStatus.FAILED
        assert job.error_type == "StuckJobSweep"
