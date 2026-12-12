"""A queued capability loses access when its org or document loses access."""

from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api.documents import processing as processing_mod
from src.core.database import get_db
from src.middleware.multi_tenancy import MultiTenancyMiddleware
from src.models.document import Document, DocumentType, ProcessingStatus
from src.models.organization import Organization
from src.models.processing import JobPriority, JobStatus, JobType, ProcessingJob
from src.models.user import User, UserRole
from src.services.processing.batch_trigger_admission import BatchCapability
from src.services.processing.processing_service import get_processing_service

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "revocation", ["inactive_org", "deleted_org", "deleted_document", "admin_demoted"]
)
async def test_capability_poll_rechecks_live_scope(
    monkeypatch: pytest.MonkeyPatch, revocation: str
) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    org_id, user_id, document_id, job_id = (uuid4() for _ in range(4))
    try:
        async with engine.begin() as connection:
            for table in (
                Organization.__table__,
                User.__table__,
                Document.__table__,
                ProcessingJob.__table__,
            ):
                await connection.run_sync(table.create)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as db:
            db.add(Organization(id=org_id, name=str(org_id), storage_limit_bytes=1024))
            await db.flush()
            await db.execute(
                text(
                    "INSERT INTO users (id, organization_id, email, password_hash, "
                    "first_name, last_name, role, is_active, login_count, "
                    "created_at, updated_at, is_deleted) VALUES "
                    "(:id, :org, :email, 'unused', 'Test', 'User', :role, 1, 0, "
                    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0)"
                ),
                {
                    "id": str(user_id),
                    "org": str(org_id),
                    "email": f"{user_id}@example.test",
                    "role": "ADMIN" if revocation == "admin_demoted" else "USER",
                },
            )
            db.add(
                Document(
                    id=document_id,
                    organization_id=org_id,
                    uploaded_by_user_id=(
                        None if revocation == "admin_demoted" else user_id
                    ),
                    title="Paper",
                    filename="paper.pdf",
                    file_path="/unused/paper.pdf",
                    file_size_bytes=100,
                    mime_type="application/pdf",
                    document_type=DocumentType.PDF,
                    processing_status=ProcessingStatus.COMPLETED,
                )
            )
            db.add(
                ProcessingJob(
                    id=job_id,
                    organization_id=org_id,
                    document_id=document_id,
                    created_by_user_id=user_id,
                    job_type=JobType.DOCUMENT_INGESTION,
                    priority=JobPriority.NORMAL,
                    status=JobStatus.COMPLETED,
                    result={"secret": "sensitive-result"},
                )
            )
            await db.commit()

        capability = BatchCapability(
            user_id=user_id,
            organization_id=org_id,
            document_ids=frozenset([document_id]),
        )
        monkeypatch.setattr(
            processing_mod.batch_trigger_admission,
            "lookup_job",
            AsyncMock(return_value=(capability, document_id)),
        )
        monkeypatch.setattr(
            processing_mod.batch_trigger_admission,
            "claim_document",
            AsyncMock(return_value=capability),
        )
        processing_service = SimpleNamespace(process_document=AsyncMock())
        app = FastAPI()
        app.include_router(processing_mod.router, prefix="/api/v1")
        app.add_middleware(MultiTenancyMiddleware)

        async def session_dependency() -> AsyncIterator[AsyncSession]:
            async with factory() as db:
                yield db

        app.dependency_overrides[get_db] = session_dependency
        app.dependency_overrides[get_processing_service] = lambda: processing_service
        headers = {"X-Trigger-Batch-Capability": "c" * 43}
        poll_path = f"/api/v1/processing/trigger-batch/jobs/{job_id}"
        start_path = f"/api/v1/processing/trigger-batch/documents/{document_id}/process"
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            active = await client.get(poll_path, headers=headers)
            assert active.status_code == 200
            assert active.json()["result"] == {"secret": "sensitive-result"}

            async with factory() as db:
                if revocation == "inactive_org":
                    statement = update(Organization).values(is_active=False)
                elif revocation == "deleted_org":
                    statement = update(Organization).values(is_deleted=True)
                elif revocation == "deleted_document":
                    statement = update(Document).values(is_deleted=True)
                else:
                    statement = update(User).values(role=UserRole.USER)
                await db.execute(statement)
                await db.commit()

            denied = await client.get(poll_path, headers=headers)
            assert denied.status_code == 404
            assert "sensitive-result" not in denied.text
            if revocation in ("inactive_org", "deleted_org"):
                assert (
                    await client.post(start_path, headers=headers)
                ).status_code == 404
                processing_service.process_document.assert_not_awaited()
    finally:
        await engine.dispose()
