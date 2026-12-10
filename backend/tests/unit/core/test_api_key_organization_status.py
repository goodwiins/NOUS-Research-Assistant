"""API keys must stop working when their organization loses access."""

from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from src.core.api_key_auth import APIKey, generate_api_key, get_api_key_data
from src.models.base import Base
from src.models.organization import Organization

pytestmark = pytest.mark.unit

SEARCH_PATH = "/api/v1/search/authenticated/hybrid"


@pytest.fixture
async def key_session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(
            Base.metadata.create_all,
            tables=[Organization.__table__, APIKey.__table__],
        )
    async with AsyncSession(engine, expire_on_commit=False) as session:
        yield session
    await engine.dispose()


async def _seed_key(session: AsyncSession, org_state: str) -> tuple[str, str, str]:
    raw_key, key_hash = generate_api_key()
    org_id = uuid4()
    if org_state != "unscoped":
        await session.execute(
            Organization.__table__.insert().values(
                id=org_id,
                name=f"org-{org_id}",
                storage_limit_bytes=1024,
                is_active=True,
                is_deleted=False,
            )
        )
    key_id = f"key-{org_id}"
    key_organization_id: str | None = str(org_id)
    if org_state == "unscoped":
        key_organization_id = None
    elif org_state == "malformed":
        key_organization_id = "not-a-uuid"
    await session.execute(
        APIKey.__table__.insert().values(
            id=key_id,
            name="Search key",
            key_hash=key_hash,
            key_prefix=raw_key[:8],
            is_active=True,
            rate_limit_per_hour=100,
            usage_count=0,
            organization_id=key_organization_id,
            allowed_endpoints='["/api/v1/search/authenticated/hybrid"]',
        )
    )
    await session.commit()

    # The key remains active while the organization changes state.
    if org_state == "inactive":
        await session.execute(
            Organization.__table__.update()
            .where(Organization.id == org_id)
            .values(is_active=False)
        )
    elif org_state == "deleted":
        await session.execute(
            Organization.__table__.update()
            .where(Organization.id == org_id)
            .values(is_deleted=True)
        )
    elif org_state == "missing":
        await session.execute(
            Organization.__table__.delete().where(Organization.id == org_id)
        )
    await session.commit()
    return raw_key, key_id, str(org_id)


def _request() -> Request:
    request = MagicMock(spec=Request)
    request.client.host = "127.0.0.1"
    request.url.path = SEARCH_PATH
    return request


@pytest.mark.parametrize(
    "org_state", ["inactive", "missing", "deleted", "unscoped", "malformed"]
)
async def test_key_denied_when_organization_unavailable(
    key_session: AsyncSession, org_state: str
) -> None:
    raw_key, key_id, _ = await _seed_key(key_session, org_state)
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=raw_key)

    with patch("src.core.api_key_auth.api_key_auth") as auth:
        auth.check_rate_limit = AsyncMock(return_value=True)
        auth.track_usage = AsyncMock()
        with pytest.raises(HTTPException) as exc_info:
            await get_api_key_data(_request(), credentials, key_session)

        assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
        auth.check_rate_limit.assert_not_awaited()
        auth.track_usage.assert_not_awaited()

    usage_count = await key_session.scalar(
        select(APIKey.usage_count).where(APIKey.id == key_id)
    )
    assert usage_count == 0
    assert (
        await key_session.scalar(select(APIKey.is_active).where(APIKey.id == key_id))
        is True
    )


async def test_active_organization_key_still_searches(
    key_session: AsyncSession,
) -> None:
    raw_key, key_id, org_id = await _seed_key(key_session, "active")
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=raw_key)

    with patch.object(key_session, "scalar", wraps=key_session.scalar) as scalar_lookup:
        with patch("src.core.api_key_auth.api_key_auth") as auth:
            auth.check_rate_limit = AsyncMock(return_value=True)
            auth.track_usage = AsyncMock()
            data, endpoint = await get_api_key_data(
                _request(), credentials, key_session
            )

            auth.check_rate_limit.assert_awaited_once_with(key_id, 100)
            auth.track_usage.assert_awaited_once_with(key_id, SEARCH_PATH)

        # The PostgreSQL UUID column must receive a parsed UUID bind value.
        assert scalar_lookup.await_args is not None
        statement = scalar_lookup.await_args.args[0]
        bound_values = statement.compile(dialect=postgresql.dialect()).params
        assert any(isinstance(value, UUID) for value in bound_values.values())

    assert data.organization_id == org_id
    assert endpoint == SEARCH_PATH
    usage_count = await key_session.scalar(
        select(APIKey.usage_count).where(APIKey.id == key_id)
    )
    assert usage_count == 1
