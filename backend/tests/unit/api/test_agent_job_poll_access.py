"""Job polling rechecks live workspace access before exposing cached results."""

import uuid
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from src.api.agent.execute import JobStatusResponse, get_job_status
from src.models.user import User

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _user() -> User:
    return cast(User, SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4()))


def _job(user: User, thread_id: str | None) -> dict[str, Any]:
    return {
        "status": "completed",
        "user_id": str(user.id),
        "organization_id": str(user.organization_id),
        "thread_id": thread_id,
        "request": {"thread_id": thread_id},
        "result": {"message": {"content": "private workspace answer"}},
    }


async def _poll(
    user: User, job: dict[str, Any], *, accessible: bool = True
) -> tuple[JobStatusResponse, AsyncMock]:
    db = AsyncMock()
    with (
        patch(
            "src.services.agent.job_store.get_job_for_poll",
            new=AsyncMock(return_value=job),
        ),
        patch(
            "src.services.threads.workspace_access.get_thread_lean",
            new=AsyncMock(return_value=object() if accessible else None),
        ) as access,
    ):
        response = await get_job_status(str(uuid.uuid4()), current_user=user, db=db)
    return response, access


async def test_cached_result_requires_current_thread_access() -> None:
    user = _user()
    thread_id = str(uuid.uuid4())
    response, access = await _poll(user, _job(user, thread_id))
    assert response.result is not None
    assert response.result["message"]["content"] == "private workspace answer"
    access.assert_awaited_once()
    assert access.await_args is not None
    assert access.await_args.args[1:] == (uuid.UUID(thread_id), user.id)

    with pytest.raises(HTTPException) as exc:
        await _poll(user, _job(user, thread_id), accessible=False)
    assert exc.value.status_code == 404


async def test_threadless_job_does_not_need_workspace_lookup() -> None:
    user = _user()
    response, access = await _poll(user, _job(user, None))
    assert response.status.value == "completed"
    access.assert_not_awaited()


@pytest.mark.parametrize(
    "mutation",
    [
        lambda job: job.pop("thread_id"),
        lambda job: job.update(thread_id="not-a-uuid"),
        lambda job: job.update(organization_id="different-org"),
        lambda job: job.pop("organization_id"),
        lambda job: job["request"].update(thread_id=None),
    ],
)
async def test_missing_or_corrupt_binding_fails_closed(
    mutation: Callable[[dict[str, Any]], object],
) -> None:
    user = _user()
    job = _job(user, str(uuid.uuid4()))
    mutation(job)
    with pytest.raises(HTTPException) as exc:
        await _poll(user, job)
    assert exc.value.status_code == 404


async def test_durable_fallback_rechecks_thread_access() -> None:
    user = _user()
    thread_id = uuid.uuid4()
    run = SimpleNamespace(
        status="completed",
        error=None,
        thread_id=thread_id,
        poll_thread_id=thread_id,
        poll_binding_known=True,
    )
    with (
        patch(
            "src.services.agent.job_store.get_job_for_poll",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.services.agent.job_store.get_job_fresh",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.services.agent.agent_run_service.get_run_fallback",
            new=AsyncMock(return_value=run),
        ),
        patch(
            "src.services.threads.workspace_access.get_thread_lean",
            new=AsyncMock(return_value=None),
        ) as access,
        pytest.raises(HTTPException) as exc,
    ):
        await get_job_status(str(uuid.uuid4()), current_user=user, db=AsyncMock())
    assert exc.value.status_code == 404
    access.assert_awaited_once()


@pytest.mark.parametrize(
    "live_thread_id,binding_known,accessible,expected_status",
    [
        (None, True, False, 404),  # FK cleared by hard purge; binding survives
        (None, True, True, 200),  # genuinely threadless run
        (None, False, True, 404),  # legacy NULL has unknown provenance
    ],
)
async def test_durable_fallback_distinguishes_purge_from_threadless(
    live_thread_id: uuid.UUID | None,
    binding_known: bool,
    accessible: bool,
    expected_status: int,
) -> None:
    user = _user()
    poll_thread_id = uuid.uuid4() if not accessible else None
    run = SimpleNamespace(
        status="completed",
        error="private error" if poll_thread_id else None,
        thread_id=live_thread_id,
        poll_thread_id=poll_thread_id,
        poll_binding_known=binding_known,
    )
    with (
        patch(
            "src.services.agent.job_store.get_job_for_poll",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.services.agent.job_store.get_job_fresh",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.services.agent.agent_run_service.get_run_fallback",
            new=AsyncMock(return_value=run),
        ),
        patch(
            "src.services.threads.workspace_access.get_thread_lean",
            new=AsyncMock(return_value=None),
        ) as access,
    ):
        if expected_status == 404:
            with pytest.raises(HTTPException) as exc:
                await get_job_status(
                    str(uuid.uuid4()), current_user=user, db=AsyncMock()
                )
            assert exc.value.status_code == 404
        else:
            response = await get_job_status(
                str(uuid.uuid4()), current_user=user, db=AsyncMock()
            )
            assert response.status.value == "completed"
    if poll_thread_id:
        access.assert_awaited_once()
    else:
        access.assert_not_awaited()
