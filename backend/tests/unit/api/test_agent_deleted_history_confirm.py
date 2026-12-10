"""A deletion invalidates saved confirmations without consuming their tool state."""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from src.api.agent import streaming as streaming_mod
from src.api.agent.execute import (
    AgentExecuteRequest,
    AgentMessage,
    ConfirmationRequest,
    confirm_agent_action,
)
from src.models.user import User
from src.services.agent import agent_execution_service as aes
from src.shared.enums import JobStatus

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("history_current", [False, True])
async def test_job_confirm_checks_history_before_claim(
    history_current: bool,
) -> None:
    user = cast(User, SimpleNamespace(id=uuid4(), organization_id=uuid4()))
    thread_id = str(uuid4())
    job_id = str(uuid4())
    job = {
        "status": JobStatus.AWAITING_CONFIRMATION.value,
        "user_id": str(user.id),
        "request": AgentExecuteRequest(
            messages=[AgentMessage(role="user", content="ask")],
            thread_id=thread_id,
        ).model_dump(),
    }
    db = AsyncMock()
    claim = AsyncMock(return_value=True)
    background = MagicMock()
    with (
        patch("src.api.agent.execute._enforce_rate_limit", new=AsyncMock()),
        patch(
            "src.services.agent.job_store.get_job_fresh",
            new=AsyncMock(return_value=job),
        ),
        patch(
            "src.api.agent.execute._resolve_thread",
            new=AsyncMock(return_value=(SimpleNamespace(id=thread_id), "conv")),
        ),
        patch(
            "src.api.agent.execute.confirmation_checkpoint_is_current",
            new=AsyncMock(return_value=history_current),
        ) as history_check,
        patch("src.api.agent.execute.claim_awaiting_run_for_confirmation", new=claim),
        patch(
            "src.services.agent.job_store.compare_and_set_status",
            new=AsyncMock(return_value="claimed"),
        ),
    ):
        if history_current:
            response = await confirm_agent_action(
                job_id,
                ConfirmationRequest(confirmed=True, approval_id="a" * 64),
                background,
                current_user=user,
                db=db,
            )
            assert response["status"] is JobStatus.RUNNING
            claim.assert_awaited_once()
            background.add_task.assert_called_once()
        else:
            with pytest.raises(HTTPException) as exc:
                await confirm_agent_action(
                    job_id,
                    ConfirmationRequest(confirmed=True, approval_id="a" * 64),
                    background,
                    current_user=user,
                    db=db,
                )
            assert exc.value.status_code == 409
            assert exc.value.detail == aes.CONFIRM_HISTORY_CHANGED_MESSAGE
            claim.assert_not_awaited()
            background.add_task.assert_not_called()
    history_check.assert_awaited_once()


async def test_background_resume_stops_if_deletion_commits_after_route_check() -> None:
    """The route may pass, then deletion wins before the claimed task runs."""
    user = cast(User, SimpleNamespace(id=uuid4(), organization_id=uuid4()))
    thread_id = str(uuid4())
    job_id = str(uuid4())
    request = AgentExecuteRequest(
        messages=[AgentMessage(role="user", content="ask")], thread_id=thread_id
    )
    job = {"request": request.model_dump()}
    run = SimpleNamespace(
        job_id=job_id,
        thread_id=thread_id,
        status=JobStatus.RUNNING.value,
        run_metadata={"approval_id": "a" * 64},
    )
    snapshot = SimpleNamespace(
        values={"user_id": str(user.id), "messages": ["saved-tool-state"]},
        tasks=(SimpleNamespace(interrupts=["approval"]),),
        config={"configurable": {"checkpoint_id": "saved-interrupt"}},
    )
    graph = SimpleNamespace(aget_state=AsyncMock(return_value=snapshot))
    graph.ainvoke = AsyncMock()
    db = AsyncMock()
    session = AsyncMock()
    session.__aenter__.return_value = db
    publish = AsyncMock()

    with (
        patch.object(aes, "AsyncSessionLocal", return_value=session),
        patch.object(aes, "_get_job", return_value=job),
        patch.object(aes, "get_run", new=AsyncMock(return_value=run)),
        patch.object(
            aes, "_resolve_thread", new=AsyncMock(return_value=(object(), "conv"))
        ),
        patch.object(aes, "require_approval", return_value=SimpleNamespace()),
        patch.object(
            aes, "confirmation_history_is_current", new=AsyncMock(return_value=False)
        ) as history_check,
        patch.object(aes, "_publish_producer_status", new=publish),
        patch.object(
            aes,
            "_get_schemas",
            return_value={
                "AgentExecuteRequest": AgentExecuteRequest,
                "ToolExecutionResponse": object,
                "AgentExecuteResponse": object,
                "AgentMessage": AgentMessage,
            },
        ),
        patch(
            "src.services.agent.checkpointer.get_checkpointer",
            new=AsyncMock(return_value=object()),
        ),
        patch(
            "src.services.agent.memory.get_memory_store",
            new=AsyncMock(return_value=object()),
        ),
        patch("src.services.agent.graph.compile_agent_graph", return_value=graph),
    ):
        await aes._resume_agent_graph(job_id, True, user, approval_id="a" * 64)

    history_check.assert_awaited_once_with(db, thread_id, snapshot)
    publish.assert_awaited_once()
    assert publish.await_args is not None
    assert publish.await_args.args[1] == {
        "status": JobStatus.FAILED,
        "error": aes.CONFIRM_HISTORY_CHANGED_MESSAGE,
    }
    assert publish.await_args.kwargs["thread_id"] == thread_id
    graph.ainvoke.assert_not_awaited()
    assert snapshot.values["messages"] == ["saved-tool-state"]


async def test_stream_confirm_refuses_deleted_history_before_claim() -> None:
    thread_id = str(uuid4())
    user = cast(User, SimpleNamespace(id=uuid4(), organization_id=uuid4()))
    snapshot = SimpleNamespace(
        values={
            "user_id": str(user.id),
            "messages": ["saved-tool-state"],
            "pending_confirmation": {"operation": "saved"},
        },
        tasks=(SimpleNamespace(interrupts=["approval"]),),
        config={"configurable": {"checkpoint_id": "saved-interrupt"}},
    )
    graph = SimpleNamespace(aget_state=AsyncMock(return_value=snapshot))
    graph.astream_events = MagicMock()
    claim = AsyncMock(return_value=True)
    db = AsyncMock()
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
    body = SimpleNamespace(
        thread_id=thread_id, confirmed=True, model="", approval_id="a" * 64
    )

    with (
        patch("src.services.agent.checkpointer.get_checkpointer", new=AsyncMock()),
        patch("src.services.agent.memory.get_memory_store", new=AsyncMock()),
        patch("src.services.agent.graph.compile_agent_graph", return_value=graph),
        patch.object(streaming_mod, "AsyncSessionLocal", return_value=db),
        patch.object(
            streaming_mod,
            "_resolve_thread",
            new=AsyncMock(return_value=(SimpleNamespace(id=thread_id), "conv")),
        ),
        patch.object(
            streaming_mod,
            "get_active_run_for_thread",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    job_id="run-1", user_message_id=None, client_message_id=None
                )
            ),
        ),
        patch.object(
            aes, "confirmation_history_is_current", new=AsyncMock(return_value=False)
        ),
        patch.object(streaming_mod, "claim_awaiting_run_for_confirmation", new=claim),
    ):
        frames = [
            frame
            async for frame in streaming_mod.stream_confirm_event_generator(
                body, request, user
            )
        ]

    assert any(aes.CONFIRM_HISTORY_CHANGED_MESSAGE in frame for frame in frames)
    claim.assert_not_awaited()
    graph.astream_events.assert_not_called()
    assert snapshot.values["pending_confirmation"] == {"operation": "saved"}


async def test_stream_confirm_releases_claim_if_deletion_wins_after_first_check() -> (
    None
):
    thread_id = str(uuid4())
    user = cast(User, SimpleNamespace(id=uuid4(), organization_id=uuid4()))
    snapshot = SimpleNamespace(
        values={
            "user_id": str(user.id),
            "messages": ["saved-tool-state"],
            "pending_confirmation": {"operation": "saved"},
            "page_context": {},
        },
        tasks=(SimpleNamespace(interrupts=["approval"]),),
        config={"configurable": {"checkpoint_id": "saved-interrupt"}},
    )
    graph = SimpleNamespace(aget_state=AsyncMock(return_value=snapshot))
    graph.astream_events = MagicMock()
    db = AsyncMock()
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
    body = SimpleNamespace(
        thread_id=thread_id, confirmed=True, model="", approval_id="a" * 64
    )
    claim = AsyncMock(return_value=True)
    release = AsyncMock(return_value=True)
    history_check = AsyncMock(side_effect=[True, False])
    release_local = MagicMock()

    with (
        patch("src.services.agent.checkpointer.get_checkpointer", new=AsyncMock()),
        patch("src.services.agent.memory.get_memory_store", new=AsyncMock()),
        patch("src.services.agent.graph.compile_agent_graph", return_value=graph),
        patch.object(streaming_mod, "AsyncSessionLocal", return_value=db),
        patch.object(
            streaming_mod,
            "_resolve_thread",
            new=AsyncMock(return_value=(SimpleNamespace(id=thread_id), "conv")),
        ),
        patch.object(
            streaming_mod,
            "get_active_run_for_thread",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    job_id="run-1", user_message_id=None, client_message_id=None
                )
            ),
        ),
        patch.object(aes, "confirmation_history_is_current", new=history_check),
        patch.object(streaming_mod, "require_approval", return_value=SimpleNamespace()),
        patch.object(streaming_mod, "claim_awaiting_run_for_confirmation", new=claim),
        patch.object(streaming_mod, "release_confirmation_claim", new=release),
        patch.object(
            streaming_mod,
            "process_local_confirmation_coordination_allowed",
            return_value=True,
        ),
        patch.object(streaming_mod, "_acquire_local_confirm_claim", return_value=True),
        patch.object(streaming_mod, "_release_local_confirm_claim", new=release_local),
        patch(
            "src.services.agent.job_store.get_redis", new=AsyncMock(return_value=None)
        ),
        patch(
            "src.services.agent.runtime_snapshot.hydrate_runtime_state_from_snapshot",
            new=AsyncMock(return_value={}),
        ),
    ):
        frames = [
            frame
            async for frame in streaming_mod.stream_confirm_event_generator(
                body, request, user
            )
        ]

    assert history_check.await_count == 2
    claim.assert_awaited_once()
    release.assert_awaited_once()
    release_local.assert_called_once()
    graph.astream_events.assert_not_called()
    assert any(aes.CONFIRM_HISTORY_CHANGED_MESSAGE in frame for frame in frames)
    assert snapshot.values["pending_confirmation"] == {"operation": "saved"}
