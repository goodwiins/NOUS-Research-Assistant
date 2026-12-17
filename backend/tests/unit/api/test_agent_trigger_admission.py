"""Trigger enqueue admission must reserve a slot before external dispatch."""

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from src.api.agent import execute
from src.services.agent.schemas import AgentExecuteRequest


@pytest.mark.asyncio
async def test_trigger_admission_uses_atomic_per_user_enqueue_bucket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limiter = SimpleNamespace(is_allowed=AsyncMock(side_effect=[True, False]))
    turn_limiter = SimpleNamespace(check_rate_limit=AsyncMock(return_value=(True, 0)))
    monkeypatch.setattr(execute, "_agent_trigger_enqueue_limiter", limiter)
    monkeypatch.setattr(execute, "_agent_rate_limiter", turn_limiter)
    user = cast(Any, SimpleNamespace(id=uuid4()))
    request = AgentExecuteRequest.model_validate(
        {"messages": [{"role": "user", "content": "Explain this"}]}
    )

    response = await execute.admit_trigger_agent_run(request, current_user=user)
    assert response.status_code == 204
    with pytest.raises(HTTPException) as denied:
        await execute.admit_trigger_agent_run(request, current_user=user)
    assert denied.value.status_code == 429
    assert limiter.is_allowed.await_count == 2
    assert turn_limiter.check_rate_limit.await_count == 2
    assert all(
        call.args == (str(user.id),)
        and call.kwargs == {"prefix": execute._AGENT_TRIGGER_ENQUEUE_PREFIX}
        for call in limiter.is_allowed.await_args_list
    )


@pytest.mark.asyncio
async def test_trigger_admission_rejects_exhausted_shared_turn_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enqueue_limiter = SimpleNamespace(is_allowed=AsyncMock())
    turn_limiter = SimpleNamespace(check_rate_limit=AsyncMock(return_value=(False, 8)))
    monkeypatch.setattr(execute, "_agent_trigger_enqueue_limiter", enqueue_limiter)
    monkeypatch.setattr(execute, "_agent_rate_limiter", turn_limiter)

    with pytest.raises(HTTPException) as denied:
        await execute.admit_trigger_agent_run(
            AgentExecuteRequest.model_validate(
                {"messages": [{"role": "user", "content": "Explain this"}]}
            ),
            current_user=cast(Any, SimpleNamespace(id=uuid4())),
        )
    assert denied.value.status_code == 429
    enqueue_limiter.is_allowed.assert_not_awaited()
