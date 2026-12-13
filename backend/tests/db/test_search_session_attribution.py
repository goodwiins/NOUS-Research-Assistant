"""Exercise search-session attribution against real PostgreSQL UUID columns."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, local
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import Session

from src.api.quality import quality_metrics as qm
from src.api.quality import user_behavior as ub
from src.core.analytics_privacy import caller_bound_session_id
from src.models.organization import Organization
from src.models.quality import QualityMetric
from src.models.quality_metrics import SearchEvent, SearchSession
from src.models.user import User
from src.services.quality import quality_metrics_service as qms_mod

pytestmark = pytest.mark.integration


async def test_search_session_requires_member_and_preserves_owner(
    db_session: AsyncSession,
    user_factory: Callable[..., Awaitable[User]],
    organization_factory: Callable[..., Awaitable[Organization]],
    _engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_org = await organization_factory()
    owner = await user_factory(organization=owner_org)
    foreign_org = await organization_factory()
    foreign_user = await user_factory(organization=foreign_org)
    peer = await user_factory(organization=owner_org)
    session_id = f"attribution-{uuid4()}"
    route_session_id = f"quality-route-{uuid4()}"
    stored_route_session_id = caller_bound_session_id(
        str(owner.organization_id), str(owner.id), route_session_id
    )
    route_query = f"self-query-{uuid4()}"

    sync_url = _engine.url.set(drivername="postgresql+psycopg2")
    sync_engine = create_engine(sync_url)
    try:
        with Session(sync_engine) as session:
            monkeypatch.setattr(qms_mod, "get_db_sync", lambda: iter([session]))

            with pytest.raises(ValueError, match="outside organization"):
                await qms_mod.quality_metrics_service.track_search_session(
                    session_id=session_id,
                    user_id=str(foreign_user.id),
                    organization_id=str(owner.organization_id),
                )

            created = await qms_mod.quality_metrics_service.track_search_session(
                session_id=session_id,
                user_id=str(owner.id),
                organization_id=str(owner.organization_id),
            )
            assert str(created.user_id) == str(owner.id)

            event = await qms_mod.quality_metrics_service.record_search_event(
                session_id=session_id,
                query="self query",
                search_type="semantic",
                results_count=1,
                response_time=12.5,
                user_id=str(owner.id),
                organization_id=str(owner.organization_id),
            )
            assert event.session_id == created.id

            with pytest.raises(ValueError, match="another user"):
                await qms_mod.quality_metrics_service.track_search_session(
                    session_id=session_id,
                    user_id=str(peer.id),
                    organization_id=str(owner.organization_id),
                )

            monkeypatch.setattr(
                qms_mod.quality_metrics_service,
                "_process_metrics_background",
                AsyncMock(),
            )
            result = await qm.record_search_metrics(
                search_response_data={"total_results": 1, "query_time_ms": 12.5},
                search_query=route_query,
                search_type="semantic",
                session_id=route_session_id,
                current_user=owner,
                db=session,
            )
            assert result

        stored = await db_session.scalar(
            select(SearchSession).where(SearchSession.session_id == session_id)
        )
        assert stored is not None
        assert stored.user_id == owner.id
        assert stored.organization_id == owner.organization_id
        stored_event = await db_session.scalar(
            select(SearchEvent).where(SearchEvent.session_id == stored.id)
        )
        assert stored_event is not None
        assert stored_event.user_id == owner.id
        route_session = await db_session.scalar(
            select(SearchSession).where(
                SearchSession.session_id == stored_route_session_id
            )
        )
        assert route_session is not None
        assert route_session.user_id == owner.id
        route_event = await db_session.scalar(
            select(SearchEvent).where(SearchEvent.session_id == route_session.id)
        )
        assert route_event is not None
        assert route_event.query == route_query
        route_metrics = (
            await db_session.scalars(
                select(QualityMetric).where(QualityMetric.query == route_query)
            )
        ).all()
        assert route_metrics
        assert all(metric.user_id == owner.id for metric in route_metrics)
    finally:
        await db_session.rollback()
        await db_session.execute(
            delete(QualityMetric).where(QualityMetric.query == route_query)
        )
        for token in (session_id, stored_route_session_id):
            session_pk = await db_session.scalar(
                select(SearchSession.id).where(SearchSession.session_id == token)
            )
            if session_pk is None:
                continue
            await db_session.execute(
                delete(SearchEvent).where(SearchEvent.session_id == session_pk)
            )
            await db_session.execute(
                delete(SearchSession).where(SearchSession.session_id == token)
            )
        await db_session.commit()
        sync_engine.dispose()


# Mutation verified: disabling the IntegrityError scoped-reread fallback at
# backend/src/services/quality/quality_metrics_service.py:545 makes one
# concurrent request raise IntegrityError; restoring it passes.
# Run from backend/: pytest -q tests/db/test_search_session_attribution.py::test_concurrent_quality_session_creates_one_caller_owned_row
async def test_concurrent_quality_session_creates_one_caller_owned_row(
    db_session: AsyncSession,
    user_factory: Callable[..., Awaitable[User]],
    organization_factory: Callable[..., Awaitable[Organization]],
    _engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_org = await organization_factory()
    owner = await user_factory(organization=owner_org)
    foreign_org = await organization_factory()
    foreign_user = await user_factory(organization=foreign_org)
    token = f"quality-concurrent-{uuid4()}"
    derived_id = caller_bound_session_id(str(owner_org.id), str(owner.id), token)
    db_session.add(
        SearchSession(
            session_id=token,
            organization_id=foreign_org.id,
            user_id=foreign_user.id,
        )
    )
    await db_session.commit()

    sync_engine = create_engine(_engine.url.set(drivername="postgresql+psycopg2"))
    barrier = Barrier(2)
    thread_session = local()
    original_add = Session.add

    def synchronized_add(db: Session, instance: Any, _warn: bool = True) -> None:
        if isinstance(instance, SearchSession) and instance.session_id == derived_id:
            barrier.wait(timeout=10)
        original_add(db, instance, _warn=_warn)

    monkeypatch.setattr(Session, "add", synchronized_add)
    monkeypatch.setattr(qms_mod, "get_db_sync", lambda: iter([thread_session.db]))

    def create() -> dict[str, Any]:
        with Session(sync_engine) as db:
            thread_session.db = db
            try:
                row = asyncio.run(
                    qms_mod.quality_metrics_service.track_search_session(
                        session_id=token,
                        user_id=str(owner.id),
                        organization_id=str(owner_org.id),
                        caller_bound=True,
                    )
                )
                return {"session_id": row.session_id, "user_id": row.user_id}
            except Exception as exc:
                return {"error": type(exc).__name__}

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(lambda _: create(), range(2)))

        assert all("error" not in response for response in responses), responses
        assert {response["session_id"] for response in responses} == {derived_id}
        assert {response["user_id"] for response in responses} == {owner.id}
        await db_session.rollback()
        rows = (
            await db_session.scalars(
                select(SearchSession).where(SearchSession.session_id == derived_id)
            )
        ).all()
        assert len(rows) == 1
        assert rows[0].user_id == owner.id
        assert rows[0].organization_id == owner_org.id
        foreign = await db_session.scalar(
            select(SearchSession).where(SearchSession.session_id == token)
        )
        assert foreign is not None
        assert foreign.user_id == foreign_user.id
    finally:
        await db_session.rollback()
        await db_session.execute(
            delete(SearchSession).where(
                SearchSession.session_id.in_([token, derived_id])
            )
        )
        await db_session.commit()
        sync_engine.dispose()


# Mutation verified: disabling the IntegrityError scoped-reread fallback at
# backend/src/api/quality/user_behavior.py:182 makes one request return 500;
# restoring it passes.
# Run from backend/: pytest -q tests/db/test_search_session_attribution.py::test_concurrent_caller_session_creates_one_row_and_both_requests_succeed
async def test_concurrent_caller_session_creates_one_row_and_both_requests_succeed(
    db_session: AsyncSession,
    user_factory: Callable[..., Awaitable[User]],
    organization_factory: Callable[..., Awaitable[Organization]],
    _engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_org = await organization_factory()
    owner = await user_factory(organization=owner_org)
    foreign_org = await organization_factory()
    foreign_user = await user_factory(organization=foreign_org)
    token = f"concurrent-{uuid4()}"
    caller = cast(User, SimpleNamespace(id=owner.id, organization_id=owner_org.id))
    derived_id = ub._caller_session_id(caller, token)
    db_session.add(
        SearchSession(
            session_id=token,
            user_id=foreign_user.id,
            organization_id=foreign_org.id,
        )
    )
    await db_session.commit()

    sync_engine = create_engine(_engine.url.set(drivername="postgresql+psycopg2"))
    barrier = Barrier(2)
    original_add = Session.add

    def synchronized_add(db: Session, instance: Any, _warn: bool = True) -> None:
        if isinstance(instance, SearchSession) and instance.session_id == derived_id:
            barrier.wait(timeout=10)
        original_add(db, instance, _warn=_warn)

    monkeypatch.setattr(Session, "add", synchronized_add)

    def create() -> dict[str, Any]:
        with Session(sync_engine) as db:
            try:
                return ub.create_search_session(
                    session_data={"session_id": token}, current_user=caller, db=db
                )
            except HTTPException as exc:
                return {"status_code": exc.status_code}

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(lambda _: create(), range(2)))

        assert all("status_code" not in response for response in responses), responses
        assert sorted(response["status"] for response in responses) == [
            "created",
            "existing",
        ]
        assert {response["session_id"] for response in responses} == {derived_id}
        await db_session.rollback()
        rows = (
            await db_session.scalars(
                select(SearchSession).where(SearchSession.session_id == derived_id)
            )
        ).all()
        assert len(rows) == 1
        assert rows[0].user_id == owner.id
        assert rows[0].organization_id == owner_org.id
        foreign = await db_session.scalar(
            select(SearchSession).where(SearchSession.session_id == token)
        )
        assert foreign is not None
        assert foreign.user_id == foreign_user.id
    finally:
        await db_session.rollback()
        await db_session.execute(
            delete(SearchSession).where(
                SearchSession.session_id.in_([token, derived_id])
            )
        )
        await db_session.commit()
        sync_engine.dispose()


# Mutation verified: disabling the derived-ID lookup at
# backend/src/services/quality/quality_metrics_service.py:494 makes the
# retry fail on search_sessions_session_id_key; restoring it passes.
# Run from backend/: pytest -q tests/db/test_search_session_attribution.py::test_quality_route_hides_foreign_and_peer_session_id_existence
async def test_quality_route_hides_foreign_and_peer_session_id_existence(
    db_session: AsyncSession,
    user_factory: Callable[..., Awaitable[User]],
    organization_factory: Callable[..., Awaitable[Organization]],
    _engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_org = await organization_factory()
    owner = await user_factory(organization=owner_org)
    foreign_org = await organization_factory()
    foreign_user = await user_factory(organization=foreign_org)
    peer = await user_factory(organization=owner_org)
    tokens = [f"foreign-{uuid4()}", f"peer-{uuid4()}", f"unused-{uuid4()}"]
    query = f"oracle-query-{uuid4()}"
    derived = [
        caller_bound_session_id(str(owner_org.id), str(owner.id), token)
        for token in tokens
    ]
    sync_engine = create_engine(_engine.url.set(drivername="postgresql+psycopg2"))
    try:
        with Session(sync_engine) as session:
            session.add_all(
                [
                    SearchSession(
                        session_id=tokens[0],
                        organization_id=foreign_org.id,
                        user_id=foreign_user.id,
                    ),
                    SearchSession(
                        session_id=tokens[1],
                        organization_id=owner_org.id,
                        user_id=peer.id,
                    ),
                ]
            )
            session.commit()
            monkeypatch.setattr(qms_mod, "get_db_sync", lambda: iter([session]))
            monkeypatch.setattr(
                qms_mod.quality_metrics_service,
                "_process_metrics_background",
                AsyncMock(),
            )
            results = [
                await qm.record_search_metrics(
                    search_response_data={"total_results": 1, "query_time_ms": 1},
                    search_query=query,
                    search_type="semantic",
                    session_id=token,
                    current_user=owner,
                    db=session,
                )
                for token in tokens
            ]
            retry_results = [
                await qm.record_search_metrics(
                    search_response_data={"total_results": 1, "query_time_ms": 1},
                    search_query=query,
                    search_type="semantic",
                    session_id=token,
                    current_user=owner,
                    db=session,
                )
                for token in tokens
            ]

        assert all(result for result in results)
        assert all(result for result in retry_results)
        for token, expected_org, expected_user in (
            (tokens[0], foreign_org.id, foreign_user.id),
            (tokens[1], owner_org.id, peer.id),
        ):
            original = await db_session.scalar(
                select(SearchSession).where(SearchSession.session_id == token)
            )
            assert original is not None
            assert original.organization_id == expected_org
            assert original.user_id == expected_user
            assert original.search_count == 0

        for token in derived:
            owned = await db_session.scalar(
                select(SearchSession).where(SearchSession.session_id == token)
            )
            assert owned is not None
            assert owned.organization_id == owner_org.id
            assert owned.user_id == owner.id
            assert owned.search_count == 2
            events = (
                await db_session.scalars(
                    select(SearchEvent).where(SearchEvent.session_id == owned.id)
                )
            ).all()
            assert len(events) == 2
            assert all(event.user_id == owner.id for event in events)
            assert all(event.organization_id == owner_org.id for event in events)
    finally:
        await db_session.rollback()
        await db_session.execute(
            delete(QualityMetric).where(QualityMetric.query == query)
        )
        for token in [*tokens[:2], *derived]:
            session_pk = await db_session.scalar(
                select(SearchSession.id).where(SearchSession.session_id == token)
            )
            if session_pk is not None:
                await db_session.execute(
                    delete(SearchEvent).where(SearchEvent.session_id == session_pk)
                )
                await db_session.execute(
                    delete(SearchSession).where(SearchSession.id == session_pk)
                )
        await db_session.commit()
        sync_engine.dispose()
