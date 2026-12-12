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

from src.core.config import settings
from src.models.extraction_matrix import MatrixExtractionPair, MatrixExtractionRun
from src.models.organization import Organization
from src.services.research import matrix_extraction_admission as admission
from src.services.research.extraction_matrix_service import ExtractionMatrixService
from src.tasks import research_tasks

pytestmark = [pytest.mark.integration, pytest.mark.requires_postgres]


@pytest_asyncio.fixture
async def sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    configured = os.getenv("RESEARCH_DECISION_DATABASE_URL")
    if not configured:
        pytest.skip("RESEARCH_DECISION_DATABASE_URL is required")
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
                "CREATE TABLE documents (id uuid PRIMARY KEY, organization_id uuid NOT NULL, is_deleted boolean NOT NULL DEFAULT false, content_text text, checksum_sha256 varchar(64))",
                "CREATE TABLE collection_documents (collection_id uuid NOT NULL, document_id uuid NOT NULL, is_deleted boolean NOT NULL DEFAULT false)",
                "CREATE TABLE extraction_form_versions (id uuid PRIMARY KEY, matrix_id uuid NOT NULL, fields jsonb NOT NULL)",
            ):
                await connection.execute(text(ddl))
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
    sessions: async_sessionmaker[AsyncSession], *, document_count: int = 1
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
            await db.execute(
                text(
                    "INSERT INTO documents (id,organization_id,content_text) VALUES (:id,:org,:content)"
                ),
                {"id": document, "org": org, "content": "Evidence text"},
            )
            await db.execute(
                text(
                    "INSERT INTO collection_documents (collection_id,document_id) VALUES (:project,:document)"
                ),
                {"project": project, "document": document},
            )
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


async def _seed_form(sessions: async_sessionmaker[AsyncSession], kwargs: dict) -> None:
    async with sessions.begin() as db:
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
    await _seed_form(sessions, kwargs)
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
    await _seed_form(sessions, first)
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


async def test_relay_retries_publish_and_worker_claim_is_unique(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, owner, project, docs = await _seed(sessions)
    matrix = SimpleNamespace(id=uuid4(), project_id=project)
    kwargs = _kwargs(matrix.id, owner, docs, "relay")
    await _seed_form(sessions, kwargs)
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


async def test_stale_worker_recovers_then_stops_after_three_attempts(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, owner, project, docs = await _seed(sessions)
    matrix = SimpleNamespace(id=uuid4(), project_id=project)
    kwargs = _kwargs(matrix.id, owner, docs, "crash")
    await _seed_form(sessions, kwargs)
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
    org, owner, project, _docs = await _seed(sessions)
    matrix = SimpleNamespace(id=uuid4(), project_id=project)
    foreign = uuid4()
    async with sessions() as db:
        with pytest.raises(HTTPException) as error:
            await admission.reserve(
                db,
                matrix=matrix,
                organization_id=org,
                user_id=owner,
                task_kwargs=_kwargs(matrix.id, owner, [foreign], "foreign"),
            )
    assert error.value.status_code == 404
    async with sessions() as db:
        assert await db.scalar(select(func.count(MatrixExtractionRun.id))) == 0


async def test_matrix_delete_cancels_only_unstarted_work(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, owner, project, docs = await _seed(sessions, document_count=2)
    matrix = SimpleNamespace(id=uuid4(), project_id=project)
    first = _kwargs(matrix.id, owner, docs[:1], "queued")
    second = _kwargs(matrix.id, owner, docs[1:], "running")
    second["form_version_id"] = first["form_version_id"]
    await _seed_form(sessions, first)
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


async def test_worker_uses_committed_payload_not_message_arguments(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, owner, project, docs = await _seed(sessions)
    matrix = SimpleNamespace(id=uuid4(), project_id=project)
    kwargs = _kwargs(matrix.id, owner, docs, "worker")
    await _seed_form(sessions, kwargs)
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
    async with sessions() as db:
        run = (await db.execute(select(MatrixExtractionRun))).scalar_one()
        assert run.status == "completed"
