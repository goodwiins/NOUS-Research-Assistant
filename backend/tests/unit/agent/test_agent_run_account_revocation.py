"""Account cleanup must stop detached agent jobs before the next effect."""

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.models.user import User
from src.services.agent import agent_execution_service as service
from src.services.agent.schemas import AgentExecuteRequest
from src.shared.enums import JobStatus

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture
async def actor_sessions() -> AsyncIterator[tuple[async_sessionmaker, UUID]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    user_id = uuid4()
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "CREATE TABLE users (id CHAR(36) PRIMARY KEY, "
                "is_active BOOLEAN NOT NULL, is_deleted BOOLEAN NOT NULL)"
            )
        )
        await connection.execute(
            text(
                "INSERT INTO users (id, is_active, is_deleted) "
                "VALUES (:id, true, false)"
            ),
            {"id": str(user_id)},
        )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    yield sessions, user_id
    await engine.dispose()


async def _delete_user(sessions: async_sessionmaker, user_id: UUID) -> None:
    async with sessions() as db:
        await db.execute(
            text("UPDATE users SET is_deleted = true WHERE id = :id"),
            {"id": str(user_id)},
        )
        await db.commit()


def _request() -> AgentExecuteRequest:
    return cast(
        AgentExecuteRequest,
        AgentExecuteRequest.model_validate(
            {
                "messages": [{"role": "user", "content": "run the model"}],
                "page_context": {"type": "unknown"},
            }
        ),
    )


async def test_background_job_deleted_before_start_has_no_message_or_graph(
    actor_sessions: tuple[async_sessionmaker, UUID],
) -> None:
    sessions, user_id = actor_sessions
    await _delete_user(sessions, user_id)
    actor = cast(User, SimpleNamespace(id=user_id, organization_id=None))
    persist = AsyncMock()
    resolve = AsyncMock()
    publish = AsyncMock()
    with (
        patch.object(service, "AsyncSessionLocal", sessions),
        patch.object(service, "_resolve_thread", resolve),
        patch.object(service, "_persist_user_message", persist),
        patch.object(service, "_publish_producer_status", publish),
    ):
        with pytest.raises(asyncio.CancelledError):
            await service._run_agent_graph(str(uuid4()), _request(), actor)
    resolve.assert_not_awaited()
    persist.assert_not_awaited()
    assert publish.await_args is not None
    assert publish.await_args.args[1]["status"] is JobStatus.CANCELLED


async def test_cleanup_between_thread_resolution_and_user_write_stops_run(
    actor_sessions: tuple[async_sessionmaker, UUID],
) -> None:
    sessions, user_id = actor_sessions
    actor = cast(User, SimpleNamespace(id=user_id, organization_id=None))
    thread_id = uuid4()
    persist = AsyncMock()
    publish = AsyncMock()

    async def resolve_then_delete(*_args: object) -> tuple[SimpleNamespace, None]:
        await _delete_user(sessions, user_id)
        return SimpleNamespace(id=thread_id), None

    with (
        patch.object(service, "AsyncSessionLocal", sessions),
        patch.object(service, "_resolve_thread", resolve_then_delete),
        patch.object(service, "_persist_user_message", persist),
        patch.object(service, "_publish_producer_status", publish),
    ):
        with pytest.raises(asyncio.CancelledError):
            await service._run_agent_graph(str(uuid4()), _request(), actor)
    persist.assert_not_awaited()
    assert publish.await_args is not None
    assert publish.await_args.args[1]["status"] is JobStatus.CANCELLED


async def test_mid_run_cleanup_cancels_paused_graph_before_next_step(
    actor_sessions: tuple[async_sessionmaker, UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions, user_id = actor_sessions
    actor = cast(User, SimpleNamespace(id=user_id, organization_id=None))
    started = asyncio.Event()
    next_step = asyncio.Event()
    cancelled = asyncio.Event()
    after_pause = AsyncMock()

    async def graph_run(*_args: object, **_kwargs: object) -> dict:
        started.set()
        try:
            await next_step.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        await after_pause()
        return {}

    monkeypatch.setattr(service, "_CANCELLATION_POLL_SECONDS", 0.01)
    graph = SimpleNamespace(ainvoke=graph_run)
    with (
        patch.object(service, "AsyncSessionLocal", sessions),
        patch(
            "src.services.agent.agent_run_service.is_run_cancellation_requested",
            AsyncMock(return_value=False),
        ),
    ):
        task = asyncio.create_task(
            service._invoke_graph_with_cancellation_monitor(
                graph, {}, {}, str(uuid4()), actor
            )
        )
        await asyncio.wait_for(started.wait(), 1)
        await _delete_user(sessions, user_id)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
    assert cancelled.is_set()
    after_pause.assert_not_awaited()


async def test_deleted_actor_cannot_persist_assistant_after_graph_returns(
    actor_sessions: tuple[async_sessionmaker, UUID],
) -> None:
    sessions, user_id = actor_sessions
    await _delete_user(sessions, user_id)
    persist = AsyncMock()
    with (
        patch.object(service, "AsyncSessionLocal", sessions),
        patch.object(service, "_persist_assistant_message", persist),
    ):
        with pytest.raises(asyncio.CancelledError):
            await service._persist_assistant_message_safe(
                thread_id=str(uuid4()),
                content="private answer",
                model_name=None,
                tool_executions_out=None,
                required=True,
                user_id=user_id,
            )
    persist.assert_not_awaited()


async def test_failed_actor_check_cannot_fall_through_user_write_retry() -> None:
    actor = cast(User, SimpleNamespace(id=uuid4()))
    persist = AsyncMock()
    with (
        patch.object(
            service,
            "is_live_agent_actor",
            AsyncMock(side_effect=RuntimeError("database unavailable")),
        ),
        patch.object(service, "_persist_user_message", persist),
    ):
        with pytest.raises(RuntimeError, match="database unavailable"):
            await service._persist_user_message_guarded(
                AsyncMock(), actor, _request(), require_live_actor=True
            )
    persist.assert_not_awaited()
