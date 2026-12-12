"""GOO-1056: PostgreSQL admission, pair dedupe, relay and crash recovery.

Uses a disposable schema on an explicitly supplied PostgreSQL server. The
migration itself creates the run/pair tables in that schema.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from src.api.research import extraction_matrix as matrix_api
from src.api.research import projects as projects_api
from src.core.config import settings
from src.models.collection import CollectionDocument
from src.models.document import Document, DocumentType, ProcessingStatus
from src.models.extraction_matrix import (
    ExtractionMatrix,
    MatrixExtractionPair,
    MatrixExtractionRun,
)
from src.models.organization import Organization
from src.models.user import User
from src.services.research import extraction_matrix_service as matrix_service
from src.services.research import matrix_extraction_admission as admission
from src.services.research.extraction_forms_service import document_pins
from src.services.research.extraction_matrix_service import ExtractionMatrixService
from src.shared.scispace_schemas import CreateMatrixRequest
from src.tasks import research_tasks

pytestmark = [pytest.mark.integration, pytest.mark.requires_postgres]


@pytest_asyncio.fixture
async def sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    configured = os.getenv(
        "MATRIX_EXTRACTION_ADMISSION_TEST_DATABASE_URL"
    ) or os.getenv("RESEARCH_DECISION_DATABASE_URL")
    if not configured:
        pytest.skip(
            "MATRIX_EXTRACTION_ADMISSION_TEST_DATABASE_URL or "
            "RESEARCH_DECISION_DATABASE_URL is required"
        )
    url = make_url(configured).set(drivername="postgresql+asyncpg")
    schema = f"matrix_admission_{uuid4().hex}"
    admin = create_async_engine(url, poolclass=NullPool)
    async with admin.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        url,
        connect_args={"server_settings": {"search_path": schema}},
        poolclass=NullPool,
    )
    try:
        async with engine.begin() as connection:
            for ddl in (
                "CREATE TABLE organizations (id uuid PRIMARY KEY, is_deleted boolean NOT NULL DEFAULT false)",
                "CREATE TABLE users (id uuid PRIMARY KEY, organization_id uuid NOT NULL)",
                "CREATE TABLE workspaces (id uuid PRIMARY KEY, owner_id uuid NOT NULL, organization_id uuid, is_deleted boolean NOT NULL DEFAULT false)",
                "CREATE TABLE collections (id uuid PRIMARY KEY, workspace_id uuid NOT NULL, is_deleted boolean NOT NULL DEFAULT false)",
                "CREATE TABLE extraction_matrices (id uuid PRIMARY KEY, project_id uuid NOT NULL, name varchar(255) NOT NULL, columns jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(), is_deleted boolean NOT NULL DEFAULT false, deleted_at timestamptz)",
                "CREATE TABLE extraction_form_versions (id uuid PRIMARY KEY, matrix_id uuid NOT NULL, fields jsonb NOT NULL, version_no integer NOT NULL DEFAULT 1, provenance varchar(24) NOT NULL DEFAULT 'authored', protocol_version_id uuid, content_hash varchar(64) NOT NULL DEFAULT '', created_by_id uuid, created_at timestamptz NOT NULL DEFAULT now())",
                "CREATE TABLE research_decision_streams (id uuid PRIMARY KEY, aggregate_type varchar(64) NOT NULL, aggregate_id uuid NOT NULL)",
                "CREATE TABLE research_decision_events (id uuid PRIMARY KEY, stream_id uuid NOT NULL, idempotency_key varchar(255) NOT NULL)",
            ):
                await connection.execute(text(ddl))
            await connection.run_sync(lambda sync: Document.__table__.create(sync))
            await connection.run_sync(
                lambda sync: CollectionDocument.__table__.create(sync)
            )
            await connection.run_sync(_run_migration)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


def _run_migration(connection: Connection) -> None:
    path = (
        Path(__file__).resolve().parents[2]
        / "alembic/versions/mx01_matrix_extraction_ledger.py"
    )
    spec = importlib.util.spec_from_file_location(
        "matrix_extraction_ledger_migration", path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(connection)):
        module.upgrade()


async def _seed(
    sessions: async_sessionmaker[AsyncSession],
    *,
    document_count: int = 1,
    link_documents: bool = True,
) -> tuple[UUID, UUID, UUID, list[UUID]]:
    org, owner, workspace, project = uuid4(), uuid4(), uuid4(), uuid4()
    documents = [uuid4() for _ in range(document_count)]
    async with sessions.begin() as db:
        await db.execute(
            text("INSERT INTO organizations (id) VALUES (:id)"), {"id": org}
        )
        await db.execute(
            text("INSERT INTO users (id,organization_id) VALUES (:id,:org)"),
            {"id": owner, "org": org},
        )
        await db.execute(
            text(
                "INSERT INTO workspaces (id,owner_id,organization_id) VALUES (:id,:owner,:org)"
            ),
            {"id": workspace, "owner": owner, "org": org},
        )
        await db.execute(
            text("INSERT INTO collections (id,workspace_id) VALUES (:id,:workspace)"),
            {"id": project, "workspace": workspace},
        )
        for document in documents:
            db.add(
                Document(
                    id=document,
                    organization_id=org,
                    title="Evidence",
                    filename="evidence.txt",
                    file_path="/test/evidence.txt",
                    file_size_bytes=13,
                    mime_type="text/plain",
                    document_type=DocumentType.TEXT,
                    processing_status=ProcessingStatus.COMPLETED,
                    content_text="Evidence text",
                )
            )
            if link_documents:
                db.add(CollectionDocument(collection_id=project, document_id=document))
    return org, owner, project, documents


def _kwargs(matrix: UUID, user: UUID, documents: list[UUID], task: str) -> dict:
    return {
        "matrix_id": str(matrix),
        "document_ids": [str(document) for document in documents],
        "columns": [{"name": "Method"}],
        "task_id": task,
        "form_version_id": str(uuid4()),
        "initiated_by_user_id": str(user),
        "source_hashes": {str(document): "a" * 64 for document in documents},
    }


async def _seed_form(
    sessions: async_sessionmaker[AsyncSession], kwargs: dict, project: UUID
) -> None:
    async with sessions.begin() as db:
        await db.execute(
            text(
                "INSERT INTO extraction_matrices (id,project_id,name,columns) "
                "VALUES (:id,:project,'Evidence','[]'::jsonb) ON CONFLICT DO NOTHING"
            ),
            {"id": UUID(kwargs["matrix_id"]), "project": project},
        )
        await db.execute(
            text(
                "INSERT INTO extraction_form_versions (id,matrix_id,fields) "
                "VALUES (:id,:matrix,CAST(:fields AS jsonb)) ON CONFLICT DO NOTHING"
            ),
            {
                "id": UUID(kwargs["form_version_id"]),
                "matrix": UUID(kwargs["matrix_id"]),
                "fields": '[{"name":"Method"}]',
            },
        )


async def test_org_last_slot_serializes_across_sessions(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, owner, project, docs = await _seed(sessions, document_count=2)
    matrix = SimpleNamespace(id=uuid4(), project_id=project)
    kwargs = _kwargs(matrix.id, owner, docs[:1], "first")
    second = _kwargs(matrix.id, owner, docs[1:], "second")
    second["form_version_id"] = kwargs["form_version_id"]
    await _seed_form(sessions, kwargs, project)
    cost = admission._estimated_tokens(["Evidence text"], kwargs["columns"])
    monkeypatch.setattr(settings, "EXTRACTION_MATRIX_ORG_TOKENS_PER_HOUR", cost)
    monkeypatch.setattr(settings, "EXTRACTION_MATRIX_USER_TOKENS_PER_HOUR", cost * 2)
    entered, release = asyncio.Event(), asyncio.Event()

    async def first() -> admission.Admission:
        async with sessions() as db:
            await db.execute(
                select(Organization.id).where(Organization.id == org).with_for_update()
            )
            entered.set()
            await release.wait()
            return await admission.reserve(
                db,
                matrix=matrix,
                organization_id=org,
                user_id=owner,
                task_kwargs=kwargs,
            )

    async def competing() -> admission.Admission:
        async with sessions() as db:
            return await admission.reserve(
                db,
                matrix=matrix,
                organization_id=org,
                user_id=uuid4(),
                task_kwargs=second,
            )

    first_task = asyncio.create_task(first())
    await entered.wait()
    second_task = asyncio.create_task(competing())
    await asyncio.sleep(0.15)
    assert not second_task.done()  # blocked on the org row, even in another session
    release.set()
    accepted, denied = await asyncio.gather(first_task, second_task)
    assert accepted.status == "accepted"
    assert denied.status == "budget_exceeded"
    async with sessions() as db:
        assert (await db.scalar(select(func.count(MatrixExtractionRun.id)))) == 1


async def test_org_budget_counts_different_pairs_and_retains_terminal_charge(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, owner, project, docs = await _seed(sessions, document_count=2)
    matrix = SimpleNamespace(id=uuid4(), project_id=project)
    first = _kwargs(matrix.id, owner, docs[:1], "first")
    second = _kwargs(matrix.id, owner, docs[1:], "second")
    second["form_version_id"] = first["form_version_id"]
    await _seed_form(sessions, first, project)
    cost = admission._estimated_tokens(["Evidence text"], first["columns"])
    monkeypatch.setattr(settings, "EXTRACTION_MATRIX_ORG_TOKENS_PER_HOUR", cost)
    monkeypatch.setattr(settings, "EXTRACTION_MATRIX_USER_TOKENS_PER_HOUR", cost * 2)
    monkeypatch.setattr(admission, "AsyncSessionLocal", sessions)
    async with sessions() as db:
        accepted = await admission.reserve(
            db, matrix=matrix, organization_id=org, user_id=owner, task_kwargs=first
        )
    assert accepted.status == "accepted"
    await admission._finish(
        "first", {"status": "completed", "documents": {str(docs[0]): "completed"}}
    )
    async with sessions() as db:
        denied = await admission.reserve(
            db, matrix=matrix, organization_id=org, user_id=owner, task_kwargs=second
        )
    assert denied.status == "budget_exceeded"
    monkeypatch.setattr(
        ExtractionMatrixService,
        "get_extraction_status",
        staticmethod(AsyncMock(return_value=None)),
    )
    async with sessions() as db:
        pair = (await db.execute(select(MatrixExtractionPair))).scalar_one()
        run = (await db.execute(select(MatrixExtractionRun))).scalar_one()
        assert pair.terminal_at is not None and pair.result == "completed"
        assert run.cost_units == cost and run.terminal_at is not None
        durable = await admission.durable_status(db, "first")
        assert durable is not None
        assert (durable["status"], durable["completed"], durable["total"]) == (
            "completed",
            1,
            1,
        )


async def test_mixed_batch_reports_pending_pair_and_reserves_only_new_pair(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    org, owner, project, docs = await _seed(sessions, document_count=2)
    matrix = SimpleNamespace(id=uuid4(), project_id=project)
    first = _kwargs(matrix.id, owner, docs[:1], "pending-first")
    mixed = _kwargs(matrix.id, owner, docs, "mixed-second")
    mixed["form_version_id"] = first["form_version_id"]
    await _seed_form(sessions, first, project)

    async with sessions() as db:
        assert (
            await admission.reserve(
                db, matrix=matrix, organization_id=org, user_id=owner, task_kwargs=first
            )
        ).status == "accepted"
    async with sessions() as db:
        result = await admission.reserve(
            db, matrix=matrix, organization_id=org, user_id=owner, task_kwargs=mixed
        )
    assert result.status == "accepted"
    assert result.task_id == "mixed-second"
    assert result.document_count == 1
    assert result.already_pending_document_ids == (str(docs[0]),)
    async with sessions() as db:
        run = (
            await db.execute(
                select(MatrixExtractionRun).where(
                    MatrixExtractionRun.task_id == "mixed-second"
                )
            )
        ).scalar_one()
        pair = (
            await db.execute(
                select(MatrixExtractionPair).where(
                    MatrixExtractionPair.run_id == run.id
                )
            )
        ).scalar_one()
        assert run.payload["document_ids"] == [str(docs[1])]
        assert pair.document_id == docs[1]


async def test_admission_timestamp_overrides_transaction_start_default(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, owner, project, docs = await _seed(sessions)
    matrix = SimpleNamespace(id=uuid4(), project_id=project)
    kwargs = _kwargs(matrix.id, owner, docs, "admission-clock")
    await _seed_form(sessions, kwargs, project)
    admitted_at = datetime(2031, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(
        admission, "datetime", SimpleNamespace(now=lambda _tz: admitted_at)
    )

    async with sessions() as db:
        result = await admission.reserve(
            db, matrix=matrix, organization_id=org, user_id=owner, task_kwargs=kwargs
        )
    assert result.status == "accepted"
    async with sessions() as db:
        run = (await db.execute(select(MatrixExtractionRun))).scalar_one()
        assert run.created_at == admitted_at
        assert run.dispatch_after == admitted_at


async def test_relay_retries_publish_and_worker_claim_is_unique(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, owner, project, docs = await _seed(sessions)
    matrix = SimpleNamespace(id=uuid4(), project_id=project)
    kwargs = _kwargs(matrix.id, owner, docs, "relay")
    await _seed_form(sessions, kwargs, project)
    monkeypatch.setattr(admission, "AsyncSessionLocal", sessions)
    called: list[str] = []

    def flaky_publish(**options: object) -> None:
        called.append(str(options["task_id"]))
        if len(called) == 1:
            raise OSError("broker response lost")

    monkeypatch.setattr(
        research_tasks.run_extraction_matrix, "apply_async", flaky_publish
    )
    async with sessions() as db:
        result = await admission.reserve(
            db, matrix=matrix, organization_id=org, user_id=owner, task_kwargs=kwargs
        )
    assert result.status == "accepted"
    async with sessions() as db:
        duplicate = await admission.reserve(
            db,
            matrix=matrix,
            organization_id=org,
            user_id=owner,
            task_kwargs={**kwargs, "task_id": "duplicate"},
        )
    assert duplicate.status == "already_pending"
    assert duplicate.task_id == "relay"
    assert await admission.dispatch("relay") is False
    async with sessions.begin() as db:
        run = (await db.execute(select(MatrixExtractionRun))).scalar_one()
        assert run.status == "dispatching"
        run.dispatch_after = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert await admission.reconcile() == 1
    assert called == ["relay", "relay"]
    first, second = await asyncio.gather(
        admission._claim("relay"), admission._claim("relay")
    )
    assert sorted([first[1] is None, second[1] is None]) == [False, True]
    await admission._finish(
        "relay", {"status": "completed", "documents": {str(docs[0]): "completed"}}
    )
    assert await admission._claim("relay") == (True, None)
    async with sessions() as db:
        run = (await db.execute(select(MatrixExtractionRun))).scalar_one()
        pair = (await db.execute(select(MatrixExtractionPair))).scalar_one()
        assert run.status == pair.result == "completed"
        assert run.dispatch_attempts == 2 and run.run_attempts == 1


async def test_dispatch_returns_after_publish_when_bookkeeping_database_fails(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, owner, project, docs = await _seed(sessions)
    matrix = SimpleNamespace(id=uuid4(), project_id=project)
    kwargs = _kwargs(matrix.id, owner, docs, "bookkeeping-failure")
    await _seed_form(sessions, kwargs, project)
    async with sessions() as db:
        assert (
            await admission.reserve(
                db,
                matrix=matrix,
                organization_id=org,
                user_id=owner,
                task_kwargs=kwargs,
            )
        ).status == "accepted"

    published: list[str] = []
    monkeypatch.setattr(
        research_tasks.run_extraction_matrix,
        "apply_async",
        lambda **options: published.append(str(options["task_id"])),
    )
    opened = 0

    def fail_second_session() -> Any:
        nonlocal opened
        opened += 1
        if opened == 2:
            broken = AsyncMock()
            broken.__aenter__.side_effect = RuntimeError("bookkeeping unavailable")
            return broken
        return sessions()

    monkeypatch.setattr(admission, "AsyncSessionLocal", fail_second_session)
    assert await admission.dispatch("bookkeeping-failure") is False
    assert opened == 2 and published == ["bookkeeping-failure"]
    async with sessions() as db:
        run = (await db.execute(select(MatrixExtractionRun))).scalar_one()
        assert run.status == "dispatching" and run.terminal_at is None

    monkeypatch.setattr(admission, "AsyncSessionLocal", sessions)
    async with sessions.begin() as db:
        run = (await db.execute(select(MatrixExtractionRun))).scalar_one()
        run.dispatch_after = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert await admission.reconcile() == 1
    assert published == ["bookkeeping-failure", "bookkeeping-failure"]
    async with sessions() as db:
        run = (await db.execute(select(MatrixExtractionRun))).scalar_one()
        assert run.status == "queued" and run.dispatch_attempts == 2


async def test_stale_worker_recovers_then_stops_after_three_attempts(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, owner, project, docs = await _seed(sessions)
    matrix = SimpleNamespace(id=uuid4(), project_id=project)
    kwargs = _kwargs(matrix.id, owner, docs, "crash")
    await _seed_form(sessions, kwargs, project)
    monkeypatch.setattr(admission, "AsyncSessionLocal", sessions)
    published: list[str] = []
    monkeypatch.setattr(
        research_tasks.run_extraction_matrix,
        "apply_async",
        lambda **options: published.append(str(options["task_id"])),
    )
    async with sessions() as db:
        await admission.reserve(
            db, matrix=matrix, organization_id=org, user_id=owner, task_kwargs=kwargs
        )
    for attempt in range(3):
        if attempt:
            assert await admission.reconcile() == 1
        managed, payload = await admission._claim("crash")
        assert managed and payload is not None
        async with sessions.begin() as db:
            run = (await db.execute(select(MatrixExtractionRun))).scalar_one()
            run.lease_until = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert await admission.reconcile() == 1
    async with sessions() as db:
        run = (await db.execute(select(MatrixExtractionRun))).scalar_one()
        pair = (await db.execute(select(MatrixExtractionPair))).scalar_one()
        assert run.status == "failed" and run.terminal_at is not None
        assert pair.result == "failed" and pair.terminal_at is not None
    assert published == ["crash", "crash"]


async def test_foreign_document_cannot_be_reserved(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    org, owner, project, docs = await _seed(sessions)
    matrix = SimpleNamespace(id=uuid4(), project_id=project)
    foreign_org, foreign = uuid4(), uuid4()
    foreign_kwargs = _kwargs(matrix.id, owner, [foreign], "foreign")
    valid_kwargs = _kwargs(matrix.id, owner, docs, "valid")
    valid_kwargs["form_version_id"] = foreign_kwargs["form_version_id"]
    await _seed_form(sessions, foreign_kwargs, project)
    async with sessions.begin() as db:
        await db.execute(
            text("INSERT INTO organizations (id) VALUES (:id)"),
            {"id": foreign_org},
        )
        db.add(
            Document(
                id=foreign,
                organization_id=foreign_org,
                title="Foreign evidence",
                filename="foreign.txt",
                file_path="/test/foreign.txt",
                file_size_bytes=13,
                mime_type="text/plain",
                document_type=DocumentType.TEXT,
                processing_status=ProcessingStatus.COMPLETED,
                content_text="Foreign evidence text",
            )
        )
        db.add(CollectionDocument(collection_id=project, document_id=foreign))
    async with sessions() as db:
        with pytest.raises(HTTPException) as error:
            await admission.reserve(
                db,
                matrix=matrix,
                organization_id=org,
                user_id=owner,
                task_kwargs=foreign_kwargs,
            )
    assert error.value.status_code == 404
    async with sessions() as db:
        assert await db.scalar(select(func.count(MatrixExtractionRun.id))) == 0
    async with sessions() as db:
        accepted = await admission.reserve(
            db,
            matrix=matrix,
            organization_id=org,
            user_id=owner,
            task_kwargs=valid_kwargs,
        )
    assert accepted.status == "accepted"
    async with sessions() as db:
        assert await db.scalar(select(func.count(MatrixExtractionRun.id))) == 1
        pair = (await db.execute(select(MatrixExtractionPair))).scalar_one()
        assert pair.document_id == docs[0]


async def test_matrix_delete_cancels_only_unstarted_work(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, owner, project, docs = await _seed(sessions, document_count=2)
    matrix = SimpleNamespace(id=uuid4(), project_id=project)
    first = _kwargs(matrix.id, owner, docs[:1], "queued")
    second = _kwargs(matrix.id, owner, docs[1:], "running")
    second["form_version_id"] = first["form_version_id"]
    await _seed_form(sessions, first, project)
    monkeypatch.setattr(admission, "AsyncSessionLocal", sessions)
    async with sessions() as db:
        await admission.reserve(
            db, matrix=matrix, organization_id=org, user_id=owner, task_kwargs=first
        )
    async with sessions() as db:
        await admission.reserve(
            db, matrix=matrix, organization_id=org, user_id=owner, task_kwargs=second
        )
    assert (await admission._claim("running"))[1] is not None
    async with sessions.begin() as db:
        assert await admission.cancel_unstarted_for_matrix(db, matrix.id) == 1
    assert await admission._claim("queued") == (True, None)
    async with sessions() as db:
        rows = (await db.execute(select(MatrixExtractionRun))).scalars().all()
        assert {row.task_id: row.status for row in rows} == {
            "queued": "cancelled",
            "running": "running",
        }


async def test_matrix_delete_serializes_with_new_reservation(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, owner, project, docs = await _seed(sessions)
    matrix = SimpleNamespace(id=uuid4(), project_id=project)
    kwargs = _kwargs(matrix.id, owner, docs, "late-reservation")
    await _seed_form(sessions, kwargs, project)
    monkeypatch.setattr(
        matrix_api, "_validate_project_ownership", AsyncMock(return_value=object())
    )
    real_cancel = admission.cancel_unstarted_for_matrix
    matrix_updated, resume_delete = asyncio.Event(), asyncio.Event()

    async def paused_cancel(db: AsyncSession, matrix_id: UUID) -> int:
        matrix_updated.set()
        await resume_delete.wait()
        return await real_cancel(db, matrix_id)

    monkeypatch.setattr(admission, "cancel_unstarted_for_matrix", paused_cancel)

    async def delete() -> None:
        user: Any = SimpleNamespace(id=owner)
        async with sessions() as db:
            await matrix_api.delete_matrix(matrix.id, user, db)

    async def reserve() -> admission.Admission:
        async with sessions() as db:
            return await admission.reserve(
                db,
                matrix=matrix,
                organization_id=org,
                user_id=owner,
                task_kwargs=kwargs,
            )

    delete_task = asyncio.create_task(delete())
    await asyncio.wait_for(matrix_updated.wait(), timeout=5)
    reserve_task = asyncio.create_task(reserve())
    await asyncio.sleep(0.15)
    blocked_by_delete = not reserve_task.done()
    resume_delete.set()
    await delete_task
    with pytest.raises(HTTPException) as error:
        await reserve_task
    assert blocked_by_delete
    assert error.value.status_code == 404
    async with sessions() as db:
        assert await db.scalar(select(func.count(MatrixExtractionRun.id))) == 0
        assert await db.scalar(select(func.count(MatrixExtractionPair.id))) == 0
        assert (
            await db.scalar(
                select(ExtractionMatrix.is_deleted).where(
                    ExtractionMatrix.id == matrix.id
                )
            )
            is True
        )


async def test_matrix_delete_cancels_reservation_that_commits_first(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, owner, project, docs = await _seed(sessions)
    matrix = SimpleNamespace(id=uuid4(), project_id=project)
    kwargs = _kwargs(matrix.id, owner, docs, "before-delete")
    await _seed_form(sessions, kwargs, project)
    monkeypatch.setattr(
        matrix_api, "_validate_project_ownership", AsyncMock(return_value=object())
    )
    real_soft_delete = ExtractionMatrix.soft_delete
    matrix_marked = asyncio.Event()

    def observed_soft_delete(row: ExtractionMatrix) -> None:
        real_soft_delete(row)
        matrix_marked.set()

    monkeypatch.setattr(ExtractionMatrix, "soft_delete", observed_soft_delete)
    ready_to_commit, resume_commit = asyncio.Event(), asyncio.Event()

    async def delete() -> None:
        user: Any = SimpleNamespace(id=owner)
        async with sessions() as db:
            await matrix_api.delete_matrix(matrix.id, user, db)

    async with sessions() as reserve_db:
        real_commit = reserve_db.commit

        async def paused_commit() -> None:
            ready_to_commit.set()
            await resume_commit.wait()
            await real_commit()

        monkeypatch.setattr(reserve_db, "commit", paused_commit)
        reserve_task = asyncio.create_task(
            admission.reserve(
                reserve_db,
                matrix=matrix,
                organization_id=org,
                user_id=owner,
                task_kwargs=kwargs,
            )
        )
        await asyncio.wait_for(ready_to_commit.wait(), timeout=5)
        delete_task = asyncio.create_task(delete())
        await asyncio.wait_for(matrix_marked.wait(), timeout=5)
        await asyncio.sleep(0.15)
        blocked_by_reservation = not delete_task.done()
        resume_commit.set()
        accepted = await reserve_task
        await delete_task

    assert blocked_by_reservation
    assert accepted.status == "accepted"
    async with sessions() as db:
        run = (await db.execute(select(MatrixExtractionRun))).scalar_one()
        pair = (await db.execute(select(MatrixExtractionPair))).scalar_one()
        assert run.status == "cancelled" and run.terminal_at is not None
        assert pair.result == "cancelled" and pair.terminal_at is not None
        assert (
            await db.scalar(
                select(ExtractionMatrix.is_deleted).where(
                    ExtractionMatrix.id == matrix.id
                )
            )
            is True
        )


async def test_worker_uses_committed_payload_not_message_arguments(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, owner, project, docs = await _seed(sessions)
    matrix = SimpleNamespace(id=uuid4(), project_id=project)
    kwargs = _kwargs(matrix.id, owner, docs, "worker")
    await _seed_form(sessions, kwargs, project)
    monkeypatch.setattr(admission, "AsyncSessionLocal", sessions)
    async with sessions() as db:
        await admission.reserve(
            db, matrix=matrix, organization_id=org, user_id=owner, task_kwargs=kwargs
        )
    observed: list[dict] = []

    async def fake_extraction(_self: object, **arguments: object) -> dict:
        observed.append(arguments)
        return {
            "status": "completed",
            "documents": {str(docs[0]): "completed"},
        }

    monkeypatch.setattr(
        ExtractionMatrixService, "run_background_extraction", fake_extraction
    )
    await admission.execute_reserved_extraction(
        "worker", {**kwargs, "document_ids": [str(uuid4())]}
    )
    assert observed[0]["document_ids"] == docs
    assert observed[0]["source_hashes"][str(docs[0])] != "a" * 64
    assert (
        observed[0]["text_hashes"][str(docs[0])]
        == document_pins(
            SimpleNamespace(content_text="Evidence text", checksum_sha256=None)
        )[1]
    )
    async with sessions() as db:
        run = (await db.execute(select(MatrixExtractionRun))).scalar_one()
        assert run.status == "completed"
    await admission.execute_reserved_extraction("pre-ledger", kwargs)
    assert observed[1]["text_hashes"] is None


async def test_registered_celery_task_accepts_and_forwards_reserved_payload(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, owner, project, docs = await _seed(sessions)
    matrix = SimpleNamespace(id=uuid4(), project_id=project)
    kwargs = _kwargs(matrix.id, owner, docs, "celery-contract")
    await _seed_form(sessions, kwargs, project)
    async with sessions() as db:
        assert (
            await admission.reserve(
                db,
                matrix=matrix,
                organization_id=org,
                user_id=owner,
                task_kwargs=kwargs,
            )
        ).status == "accepted"
        run = (
            await db.execute(
                select(MatrixExtractionRun).where(
                    MatrixExtractionRun.task_id == "celery-contract"
                )
            )
        ).scalar_one()
        payload = cast(dict[str, Any], run.payload)

    # Celery's registered task header validates the exact kwargs dispatch()
    # publishes. A missing parameter fails here before any worker body runs.
    research_tasks.run_extraction_matrix.__header__(**payload)

    forwarded: list[tuple[str, dict[str, Any]]] = []
    pending: list[Any] = []

    async def capture(task_id: str, fallback: dict[str, Any]) -> None:
        forwarded.append((task_id, fallback))

    monkeypatch.setattr(admission, "execute_reserved_extraction", capture)
    monkeypatch.setattr(research_tasks, "run_async", pending.append)
    research_tasks.run_extraction_matrix.run(**payload)
    await pending.pop()
    assert forwarded[0][0] == "celery-contract"
    assert forwarded[0][1]["text_hashes"] == payload["text_hashes"]


async def test_changed_text_with_same_file_checksum_gets_new_pair_and_old_worker_skips(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, owner, project, docs = await _seed(sessions)
    matrix = SimpleNamespace(id=uuid4(), project_id=project)
    first = _kwargs(matrix.id, owner, docs, "before-text-change")
    await _seed_form(sessions, first, project)
    monkeypatch.setattr(admission, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(matrix_service, "AsyncSessionLocal", sessions)
    from src.services.agent import job_store

    monkeypatch.setattr(job_store, "get_redis", AsyncMock(return_value=None))
    provider = AsyncMock()
    monkeypatch.setattr(
        ExtractionMatrixService,
        "_get_openai_client",
        staticmethod(lambda: (provider, "test-model")),
    )

    async with sessions.begin() as db:
        await db.execute(
            text("UPDATE documents SET checksum_sha256 = :checksum WHERE id = :id"),
            {"checksum": "a" * 64, "id": docs[0]},
        )
    async with sessions() as db:
        assert (
            await admission.reserve(
                db, matrix=matrix, organization_id=org, user_id=owner, task_kwargs=first
            )
        ).status == "accepted"

    async with sessions.begin() as db:
        await db.execute(
            text("UPDATE documents SET content_text = :content WHERE id = :id"),
            {"content": "Evidence text " * 1000, "id": docs[0]},
        )
    async with sessions() as db:
        assert (
            await admission.reserve(
                db,
                matrix=matrix,
                organization_id=org,
                user_id=owner,
                task_kwargs={**first, "task_id": "after-text-change"},
            )
        ).status == "accepted"
    async with sessions() as db:
        runs = (await db.execute(select(MatrixExtractionRun))).scalars().all()
        pairs = (await db.execute(select(MatrixExtractionPair))).scalars().all()
        assert len(runs) == len(pairs) == 2
        assert {pair.source_hash for pair in pairs} == {"a" * 64}
        assert len({pair.text_sha256 for pair in pairs}) == 2
        assert {run.payload["text_hashes"][str(docs[0])] for run in runs} == {
            pair.text_sha256 for pair in pairs
        }
        costs = [int(run.cost_units) for run in runs]
        assert max(costs) > min(costs)

    await admission.execute_reserved_extraction("before-text-change", first)
    provider.chat.completions.create.assert_not_awaited()
    async with sessions() as db:
        old = (
            await db.execute(
                select(MatrixExtractionRun).where(
                    MatrixExtractionRun.task_id == "before-text-change"
                )
            )
        ).scalar_one()
        pair = (
            await db.execute(
                select(MatrixExtractionPair).where(
                    MatrixExtractionPair.run_id == old.id
                )
            )
        ).scalar_one()
        assert old.status == "completed" and pair.result == "skipped"


@pytest.mark.parametrize(
    ("denial", "skip_reason"),
    [("budget", "paid_work_budget"), ("document_missing", "document_unavailable")],
)
async def test_matrix_create_denial_keeps_committed_orm_response_usable(
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    denial: str,
    skip_reason: str,
) -> None:
    org, owner, project, docs = await _seed(sessions)
    user = SimpleNamespace(id=owner, organization_id=org)
    version_id = uuid4()
    monkeypatch.setattr(matrix_api, "resolve_project", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        settings,
        "EXTRACTION_MATRIX_ORG_TOKENS_PER_HOUR",
        1 if denial == "budget" else 100_000,
    )
    monkeypatch.setattr(
        settings,
        "EXTRACTION_MATRIX_USER_TOKENS_PER_HOUR",
        1 if denial == "budget" else 100_000,
    )

    async def create_version(
        db: AsyncSession,
        _context: object,
        matrix: ExtractionMatrix,
        _columns: object,
        _actor: UUID,
    ) -> None:
        await db.flush()
        await db.execute(
            text(
                "INSERT INTO extraction_form_versions (id,matrix_id,fields) "
                'VALUES (:id,:matrix,\'[{"name":"Method"}]\'::jsonb)'
            ),
            {"id": version_id, "matrix": matrix.id},
        )
        await db.commit()

    async def task_kwargs(
        db: AsyncSession,
        matrix: ExtractionMatrix,
        document_ids: list[UUID],
        _actor: UUID,
        task_id: str,
    ) -> dict:
        if denial == "document_missing":
            await db.execute(
                text(
                    "UPDATE collection_documents SET is_deleted = true WHERE collection_id = :project AND document_id = :document"
                ),
                {"project": project, "document": docs[0]},
            )
            await db.commit()
        return {
            **_kwargs(cast(UUID, matrix.id), owner, document_ids, task_id),
            "form_version_id": str(version_id),
        }

    monkeypatch.setattr(
        matrix_api.extraction_forms_service, "create_version", create_version
    )
    monkeypatch.setattr(
        matrix_api.extraction_forms_service, "extraction_task_kwargs", task_kwargs
    )
    dispatch = AsyncMock()
    monkeypatch.setattr(admission, "dispatch", dispatch)
    async with sessions() as db:
        result = await matrix_api.create_matrix(
            project,
            CreateMatrixRequest.model_validate(
                {"name": "Evidence", "columns": [{"name": "Method"}]}
            ),
            cast(User, user),
            db,
        )
        assert result["id"] and result["extraction_skipped_reason"] == skip_reason
        assert result["created_at"] is not None
    dispatch.assert_not_awaited()
    async with sessions() as db:
        assert await db.scalar(select(func.count(ExtractionMatrix.id))) == 1


async def test_document_add_continues_after_existing_pending_pair(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, owner, project, docs = await _seed(sessions, link_documents=False)
    first_matrix, second_matrix = uuid4(), uuid4()
    first = _kwargs(first_matrix, owner, docs, "existing-pending")
    second = _kwargs(second_matrix, owner, docs, "second")
    await _seed_form(sessions, first, project)
    await _seed_form(sessions, second, project)
    async with sessions.begin() as db:
        db.add(CollectionDocument(collection_id=project, document_id=docs[0]))
    async with sessions() as db:
        assert (
            await admission.reserve(
                db,
                matrix=SimpleNamespace(id=first_matrix, project_id=project),
                organization_id=org,
                user_id=owner,
                task_kwargs=first,
            )
        ).status == "accepted"
    async with sessions.begin() as db:
        await db.execute(
            text(
                "DELETE FROM collection_documents WHERE collection_id = :project AND document_id = :document"
            ),
            {"project": project, "document": docs[0]},
        )

    monkeypatch.setattr(
        projects_api, "_get_project_with_auth", AsyncMock(return_value=object())
    )
    dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr(admission, "dispatch", dispatch)

    def skip_kg_job(**_kwargs: object) -> None:
        raise RuntimeError("KG is outside this test")

    monkeypatch.setattr(projects_api, "ProcessingJob", skip_kg_job)
    async with sessions() as db:
        result = await projects_api.add_document_to_project(
            project,
            docs[0],
            current_user=cast(User, SimpleNamespace(id=owner, organization_id=org)),
            db=db,
        )
        assert result["document_id"] == str(docs[0])
        assert result["extraction_skipped_reason"] == "already_pending"
        assert "existing-pending" in result["extraction_task_ids"]
        assert len(result["extraction_task_ids"]) == 2
    assert dispatch.await_count == 2
