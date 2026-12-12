"""Authorization regressions for threadless SSE confirmation checkpoints."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, Callable
from unittest.mock import AsyncMock, Mock, patch

import pytest

from src.api.agent import streaming
from src.services.agent.agent_execution_service import AgentThreadResolutionError
from src.services.agent.agent_run_service import ActiveUserRunLimit
from src.services.agent.confirmation_service import ApprovalExpired, pending_approval
from tests.utils.agent_stream import frames_of_type, sse_data, sse_event_name

pytestmark = pytest.mark.unit

CHECKPOINT_THREAD_ID = "11111111-1111-4111-8111-111111111111"


def _snapshot(
    *,
    user_id: str | None = "user-1",
    thread_persistence: str | None = "ephemeral",
    pending: bool = True,
    checkpoint_id: str | None = "ephemeral-checkpoint-1",
    state_thread_id: str = "",
    answer: str = "",
) -> SimpleNamespace:
    values: dict[str, Any] = {
        "page_context": {"type": "general"},
        "user_id": user_id,
        "thread_id": state_thread_id,
        "messages": ([SimpleNamespace(type="ai", content=answer)] if answer else []),
        "tool_executions": [],
        "retrieved_contexts": [],
        "plan": [],
    }
    if thread_persistence is not None:
        values["thread_persistence"] = thread_persistence
    tasks = (
        (
            SimpleNamespace(
                interrupts=(
                    SimpleNamespace(id="test-interrupt", value={"message": "Approve?"}),
                )
            ),
        )
        if pending
        else ()
    )
    config = (
        {"configurable": {"checkpoint_id": checkpoint_id}}
        if checkpoint_id is not None
        else {}
    )
    return SimpleNamespace(values=values, tasks=tasks, config=config)


class _EphemeralConfirmGraph:
    def __init__(self, initial: SimpleNamespace, final: SimpleNamespace) -> None:
        self._snapshots = [initial, final]
        self.resumed = False

    async def aget_state(self, _config: Any) -> SimpleNamespace:
        return self._snapshots[1 if self.resumed else 0]

    async def astream_events(
        self, *_args: Any, **_kwargs: Any
    ) -> AsyncIterator[dict[str, Any]]:
        self.resumed = True
        yield {
            "event": "on_chat_model_stream",
            "name": "llm_node",
            "metadata": {"langgraph_node": "llm_node"},
            "data": {"chunk": SimpleNamespace(content="confirmed")},
        }


async def _run_confirm(
    graph: _EphemeralConfirmGraph,
    *,
    claim_winner: bool = True,
    reserve: Any = None,
    finish: Any = None,
    on_frame: Callable[[str], None] | None = None,
) -> list[str]:
    try:
        approval = pending_approval(
            graph._snapshots[0],
            thread_id=CHECKPOINT_THREAD_ID,
            run_id=None,
            user_id="user-1",
        )
    except ApprovalExpired:
        approval = None
    body = SimpleNamespace(
        thread_id=CHECKPOINT_THREAD_ID,
        confirmed=True,
        model="gpt-5",
        approval_id=approval.approval_id if approval else "a" * 64,
    )
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
    current_user = Mock(id="user-1", organization_id="org-1")
    fake_db = AsyncMock()
    fake_db.close = AsyncMock()

    with (
        patch(
            "src.services.agent.observability.configure_langsmith",
            return_value=None,
        ),
        patch(
            "src.services.agent.checkpointer.get_checkpointer",
            new=AsyncMock(return_value=object()),
        ),
        patch(
            "src.services.agent.checkpointer.reset_checkpointer",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.services.agent.memory.get_memory_store",
            new=AsyncMock(return_value=object()),
        ),
        patch(
            "src.services.agent.graph.compile_agent_graph",
            return_value=graph,
        ),
        patch.object(streaming, "AsyncSessionLocal", return_value=fake_db),
        patch.object(
            streaming,
            "start_ephemeral_stream_run",
            new=reserve
            or AsyncMock(return_value="eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"),
        ),
        patch.object(
            streaming, "finish_ephemeral_stream_run", new=finish or AsyncMock()
        ),
        # A proven ephemeral checkpoint has no durable Thread or checkpoint-
        # owned AgentRun. Its separate capacity row never authorizes a resume.
        patch.object(
            streaming,
            "_resolve_thread",
            new=AsyncMock(side_effect=AgentThreadResolutionError("Thread not found")),
        ),
        patch.object(
            streaming,
            "get_active_run_for_thread",
            new=AsyncMock(side_effect=AssertionError("ephemeral run is not durable")),
        ),
        patch.object(
            streaming,
            "claim_awaiting_run_for_confirmation",
            new=AsyncMock(side_effect=AssertionError("ephemeral run has no DB claim")),
        ),
        patch.object(streaming, "_finalize_run_id", new=AsyncMock(return_value=True)),
        patch.object(
            streaming,
            "_latest_user_client_message_id",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            streaming._jobs_mod,
            "_persist_assistant_message_safe",
            new=AsyncMock(
                side_effect=AssertionError("ephemeral answer has no durable thread")
            ),
        ),
        patch(
            "src.services.agent.job_store.get_redis",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            streaming,
            "process_local_confirmation_coordination_allowed",
            return_value=True,
        ),
        patch.object(
            streaming,
            "_acquire_local_confirm_claim",
            return_value=claim_winner,
        ),
        patch.object(
            streaming._stream_buffer,
            "stream_id_for_run",
            new=AsyncMock(return_value=None),
        ),
    ):
        frames = []
        async for frame in streaming.stream_confirm_event_generator(
            body, request, current_user
        ):
            frames.append(frame)
            if on_frame is not None:
                on_frame(frame)
        return frames


@pytest.mark.asyncio
async def test_owned_pending_ephemeral_checkpoint_can_resume_without_db_thread() -> (
    None
):
    """Only the server-authored ephemeral marker admits a threadless resume."""
    graph = _EphemeralConfirmGraph(
        _snapshot(),
        _snapshot(pending=False, answer="confirmed"),
    )

    frames = await _run_confirm(graph)

    assert graph.resumed is True
    assert frames_of_type(frames, "token")
    assert frames_of_type(frames, "done")
    assert not frames_of_type(frames, "error")


@pytest.mark.asyncio
async def test_ephemeral_confirmation_slot_is_released_before_done_frame() -> None:
    finish = AsyncMock()
    seen_done = False

    def on_frame(frame: str) -> None:
        nonlocal seen_done
        if sse_event_name(frame) == "done":
            seen_done = True
            finish.assert_awaited_once()

    graph = _EphemeralConfirmGraph(
        _snapshot(), _snapshot(pending=False, answer="confirmed")
    )
    await _run_confirm(graph, finish=finish, on_frame=on_frame)
    assert seen_done


@pytest.mark.asyncio
async def test_ephemeral_confirmation_cancellation_during_reservation_releases_slot() -> (
    None
):
    """The committed reservation id survives cancellation during its ACK."""
    reservation_started = asyncio.Event()
    commit_finished = asyncio.Event()
    finish = AsyncMock()
    run_id = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"

    async def reserve(*_args: Any, **_kwargs: Any) -> str:
        reservation_started.set()
        await commit_finished.wait()
        return run_id

    graph = _EphemeralConfirmGraph(
        _snapshot(), _snapshot(pending=False, answer="should not run")
    )
    confirm_task = asyncio.create_task(
        _run_confirm(graph, reserve=reserve, finish=finish)
    )
    await reservation_started.wait()
    confirm_task.cancel()
    commit_finished.set()
    with pytest.raises(asyncio.CancelledError):
        await confirm_task

    assert graph.resumed is False
    finish.assert_awaited_once()
    assert finish.await_args.kwargs["job_id"] == run_id
    assert finish.await_args.kwargs["status"] == streaming.JobStatus.CANCELLED


@pytest.mark.asyncio
async def test_ephemeral_confirmation_graph_heartbeats_its_reserved_slot() -> None:
    run_id = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
    heartbeats: list[str] = []

    @asynccontextmanager
    async def record_heartbeat(job_id: str) -> AsyncIterator[None]:
        heartbeats.append(job_id)
        yield

    graph = _EphemeralConfirmGraph(
        _snapshot(), _snapshot(pending=False, answer="confirmed")
    )
    with patch.object(streaming._jobs_mod, "_run_heartbeat", record_heartbeat):
        await _run_confirm(graph, reserve=AsyncMock(return_value=run_id))

    assert graph.resumed is True
    assert heartbeats == [run_id]


@pytest.mark.asyncio
async def test_ephemeral_confirmation_loser_cannot_double_resume() -> None:
    """The checkpoint-scoped claim still serializes threadless confirmations.

    Mutation verified 2026-09-12 against
    ``streaming.py:3204 if not _acquire_local_confirm_claim(...)`` with::

        pytest -q backend/tests/unit/api/test_agent_streaming_ephemeral_confirm.py::test_ephemeral_confirmation_loser_cannot_double_resume

    Neutralizing that branch fails because ``graph.resumed`` becomes true.
    """
    graph = _EphemeralConfirmGraph(
        _snapshot(),
        _snapshot(pending=False, answer="wrong"),
    )

    frames = await _run_confirm(graph, claim_winner=False)

    assert graph.resumed is False
    errors = frames_of_type(frames, "error")
    assert len(errors) == 1
    assert "already in progress" in errors[0]


@pytest.mark.asyncio
async def test_ephemeral_confirmation_at_user_capacity_is_rate_limited() -> None:
    graph = _EphemeralConfirmGraph(
        _snapshot(), _snapshot(pending=False, answer="should not run")
    )
    frames = await _run_confirm(
        graph, reserve=AsyncMock(side_effect=ActiveUserRunLimit())
    )
    assert graph.resumed is False
    errors = frames_of_type(frames, "error")
    assert len(errors) == 1
    payload = sse_data(errors[0])
    assert payload["category"] == "rate_limited"
    assert payload["error"] == ActiveUserRunLimit.client_message


@pytest.mark.asyncio
async def test_ephemeral_nested_interrupt_remains_confirmable() -> None:
    """A resumed ephemeral graph can rotate to another pending checkpoint."""
    graph = _EphemeralConfirmGraph(
        _snapshot(),
        _snapshot(pending=True, checkpoint_id="nested-checkpoint"),
    )

    frames = await _run_confirm(graph)

    assert graph.resumed is True
    assert frames_of_type(frames, "confirmation")
    assert not frames_of_type(frames, "done")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial", "expected_error"),
    [
        (_snapshot(user_id=None), "Thread not found"),
        (_snapshot(user_id="foreign-user"), "Thread not found"),
        (_snapshot(pending=False), "Run is not awaiting confirmation"),
        (_snapshot(checkpoint_id=None), "Run is not awaiting confirmation"),
    ],
    ids=["ownerless", "foreign-owner", "consumed", "unclaimable"],
)
async def test_ephemeral_checkpoint_fails_closed_without_all_provenance(
    initial: SimpleNamespace,
    expected_error: str,
) -> None:
    graph = _EphemeralConfirmGraph(initial, _snapshot(pending=False, answer="wrong"))

    frames = await _run_confirm(graph)

    assert graph.resumed is False
    errors = frames_of_type(frames, "error")
    assert len(errors) == 1
    assert expected_error in errors[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("thread_persistence", [None, "durable", "unknown"])
async def test_missing_or_non_ephemeral_marker_cannot_bypass_revoked_thread(
    thread_persistence: str | None,
) -> None:
    """A deleted/revoked durable thread remains denied after checkpoint lookup."""
    graph = _EphemeralConfirmGraph(
        _snapshot(thread_persistence=thread_persistence),
        _snapshot(pending=False, answer="wrong"),
    )

    frames = await _run_confirm(graph)

    assert graph.resumed is False
    errors = frames_of_type(frames, "error")
    assert len(errors) == 1
    assert "Thread not found" in errors[0]


@pytest.mark.asyncio
async def test_copied_ephemeral_marker_cannot_bypass_revoked_durable_thread() -> None:
    """The marker is valid only when the checkpoint itself is threadless."""
    graph = _EphemeralConfirmGraph(
        _snapshot(
            thread_persistence="ephemeral",
            state_thread_id=CHECKPOINT_THREAD_ID,
        ),
        _snapshot(pending=False, answer="wrong"),
    )

    frames = await _run_confirm(graph)

    assert graph.resumed is False
    errors = frames_of_type(frames, "error")
    assert len(errors) == 1
    assert "Thread not found" in errors[0]
