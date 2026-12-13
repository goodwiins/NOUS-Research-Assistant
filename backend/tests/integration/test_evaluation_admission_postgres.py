"""GOO-950: queued evaluation admission is atomic across API workers."""

from __future__ import annotations

import asyncio
import os
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Iterator, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from kombu.exceptions import OperationalError
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

import src.models  # noqa: F401 - register mapped dependencies for test DDL
from src.api.infrastructure import evaluation as evaluation_api
from src.core.database import get_db_sync
from src.core.dependencies import get_current_user
from src.core.thread_offload import session_is_abandoned, to_thread_finish_on_cancel
from src.models.base import Base
from src.models.evaluation import EvaluationDataset, EvaluationJob, EvaluationType
from src.models.organization import Organization
from src.models.user import User
from src.services.evaluation import evaluation_admission as admission
from src.services.evaluation.rag_evaluation_service import (
    EvaluationRequest,
    RAGEvaluationInput,
    rag_evaluation_service,
)

pytestmark = [pytest.mark.integration, pytest.mark.requires_postgres]


@pytest.fixture
def sessions(request: pytest.FixtureRequest) -> Iterator[sessionmaker[Session]]:
    url = (
        os.getenv("RESEARCH_DECISION_DATABASE_URL")
        or request.getfixturevalue("postgres_container")["url"]
    )
    schema = f"evaluation_admission_{uuid4().hex}"
    admin = create_engine(url)
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    with engine.begin() as connection:
        connection.execute(text("""CREATE TABLE organizations (
                id uuid PRIMARY KEY, is_deleted boolean NOT NULL DEFAULT false,
                is_active boolean NOT NULL DEFAULT true
            )"""))
        connection.execute(text("""CREATE TABLE evaluation_jobs (
                id uuid PRIMARY KEY, organization_id uuid NOT NULL,
                user_id uuid, status varchar(50) NOT NULL,
                created_at timestamptz NOT NULL DEFAULT now(),
                started_at timestamptz,
                completed_at timestamptz, error_message text,
                updated_at timestamptz
            )"""))
    try:
        yield sessionmaker(engine)
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def _insert_job(
    db: Session, organization: UUID, user: UUID, *, old: bool = False
) -> None:
    created = datetime.now(timezone.utc)
    if old:
        created -= timedelta(seconds=admission.MAX_QUEUED_AGE_SECONDS + 10)
    db.execute(
        text("""INSERT INTO evaluation_jobs
            (id, organization_id, user_id, status, created_at)
            VALUES (:id,:org,:user,'pending',:created)"""),
        {"id": uuid4(), "org": organization, "user": user, "created": created},
    )


def test_two_workers_cannot_both_consume_last_org_slot(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    organization, first_user, second_user = uuid4(), uuid4(), uuid4()
    with sessions.begin() as db:
        db.execute(
            text("INSERT INTO organizations (id,is_deleted) VALUES (:id,false)"),
            {"id": organization},
        )
    monkeypatch.setattr(admission, "MAX_ORG_ACTIVE_EVALUATIONS", 1)
    entered, release = threading.Event(), threading.Event()

    def first() -> None:
        with sessions() as db:
            admission.reserve_evaluation_capacity(
                db, user_id=first_user, organization_id=organization
            )
            _insert_job(db, organization, first_user)
            entered.set()
            assert release.wait(5)
            db.commit()

    def second() -> int:
        with sessions() as db:
            try:
                admission.reserve_evaluation_capacity(
                    db, user_id=second_user, organization_id=organization
                )
            except HTTPException as exc:
                return int(exc.status_code)
            return 200

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_result = pool.submit(first)
        assert entered.wait(5)
        second_result = pool.submit(second)
        with pytest.raises(TimeoutError):
            second_result.result(timeout=0.5)
        release.set()
        first_result.result(timeout=5)
        assert second_result.result(timeout=5) == 429

    with sessions() as db:
        assert (
            db.execute(text("SELECT count(*) FROM evaluation_jobs")).scalar_one() == 1
        )


def test_inactive_organization_is_denied_before_capacity_reservation(
    sessions: sessionmaker[Session],
) -> None:
    organization, user = uuid4(), uuid4()
    with sessions.begin() as db:
        db.execute(
            text("INSERT INTO organizations (id,is_active) VALUES (:id,false)"),
            {"id": organization},
        )

    with sessions() as db:
        with pytest.raises(HTTPException) as denied:
            admission.reserve_evaluation_capacity(
                db, user_id=user, organization_id=organization
            )
        assert denied.value.status_code == 403
    with sessions() as db:
        with pytest.raises(HTTPException) as denied:
            admission.preflight_evaluation_capacity(
                db, user_id=user, organization_id=organization
            )
        assert denied.value.status_code == 403
        assert not db.in_transaction()


def test_suspension_serializes_with_locked_admission(
    sessions: sessionmaker[Session],
) -> None:
    organization, user = uuid4(), uuid4()
    with sessions.begin() as db:
        db.execute(
            text("INSERT INTO organizations (id,is_active) VALUES (:id,true)"),
            {"id": organization},
        )

    with sessions() as suspending:
        suspending.execute(
            text("UPDATE organizations SET is_active=false WHERE id=:id"),
            {"id": organization},
        )

        def admit_after_suspension() -> int:
            with sessions() as db:
                try:
                    admission.reserve_evaluation_capacity(
                        db, user_id=user, organization_id=organization
                    )
                except HTTPException as exc:
                    return int(exc.status_code)
                return 200

        with ThreadPoolExecutor(max_workers=1) as pool:
            waiting = pool.submit(admit_after_suspension)
            with pytest.raises(TimeoutError):
                waiting.result(timeout=0.5)
            suspending.commit()
            assert waiting.result(timeout=5) == 403

    with sessions() as db:
        assert (
            db.execute(text("SELECT count(*) FROM evaluation_jobs")).scalar_one() == 0
        )


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/evaluation/jobs", {"name": "n", "questions": ["q"]}),
        ("/evaluation/jobs/batch", {"name": "n", "queries": ["q"]}),
        (
            "/evaluation/real-time",
            {"query": "q", "generated_answer": "a", "retrieved_context": ["c"]},
        ),
    ],
)
@pytest.mark.parametrize("capacity_scope", ["user", "organization"])
def test_full_capacity_preflight_does_not_debit_shared_organization_budget(
    sessions: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    payload: dict,
    capacity_scope: str,
) -> None:
    organization, user = uuid4(), uuid4()
    with sessions.begin() as db:
        db.execute(
            text("INSERT INTO organizations (id,is_active) VALUES (:id,true)"),
            {"id": organization},
        )
        if capacity_scope == "user":
            for _ in range(admission.MAX_USER_ACTIVE_EVALUATIONS):
                _insert_job(db, organization, user)
        else:
            for _ in range(admission.MAX_ORG_ACTIVE_EVALUATIONS):
                _insert_job(db, organization, uuid4())

    def request_db() -> Iterator[Session]:
        with sessions() as db:
            yield db

    app = FastAPI()
    app.include_router(evaluation_api.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=user, organization_id=organization
    )
    app.dependency_overrides[get_db_sync] = request_db
    shared_gate = AsyncMock(return_value=True)
    monkeypatch.setattr(evaluation_api, "admit_expensive_work", shared_gate)

    response = TestClient(app, raise_server_exceptions=False).post(path, json=payload)

    assert response.status_code == 429, response.text
    shared_gate.assert_not_awaited()
    with sessions() as db:
        assert db.execute(
            text("SELECT count(*) FROM evaluation_jobs")
        ).scalar_one() == (
            admission.MAX_USER_ACTIVE_EVALUATIONS
            if capacity_scope == "user"
            else admission.MAX_ORG_ACTIVE_EVALUATIONS
        )


def test_stale_pending_job_is_failed_before_capacity_reuse(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    organization, user = uuid4(), uuid4()
    with sessions.begin() as db:
        db.execute(
            text("INSERT INTO organizations (id,is_deleted) VALUES (:id,false)"),
            {"id": organization},
        )
        _insert_job(db, organization, user, old=True)
    monkeypatch.setattr(admission, "MAX_ORG_ACTIVE_EVALUATIONS", 1)
    with sessions.begin() as db:
        admission.reserve_evaluation_capacity(
            db, user_id=user, organization_id=organization
        )
        _insert_job(db, organization, user)
    with sessions() as db:
        statuses = (
            db.execute(text("SELECT status FROM evaluation_jobs ORDER BY created_at"))
            .scalars()
            .all()
        )
    assert statuses == ["failed", "pending"]


def test_long_queued_newly_started_job_still_occupies_capacity(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    organization, user, job = uuid4(), uuid4(), uuid4()
    with sessions.begin() as db:
        db.execute(
            text("INSERT INTO organizations (id,is_deleted) VALUES (:id,false)"),
            {"id": organization},
        )
        db.execute(
            text("""INSERT INTO evaluation_jobs
                (id, organization_id, user_id, status, created_at, started_at)
                VALUES (:id,:org,:user,'running',:created,:started)"""),
            {
                "id": job,
                "org": organization,
                "user": user,
                "created": datetime.now(timezone.utc)
                - timedelta(seconds=admission.MAX_QUEUED_AGE_SECONDS + 10),
                "started": datetime.now(timezone.utc),
            },
        )
    monkeypatch.setattr(admission, "MAX_ORG_ACTIVE_EVALUATIONS", 1)

    with sessions() as db:
        with pytest.raises(HTTPException) as denied:
            admission.reserve_evaluation_capacity(
                db, user_id=user, organization_id=organization
            )
    assert denied.value.status_code == 429
    with sessions() as db:
        status = db.execute(
            text("SELECT status FROM evaluation_jobs WHERE id=:id"), {"id": job}
        ).scalar_one()
    assert status == "running"


def test_expired_running_job_releases_capacity_from_start_time(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    organization, user, old_job = uuid4(), uuid4(), uuid4()
    started = datetime.now(timezone.utc) - timedelta(
        seconds=admission.MAX_QUEUED_AGE_SECONDS + 10
    )
    with sessions.begin() as db:
        db.execute(
            text("INSERT INTO organizations (id,is_deleted) VALUES (:id,false)"),
            {"id": organization},
        )
        db.execute(
            text("""INSERT INTO evaluation_jobs
                (id, organization_id, user_id, status, created_at, started_at)
                VALUES (:id,:org,:user,'running',:created,:started)"""),
            {
                "id": old_job,
                "org": organization,
                "user": user,
                "created": started - timedelta(seconds=3600),
                "started": started,
            },
        )
    monkeypatch.setattr(admission, "MAX_ORG_ACTIVE_EVALUATIONS", 1)

    with sessions.begin() as db:
        admission.reserve_evaluation_capacity(
            db, user_id=user, organization_id=organization
        )
        _insert_job(db, organization, user)
    with sessions() as db:
        statuses = (
            db.execute(text("SELECT status FROM evaluation_jobs ORDER BY created_at"))
            .scalars()
            .all()
        )
    assert statuses == ["failed", "pending"]


@pytest.fixture
def service_sessions(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[sessionmaker[Session], UUID]]:
    url = (
        os.getenv("RESEARCH_DECISION_DATABASE_URL")
        or request.getfixturevalue("postgres_container")["url"]
    )
    schema = f"evaluation_service_{uuid4().hex}"
    admin = create_engine(url)
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        Base.metadata.create_all(
            engine,
            tables=[
                Organization.__table__,
                User.__table__,
                EvaluationJob.__table__,
                EvaluationDataset.__table__,
            ],
        )
        factory = sessionmaker(engine, autoflush=False)
        monkeypatch.setattr(evaluation_api, "SessionLocal", factory)
        organization_id = uuid4()
        with factory.begin() as db:
            db.add(
                Organization(
                    id=organization_id,
                    name="Evaluation admission test",
                    storage_limit_bytes=10_000,
                )
            )
        yield factory, organization_id
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def _evaluation_request(name: str, organization_id: UUID) -> EvaluationRequest:
    return EvaluationRequest(
        name=name,
        evaluation_type=EvaluationType.RAG_TRIAD,
        dataset=[
            RAGEvaluationInput(
                query="question", generated_answer="", retrieved_context=[]
            )
        ],
        parameters={},
        user_id="anonymous",
        organization_id=str(organization_id),
    )


def test_dataset_insert_failure_rolls_back_capacity_reservation(
    service_sessions: tuple[sessionmaker[Session], UUID],
) -> None:
    factory, organization_id = service_sessions
    with factory.begin() as db:
        db.execute(text("""ALTER TABLE evaluation_datasets ADD CONSTRAINT reject_dataset
                CHECK (length(name) < 5)"""))

    with factory() as db:
        admission.reserve_evaluation_capacity(
            db, user_id=uuid4(), organization_id=organization_id
        )
        with pytest.raises(IntegrityError):
            rag_evaluation_service._create_evaluation_job_sync(
                _evaluation_request("valid", organization_id), db
            )
    with factory() as db:
        assert db.query(EvaluationJob).count() == 0
        assert db.query(EvaluationDataset).count() == 0


def test_maximum_valid_job_name_creates_bounded_dataset_name(
    service_sessions: tuple[sessionmaker[Session], UUID],
) -> None:
    factory, organization_id = service_sessions
    with factory() as db:
        admission.reserve_evaluation_capacity(
            db, user_id=uuid4(), organization_id=organization_id
        )
        job = rag_evaluation_service._create_evaluation_job_sync(
            _evaluation_request("n" * 255, organization_id), db
        )
        assert job.name == "n" * 255
        datasets = db.query(EvaluationDataset).filter_by(job_id=job.id).all()
        assert len(datasets) == 1
        assert len(datasets[0].name) == 255
        assert datasets[0].name.startswith("Dataset for ")


@pytest.mark.asyncio
async def test_cancel_after_dataset_commit_still_enqueues_real_postgres_row(
    service_sessions: tuple[sessionmaker[Session], UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, organization_id = service_sessions
    entered, release = threading.Event(), threading.Event()
    delivered: list[str] = []

    def dispatch(job_id: str) -> None:
        entered.set()
        assert release.wait(5)
        delivered.append(job_id)

    monkeypatch.setattr(evaluation_api.run_rag_triad_evaluation, "delay", dispatch)
    user = cast(User, SimpleNamespace(id=uuid4(), organization_id=organization_id))
    request = _evaluation_request("cancelled request", organization_id)
    with factory() as db:
        task = asyncio.create_task(
            to_thread_finish_on_cancel(
                evaluation_api._accept_and_dispatch_dataset,
                db,
                user,
                request,
                guard_session=db,
            )
        )
        assert await asyncio.to_thread(entered.wait, 5)
        with factory() as verify:
            assert verify.query(EvaluationJob).count() == 1
            assert verify.query(EvaluationDataset).count() == 1
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(delivered) == 1
    with factory() as verify:
        job = verify.query(EvaluationJob).one()
        assert job.status == "pending"
        assert delivered == [str(job.id)]


def test_refresh_failure_before_commit_leaves_no_real_postgres_row(
    service_sessions: tuple[sessionmaker[Session], UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, organization_id = service_sessions
    user = cast(User, SimpleNamespace(id=uuid4(), organization_id=organization_id))
    monkeypatch.setattr(
        evaluation_api.run_rag_triad_evaluation,
        "delay",
        lambda _job_id: pytest.fail("must not enqueue after refresh failure"),
    )
    with factory() as db:
        monkeypatch.setattr(
            db,
            "refresh",
            lambda _job: (_ for _ in ()).throw(RuntimeError("refresh failed")),
        )
        with pytest.raises(RuntimeError, match="refresh failed"):
            evaluation_api._accept_and_dispatch_dataset(
                db, user, _evaluation_request("refresh failure", organization_id)
            )
    with factory() as verify:
        assert verify.query(EvaluationJob).count() == 0
        assert verify.query(EvaluationDataset).count() == 0


def test_broker_failure_marks_detached_reserved_row_failed_on_postgres(
    service_sessions: tuple[sessionmaker[Session], UUID],
) -> None:
    factory, organization_id = service_sessions
    user = cast(User, SimpleNamespace(id=uuid4(), organization_id=organization_id))
    job = EvaluationJob(
        name="broker failure",
        evaluation_type=EvaluationType.BATCH_EVALUATION.value,
        user_id=None,
        organization_id=organization_id,
    )

    def fail_dispatch(_job_id: str) -> None:
        raise OperationalError("broker unavailable")

    with factory() as db:
        with pytest.raises(HTTPException) as denied:
            evaluation_api._accept_and_dispatch_job(db, user, job, fail_dispatch)
        assert denied.value.status_code == 503
    with factory() as verify:
        saved = verify.query(EvaluationJob).one()
        assert saved.status == "failed"
        assert (
            saved.error_message
            == "Evaluation queue unavailable; the job was not started."
        )


def test_ambiguous_broker_error_does_not_fail_worker_claimed_row(
    service_sessions: tuple[sessionmaker[Session], UUID],
) -> None:
    factory, organization_id = service_sessions
    user = cast(User, SimpleNamespace(id=uuid4(), organization_id=organization_id))
    job = EvaluationJob(
        name="already claimed",
        evaluation_type=EvaluationType.BATCH_EVALUATION.value,
        user_id=None,
        organization_id=organization_id,
    )
    with factory() as request_db:
        job = evaluation_api._persist_admitted_job(request_db, user, job)
        with factory.begin() as worker_db:
            worker_db.query(EvaluationJob).filter(EvaluationJob.id == job.id).update(
                {EvaluationJob.status: "running"}
            )
        evaluation_api._fail_job_quietly(str(job.id))
    with factory() as verify:
        assert verify.query(EvaluationJob).one().status == "running"


@pytest.mark.asyncio
async def test_cancelled_request_cleans_broker_failure_after_offload_abandonment(
    service_sessions: tuple[sessionmaker[Session], UUID],
) -> None:
    """A late publish error must still release its committed capacity slot."""
    factory, organization_id = service_sessions
    user = cast(User, SimpleNamespace(id=uuid4(), organization_id=organization_id))
    job = EvaluationJob(
        name="late broker failure",
        evaluation_type=EvaluationType.BATCH_EVALUATION.value,
        user_id=None,
        organization_id=organization_id,
    )
    dispatch_entered, release_dispatch = threading.Event(), threading.Event()

    def fail_after_abandonment(_job_id: str) -> None:
        dispatch_entered.set()
        assert release_dispatch.wait(5)
        raise OperationalError("broker unavailable after timeout")

    with factory() as request_db:
        task = asyncio.create_task(
            to_thread_finish_on_cancel(
                evaluation_api._accept_and_dispatch_job,
                request_db,
                user,
                job,
                fail_after_abandonment,
                guard_session=request_db,
                max_wait=0.01,
            )
        )
        assert await asyncio.to_thread(dispatch_entered.wait, 5)
        with factory() as verify:
            assert verify.query(EvaluationJob).one().status == "pending"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert session_is_abandoned(request_db)
        release_dispatch.set()

    async def wait_for_failure() -> None:
        for _ in range(100):
            if await asyncio.to_thread(row_is_failed_sync):
                return
            await asyncio.sleep(0.02)
        pytest.fail("abandoned request left a PENDING evaluation job")

    def row_is_failed_sync() -> bool:
        with factory() as verify:
            return bool(verify.query(EvaluationJob).one().status == "failed")

    await asyncio.wait_for(wait_for_failure(), timeout=5)
