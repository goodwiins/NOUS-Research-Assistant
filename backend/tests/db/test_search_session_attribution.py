"""Exercise search-session attribution against real PostgreSQL UUID columns."""

from typing import Awaitable, Callable
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import Session

from src.models.organization import Organization
from src.models.quality_metrics import SearchSession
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

            with pytest.raises(ValueError, match="another user"):
                await qms_mod.quality_metrics_service.track_search_session(
                    session_id=session_id,
                    user_id=str(peer.id),
                    organization_id=str(owner.organization_id),
                )

        stored = await db_session.scalar(
            select(SearchSession).where(SearchSession.session_id == session_id)
        )
        assert stored is not None
        assert stored.user_id == owner.id
        assert stored.organization_id == owner.organization_id
    finally:
        await db_session.rollback()
        await db_session.execute(
            delete(SearchSession).where(SearchSession.session_id == session_id)
        )
        await db_session.commit()
        sync_engine.dispose()
