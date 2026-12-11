"""Exercise search-session attribution against real PostgreSQL UUID columns."""

from typing import Awaitable, Callable
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import Session

from src.api.quality import quality_metrics as qm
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
            select(SearchSession).where(SearchSession.session_id == route_session_id)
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
        for token in (session_id, route_session_id):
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
