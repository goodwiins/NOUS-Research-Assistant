"""Real PostgreSQL lock proof for capability-backed document starts.

Run with ORCHESTRATION_TEST_DATABASE_URL pointing to a disposable database.
"""

import asyncio
import os
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.api.documents.processing import (
    RetryProcessingRequest,
    _load_trigger_batch_user,
    retry_failed_jobs,
)
from src.models.document import Document, DocumentType, ProcessingStatus
from src.models.organization import Organization
from src.models.processing import JobStatus, JobType, ProcessingJob
from src.models.user import User, UserRole
from src.services.processing.batch_trigger_admission import lock_live_processing_actor
from src.services.processing.processing_service import ProcessingPipeline

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_postgres,
    pytest.mark.asyncio,
]


def _fixture_encryption() -> Any:
    from src.core import encryption

    try:
        return encryption.get_field_encryption()
    except encryption.EncryptionError:
        manager = object.__new__(encryption.KeyManager)
        manager.master_key_env_var = "TRIGGER_BATCH_TEST_ONLY"
        manager._keys = {}
        manager._master_key = b"\x00" * 32
        manager.generate_key(encryption.EncryptionKeyType.DATA)
        aes = encryption.AESEncryption(manager)
        field = encryption.FieldEncryption(aes)
        encryption._key_manager = manager
        encryption._aes_encryption = aes
        encryption._field_encryption = field
        return field


@pytest.mark.parametrize("revocation", ["demotion", "suspension"])
@pytest.mark.parametrize("start_kind", ["trigger", "direct"])
async def test_actor_and_org_state_stays_locked_until_job_create_commit(
    revocation: str,
    start_kind: str,
) -> None:
    """Keep actor and organization state stable until the job commit.

    Trigger mutation proof: remove ``with_for_update`` at
    backend/src/api/documents/processing.py:217, then run
    ``PYTHONPATH=backend pytest -q backend/tests/integration/test_trigger_batch_start_postgres.py::test_actor_and_org_state_stays_locked_until_job_create_commit -k 'not direct'``.
    Both trigger cases fail with ``revocation passed the job-create lock``;
    restoring the source byte-for-byte passes both.

    Direct-start proof: remove ``with_for_update`` from
    backend/src/services/processing/batch_trigger_admission.py:114, then run
    ``PYTHONPATH=backend pytest -q backend/tests/integration/test_trigger_batch_start_postgres.py::test_actor_and_org_state_stays_locked_until_job_create_commit -k direct``.
    Both direct cases fail with ``revocation passed the job-create lock``;
    restoring the source byte-for-byte passes both.
    """
    dsn = os.getenv("ORCHESTRATION_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("ORCHESTRATION_TEST_DATABASE_URL is not configured")
    assert dsn is not None
    field = _fixture_encryption()
    async_url = dsn.replace("postgresql://", "postgresql+asyncpg://", 1)
    admin = create_async_engine(async_url)
    schema = "trigger_batch_" + uuid4().hex
    engine = None
    try:
        async with admin.begin() as connection:
            await connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        engine = create_async_engine(
            async_url, connect_args={"server_settings": {"search_path": schema}}
        )
        async with engine.begin() as connection:
            for model in (Organization, User, Document, ProcessingJob):
                await connection.run_sync(cast(Any, model).__table__.create)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        org_id, user_id, doc_id = uuid4(), uuid4(), uuid4()
        async with factory() as db:
            db.add(Organization(id=org_id, name="Batch", storage_limit_bytes=1000000))
            await db.flush()
            await db.execute(
                text("""INSERT INTO users
                    (id,email,password_hash,first_name,last_name,role,is_active,
                     login_count,organization_id,created_at,updated_at,is_deleted)
                    VALUES (:id,:email,'x',:first,:last,'ADMIN',true,0,:org,
                            now(),now(),false)"""),
                {
                    "id": user_id,
                    "email": f"{user_id}@example.test",
                    "first": field.encrypt_field("Batch", "first_name"),
                    "last": field.encrypt_field("Admin", "last_name"),
                    "org": org_id,
                },
            )
            db.add(
                Document(
                    id=doc_id,
                    organization_id=org_id,
                    title="Batch source",
                    filename="batch.txt",
                    file_path="/unused/batch.txt",
                    file_size_bytes=8,
                    mime_type="text/plain",
                    document_type=DocumentType.TEXT,
                    processing_status=ProcessingStatus.PENDING,
                )
            )
            await db.commit()

        commit_reached = asyncio.Event()
        allow_commit = asyncio.Event()
        async with factory() as creator:
            actor = (
                await _load_trigger_batch_user(creator, user_id, org_id)
                if start_kind == "trigger"
                else await lock_live_processing_actor(
                    creator, user_id=user_id, organization_id=org_id
                )
            )
            assert actor.has_permission(UserRole.ADMIN)
            real_commit = creator.commit

            async def paused_commit() -> None:
                commit_reached.set()
                await allow_commit.wait()
                await real_commit()

            setattr(creator, "commit", paused_commit)
            pipeline = ProcessingPipeline.__new__(ProcessingPipeline)
            pipeline.db = creator
            publish = AsyncMock(return_value=True)
            setattr(pipeline, "queue_processing_job", publish)
            created = asyncio.create_task(
                pipeline.process_document(
                    document_id=str(doc_id),
                    user_id=str(actor.id),
                    organization_id=str(org_id),
                    is_admin=actor.has_permission(UserRole.ADMIN),
                    trigger_batch_capability_hash=(
                        "a" * 64 if start_kind == "trigger" else None
                    ),
                )
            )
            await asyncio.wait_for(commit_reached.wait(), timeout=5)

            async def revoke() -> None:
                async with factory() as writer:
                    if revocation == "demotion":
                        await writer.execute(
                            text("UPDATE users SET role='USER' WHERE id=:id"),
                            {"id": user_id},
                        )
                    else:
                        await writer.execute(
                            text(
                                "UPDATE organizations SET is_active=false WHERE id=:id"
                            ),
                            {"id": org_id},
                        )
                    await writer.commit()

            revoker = asyncio.create_task(revoke())
            await asyncio.sleep(0.1)
            assert not revoker.done(), "revocation passed the job-create lock"
            allow_commit.set()
            job = await created
            await asyncio.wait_for(revoker, timeout=5)
            assert job.document_id == doc_id
            publish.assert_awaited_once()
    finally:
        if engine is not None:
            await engine.dispose()
        async with admin.begin() as connection:
            await connection.exec_driver_sql(
                f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'
            )
        await admin.dispose()


@pytest.mark.parametrize(
    "job_type", [JobType.DOCUMENT_INGESTION, JobType.TEXT_EXTRACTION]
)
async def test_concurrent_admin_retry_claims_one_failed_job_once(
    job_type: JobType,
) -> None:
    """A second retry must refresh the failed job after the first row lock.

    The non-ingestion case has no Document lock, so it isolates the per-job
    FOR UPDATE. Without it, both requests can read FAILED before the first
    commit and publish the same job twice after the second stale write.

    Mutation proof: remove ``with_for_update(of=ProcessingJob)`` at
    backend/src/api/documents/processing.py:836 and run
    ``PYTHONPATH=backend pytest -q backend/tests/integration/test_trigger_batch_start_postgres.py::test_concurrent_admin_retry_claims_one_failed_job_once -k TEXT_EXTRACTION``.
    The selected case fails with ``second retry passed the job row lock``;
    byte-identical source restoration passes. GOO-1087 (2026-12-17): that
    lock now sits at backend/src/services/processing/job_retry_service.py:239.
    """
    dsn = os.getenv("ORCHESTRATION_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("ORCHESTRATION_TEST_DATABASE_URL is not configured")
    assert dsn is not None
    field = _fixture_encryption()
    async_url = dsn.replace("postgresql://", "postgresql+asyncpg://", 1)
    admin = create_async_engine(async_url)
    schema = "processing_retry_" + uuid4().hex
    engine = None
    try:
        async with admin.begin() as connection:
            await connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        engine = create_async_engine(
            async_url, connect_args={"server_settings": {"search_path": schema}}
        )
        async with engine.begin() as connection:
            for model in (Organization, User, Document, ProcessingJob):
                await connection.run_sync(cast(Any, model).__table__.create)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        org_id, user_id, doc_id, job_id = (uuid4() for _ in range(4))
        async with factory() as db:
            db.add(Organization(id=org_id, name="Retry", storage_limit_bytes=1000000))
            await db.flush()
            await db.execute(
                text("""INSERT INTO users
                    (id,email,password_hash,first_name,last_name,role,is_active,
                     login_count,organization_id,created_at,updated_at,is_deleted)
                    VALUES (:id,:email,'x',:first,:last,'ADMIN',true,0,:org,
                            now(),now(),false)"""),
                {
                    "id": user_id,
                    "email": f"{user_id}@example.test",
                    "first": field.encrypt_field("Retry", "first_name"),
                    "last": field.encrypt_field("Admin", "last_name"),
                    "org": org_id,
                },
            )
            db.add(
                Document(
                    id=doc_id,
                    organization_id=org_id,
                    title="Retry document",
                    filename="retry.txt",
                    file_path="/unused/retry.txt",
                    file_size_bytes=1,
                    mime_type="text/plain",
                    document_type=DocumentType.TEXT,
                    processing_status=ProcessingStatus.FAILED,
                )
            )
            await db.flush()
            db.add(
                ProcessingJob(
                    id=job_id,
                    organization_id=org_id,
                    document_id=doc_id,
                    job_type=job_type,
                    status=JobStatus.FAILED,
                    retry_count=0,
                    max_retries=3,
                )
            )
            await db.commit()

        commit_reached = asyncio.Event()
        allow_commit = asyncio.Event()
        queue = AsyncMock(return_value=True)
        request = RetryProcessingRequest(job_ids=[str(job_id)])
        user = SimpleNamespace(id=user_id)
        org = SimpleNamespace(id=org_id)

        async with factory() as first_db, factory() as second_db:
            real_commit = first_db.commit

            async def pause_first_commit() -> None:
                commit_reached.set()
                await allow_commit.wait()
                await real_commit()

            setattr(first_db, "commit", pause_first_commit)

            async def invoke(db: Any) -> dict[str, Any]:
                return cast(
                    dict[str, Any],
                    await retry_failed_jobs(
                        request,
                        current_user=cast(Any, user),
                        organization=cast(Any, org),
                        processing_service=cast(
                            Any, SimpleNamespace(queue_processing_job=queue)
                        ),
                        db=db,
                    ),
                )

            with patch(
                "src.api.documents.processing.batch_trigger_admission.reserve_direct",
                new=AsyncMock(return_value=True),
            ):
                first = asyncio.create_task(invoke(first_db))
                second: asyncio.Task[dict[str, Any]] | None = None
                try:
                    await asyncio.wait_for(commit_reached.wait(), timeout=5)
                    second = asyncio.create_task(invoke(second_db))
                    await asyncio.sleep(0.1)
                    assert not second.done(), "second retry passed the job row lock"
                finally:
                    allow_commit.set()
                    pending = [first] + ([second] if second is not None else [])
                    await asyncio.wait_for(
                        asyncio.gather(*pending, return_exceptions=True), timeout=5
                    )
                assert second is not None
                first_result, second_result = first.result(), second.result()

        assert first_result["retried_count"] == 1
        assert second_result["retried_count"] == 0
        queue.assert_awaited_once_with(job_id)
        async with factory() as db:
            job = (await db.execute(select(ProcessingJob))).scalar_one()
            assert job.status is JobStatus.RETRYING
            assert job.retry_count == 1
    finally:
        if engine is not None:
            await engine.dispose()
        async with admin.begin() as connection:
            await connection.exec_driver_sql(
                f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'
            )
        await admin.dispose()
