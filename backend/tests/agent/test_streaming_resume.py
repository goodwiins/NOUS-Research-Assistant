"""Resumable-stream plumbing: sequence-numbered SSE frames teed into the
Redis stream buffer, with finish_stream after the terminal frame."""

import asyncio
import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from src.api.agent import streaming
from src.api.agent.streaming import _format_sse_event
from tests.utils.agent_stream import (
    make_stream_request,
    sse_data,
    sse_event_name,
    sse_seq,
)


@pytest.fixture(autouse=True)
def _no_deleted_history(monkeypatch):
    """The stream-buffer doubles model threads with no deleted messages."""
    monkeypatch.setattr(
        streaming._jobs_mod,
        "deleted_thread_message_count",
        AsyncMock(return_value=0),
    )


def test_format_sse_event_with_seq_prepends_id_line():
    frame = _format_sse_event("token", {"content": "hi"}, seq=7)
    assert frame.startswith("id: 7\n")
    assert "event: token\n" in frame
    assert frame.endswith("\n\n")


def test_format_sse_event_without_seq_is_legacy_format():
    frame = _format_sse_event("token", {"content": "hi"})
    assert frame == 'event: token\ndata: {"content": "hi"}\n\n'


def _frame_data(frame: str) -> dict:
    data_line = next(line for line in frame.splitlines() if line.startswith("data: "))
    return json.loads(data_line.removeprefix("data: "))


class _RecordingBuffer:
    def __init__(self):
        self.appends: list[tuple[str, int, str]] = []
        self.finished: list[tuple[str, str]] = []

    def install(self, monkeypatch):
        async def start_stream(thread_id, *, run_id=None):
            return f"sid-{thread_id}"

        async def append(sid, seq, frame):
            self.appends.append((sid, seq, frame))

        async def finish_stream(thread_id, sid):
            self.finished.append((thread_id, sid))

        monkeypatch.setattr(streaming._stream_buffer, "start_stream", start_stream)
        monkeypatch.setattr(streaming._stream_buffer, "append", append)
        monkeypatch.setattr(streaming._stream_buffer, "finish_stream", finish_stream)


class _FakeGraph:
    """Emits one user-facing token chunk, then ends with an AI answer."""

    async def astream_events(self, *args, **kwargs):
        yield {
            "event": "on_chat_model_stream",
            "name": "llm_node",
            "metadata": {"langgraph_node": "llm_node"},
            "data": {"chunk": SimpleNamespace(content="hello")},
        }

    async def aget_state(self, config):
        return SimpleNamespace(
            values={
                "user_id": "user-1",
                "messages": [SimpleNamespace(type="ai", content="hello")],
                "tool_executions": [],
            },
            tasks=(),
        )


@pytest.mark.asyncio
async def test_replayed_submission_replays_original_stream_without_dispatch(
    monkeypatch,
):
    thread_id = "33333333-3333-3333-3333-333333333333"
    run_id = "55555555-5555-5555-5555-555555555555"
    sid = "77777777-7777-7777-7777-777777777777"
    replayed_frames = [
        SimpleNamespace(
            seq=1,
            frame='id: 1\nevent: token\ndata: {"content": "same"}\n\n',
        ),
        SimpleNamespace(seq=2, frame="id: 2\nevent: done\ndata: {}\n\n"),
    ]
    acceptance = streaming.AcceptedSubmission(
        run_id=run_id,
        thread_id=thread_id,
        user_message_id=None,
        outbox_id=None,
        idempotency_key="same-turn",
        replayed=True,
    )
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
    body = make_stream_request(thread_id=thread_id, use_rag=False)
    current_user = Mock(id="user-1", organization_id="org-1")
    compile_graph = Mock(side_effect=AssertionError("replay must not compile graph"))
    dispatched = AsyncMock()

    monkeypatch.setattr(
        streaming._stream_buffer,
        "stream_id_for_run",
        AsyncMock(side_effect=[None, sid]),
    )
    monkeypatch.setattr(
        streaming._stream_buffer,
        "read_after",
        AsyncMock(return_value=replayed_frames),
    )

    with (
        patch(
            "src.api.agent.streaming.AsyncSessionLocal",
            return_value=AsyncMock(),
        ),
        patch(
            "src.api.agent.streaming._resolve_thread",
            new=AsyncMock(return_value=(SimpleNamespace(id=thread_id), None)),
        ),
        patch(
            "src.api.agent.streaming.accept_submission",
            new=AsyncMock(return_value=acceptance),
        ),
        patch(
            "src.api.agent.streaming.get_run",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    thread_id=thread_id,
                    status="running",
                )
            ),
        ),
        patch(
            "src.api.agent.streaming.mark_submission_dispatched",
            new=dispatched,
        ),
        patch(
            "src.services.agent.graph.compile_agent_graph",
            new=compile_graph,
        ),
        patch("src.api.agent.streaming.asyncio.sleep", new=AsyncMock()),
    ):
        frames = [
            frame
            async for frame in streaming.stream_event_generator(
                body, request, current_user
            )
        ]

    assert frames == [item.frame for item in replayed_frames]
    compile_graph.assert_not_called()
    dispatched.assert_not_awaited()


@pytest.mark.asyncio
async def test_stream_frames_carry_ids_and_are_buffered(monkeypatch):
    buf = _RecordingBuffer()
    buf.install(monkeypatch)

    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
    body = make_stream_request(
        thread_id="11111111-1111-1111-1111-111111111123", use_rag=False
    )
    current_user = Mock(id="user-1", organization_id="org-1")
    thread_obj = SimpleNamespace(id="thread-123")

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
            "src.services.agent.graph.compile_agent_graph",
            return_value=_FakeGraph(),
        ),
        patch(
            "src.api.agent.streaming.AsyncSessionLocal",
            return_value=AsyncMock(),
        ),
        patch(
            "src.api.agent.streaming._resolve_thread",
            new=AsyncMock(return_value=(thread_obj, None)),
        ),
        patch(
            "src.api.agent.streaming._persist_user_message_guarded",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "src.api.agent.streaming._resolve_and_bind_project",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.api.agent.streaming._jobs_mod._persist_assistant_message_safe",
            new=AsyncMock(return_value="assistant-row-1"),
        ),
    ):
        events = []
        async for event in streaming.stream_event_generator(
            body, request, current_user
        ):
            events.append(event)

    # One documented exception to "every frame is sequenced and buffered": the
    # leading status/accepted frame is emitted BEFORE the client-supplied
    # thread id has passed the ownership check, so it must not touch the
    # thread's Redis pointer. It consumes seq 1 but is deliberately UNBUFFERED:
    # the buffer legitimately starts at seq 2, so `after=1` replays 2..N and a
    # resuming client loses nothing. Pinned here so it can only ever be that
    # one frame.
    assert sse_event_name(events[0]) == "status"
    assert sse_data(events[0])["phase"] == "accepted"
    assert sse_seq(events[0]) == 1

    # Every frame after it carries a strictly increasing id: line.
    sequenced = events[1:]
    ids = [sse_seq(e) for e in sequenced]
    assert all(seq is not None for seq in ids), sequenced
    assert ids == sorted(ids) and len(set(ids)) == len(ids)

    # And each was appended to the buffer (no heartbeats in this run), with
    # matching seq numbers — the resume replay is lossless from here on.
    assert [(seq, frame) for _, seq, frame in buf.appends] == list(zip(ids, sequenced))
    assert buf.appends[0][0] == "sid-thread-123"

    payloads = [_frame_data(frame) for frame in events]
    trace_ids = {payload["trace_id"] for payload in payloads}
    assert len(trace_ids) == 1
    for frame, payload in zip(events, payloads):
        seq = sse_seq(frame)
        assert payload["schema_version"] == "1.0"
        assert payload["sequence"] == seq
        assert payload["event_id"] == f"{payload['trace_id']}:{seq}"
        assert payload["occurred_at"].endswith("Z")
        assert payload["route"] in {"pending", "graph"}
    assert payloads[0]["thread_id"] is None
    assert payloads[0]["route"] == "pending"
    assert all(payload["thread_id"] == "thread-123" for payload in payloads[1:])
    assert all(payload["route"] == "graph" for payload in payloads[1:])

    # done is the terminal frame and finish_stream was called after it.
    assert "event: done\n" in events[-1]
    assert buf.finished == [("thread-123", "sid-thread-123")]


class _DisconnectThenHangGraph:
    """One token, then a timeout unless the caller closes the stream."""

    def __init__(self):
        self.closed = False
        self.timeout_raised = False

    async def astream_events(self, *args, **kwargs):
        try:
            yield {
                "event": "on_chat_model_stream",
                "name": "llm_node",
                "metadata": {"langgraph_node": "llm_node"},
                "data": {"chunk": SimpleNamespace(content="partial answer")},
            }
            self.timeout_raised = True
            raise TimeoutError("graph timed out while the client was connected")
        finally:
            self.closed = True

    async def aget_state(self, config):  # pragma: no cover - not reached
        return SimpleNamespace(values={}, tasks=())


class _TokenThenBlockedGraph:
    """One token, then a pending graph pull that Stop must close."""

    def __init__(self):
        self.closed = False

    async def astream_events(self, *args, **kwargs):
        yield {
            "event": "on_chat_model_stream",
            "name": "llm_node",
            "metadata": {"langgraph_node": "llm_node"},
            "data": {"chunk": SimpleNamespace(content="partial answer")},
        }
        try:
            await asyncio.Event().wait()
        finally:
            self.closed = True

    async def aget_state(self, config):  # pragma: no cover - not reached
        return SimpleNamespace(values={}, tasks=())


@pytest.mark.asyncio
async def test_connected_graph_timeout_persists_partial_and_emits_error(monkeypatch):
    """A graph timeout with a connected client keeps the failure contract."""
    buf = _RecordingBuffer()
    buf.install(monkeypatch)

    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
    body = make_stream_request(
        thread_id="11111111-1111-1111-1111-111111111124", use_rag=False
    )
    current_user = Mock(id="user-1", organization_id="org-1")
    persist = AsyncMock(return_value="row-1")
    thread_obj = SimpleNamespace(id="thread-timeout")
    graph = _DisconnectThenHangGraph()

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
            "src.services.agent.graph.compile_agent_graph",
            return_value=graph,
        ),
        patch(
            "src.api.agent.streaming._resolve_thread",
            new=AsyncMock(return_value=(thread_obj, None)),
        ),
        patch(
            "src.api.agent.streaming._persist_user_message_guarded",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.api.agent.streaming._resolve_and_bind_project",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.api.agent.streaming._jobs_mod._persist_assistant_message_safe",
            new=persist,
        ),
        patch(
            "src.api.agent.streaming.AsyncSessionLocal",
            return_value=AsyncMock(),
        ),
    ):
        events = []
        async for event in streaming.stream_event_generator(
            body, request, current_user
        ):
            events.append(event)

    # Partial persisted with stopped=True, exactly once.
    persist.assert_awaited_once()
    kwargs = persist.await_args.kwargs
    assert kwargs["content"] == "partial answer"
    assert kwargs["stopped"] is True
    assert kwargs["thread_id"] == "thread-timeout"
    assert graph.timeout_raised is True
    assert graph.closed is True
    # A connected client receives the terminal error, and it is replayable.
    assert any("event: error" in e for e in events)
    assert any("event: error" in frame for _, _, frame in buf.appends)


@pytest.mark.asyncio
async def test_buffered_disconnect_cancels_and_persists_partial(monkeypatch):
    """Browser Stop is terminal even when the Redis stream buffer is active."""
    buf = _RecordingBuffer()
    buf.install(monkeypatch)

    request_id = "buffered-stop-request"
    request = SimpleNamespace(
        state=SimpleNamespace(request_id=request_id),
        # Connected for the token, disconnected before the graph can raise.
        is_disconnected=AsyncMock(side_effect=[False, True, True]),
    )
    thread_id = "33333333-3333-3333-3333-333333333333"
    body = make_stream_request(thread_id=thread_id, use_rag=False)
    current_user = Mock(id="user-1", organization_id="org-1")
    persist = AsyncMock(return_value="row-1")
    finalize = AsyncMock(return_value=None)
    graph = _DisconnectThenHangGraph()
    thread_obj = SimpleNamespace(id=thread_id)
    acceptance = streaming.AcceptedSubmission(
        run_id="55555555-5555-5555-5555-555555555555",
        thread_id=thread_id,
        user_message_id="66666666-6666-6666-6666-666666666666",
        outbox_id="outbox-buffered-stop",
        idempotency_key="buffered-stop",
    )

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
            "src.services.agent.graph.compile_agent_graph",
            return_value=graph,
        ),
        patch(
            "src.api.agent.streaming._resolve_thread",
            new=AsyncMock(return_value=(thread_obj, None)),
        ),
        patch(
            "src.api.agent.streaming.accept_submission",
            new=AsyncMock(return_value=acceptance),
        ),
        patch(
            "src.api.agent.streaming.mark_submission_dispatched",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.api.agent.streaming.is_run_cancellation_requested",
            new=AsyncMock(return_value=False),
        ),
        patch(
            "src.api.agent.streaming._resolve_and_bind_project",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.api.agent.streaming._jobs_mod._persist_assistant_message_safe",
            new=persist,
        ),
        patch(
            "src.api.agent.streaming._finalize_run",
            new=finalize,
        ),
        patch(
            "src.api.agent.streaming.AsyncSessionLocal",
            return_value=AsyncMock(),
        ),
    ):
        events = []
        async for event in streaming.stream_event_generator(
            body, request, current_user
        ):
            events.append(event)

    persist.assert_awaited_once()
    kwargs = persist.await_args.kwargs
    assert kwargs["content"] == "partial answer"
    assert kwargs["stopped"] is True
    assert kwargs["thread_id"] == thread_id
    assert graph.closed is True
    assert graph.timeout_raised is False
    assert not any("event: error" in frame for frame in events)
    assert not any("event: done" in frame for frame in events)
    assert not any("event: error" in frame for _, _, frame in buf.appends)
    assert not any("event: done" in frame for _, _, frame in buf.appends)
    assert buf.finished == [(thread_id, f"sid-{thread_id}")]
    finalize.assert_awaited_once()
    assert finalize.await_args.kwargs["status"] is streaming.JobStatus.CANCELLED
    assert (
        finalize.await_args.kwargs["event_type"] is streaming.RunEventType.RUN_CANCELLED
    )
    assert finalize.await_args.kwargs["payload"] == {
        "reason": "client_disconnected",
        "request_id": request_id,
        # The cancellation path persists the stopped partial inline and links
        # the cancelled run to it (persist returns ``row-1`` above).
        "assistant_message_id": "row-1",
    }


@pytest.mark.asyncio
async def test_buffered_durable_stop_cancels_graph_without_transport_disconnect(
    monkeypatch,
):
    """The graph acknowledges a durable Stop and never publishes done."""
    buf = _RecordingBuffer()
    buf.install(monkeypatch)

    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
    thread_id = "33333333-3333-3333-3333-333333333333"
    body = make_stream_request(thread_id=thread_id, use_rag=False)
    current_user = Mock(id="user-1", organization_id="org-1")
    persist = AsyncMock(return_value="row-1")
    finalize = AsyncMock(return_value=True)
    graph = _TokenThenBlockedGraph()
    thread_obj = SimpleNamespace(id=thread_id)
    acceptance = streaming.AcceptedSubmission(
        run_id="55555555-5555-5555-5555-555555555555",
        thread_id=thread_id,
        user_message_id="66666666-6666-6666-6666-666666666666",
        outbox_id="outbox-durable-stop",
        idempotency_key="durable-stop",
    )
    stop_requested = AsyncMock(side_effect=[False, False, False, False, True])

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
            "src.services.agent.graph.compile_agent_graph",
            return_value=graph,
        ),
        patch(
            "src.api.agent.streaming._resolve_thread",
            new=AsyncMock(return_value=(thread_obj, None)),
        ),
        patch(
            "src.api.agent.streaming.accept_submission",
            new=AsyncMock(return_value=acceptance),
        ),
        patch(
            "src.api.agent.streaming.mark_submission_dispatched",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "src.api.agent.streaming.is_run_cancellation_requested",
            new=stop_requested,
        ),
        patch(
            "src.api.agent.streaming._resolve_and_bind_project",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.api.agent.streaming._jobs_mod._persist_assistant_message_safe",
            new=persist,
        ),
        patch(
            "src.api.agent.streaming._finalize_run",
            new=finalize,
        ),
        patch(
            "src.api.agent.streaming.AsyncSessionLocal",
            return_value=AsyncMock(),
        ),
    ):
        events = [
            event
            async for event in streaming.stream_event_generator(
                body, request, current_user
            )
        ]

    assert persist.await_args.kwargs["content"] == "partial answer"
    assert persist.await_args.kwargs["stopped"] is True
    assert graph.closed is True
    assert not any("event: done" in frame for frame in events)
    assert not any("event: error" in frame for frame in events)
    assert buf.finished == [(thread_id, f"sid-{thread_id}")]
    finalize.assert_awaited_once()
    assert finalize.await_args.kwargs["status"] is streaming.JobStatus.CANCELLED
    assert (
        finalize.await_args.kwargs["event_type"] is streaming.RunEventType.RUN_CANCELLED
    )
    assert finalize.await_args.kwargs["payload"]["reason"] == "user_requested"


# ---------------------------------------------------------------------------
# GET /stream/resume/{thread_id}
# ---------------------------------------------------------------------------

from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.agent import execute as execute_mod
from src.core.database import get_db
from src.core.dependencies import get_current_user
from src.services.agent.stream_buffer import BufferedFrame

THREAD_ID = str(uuid4())


def _client(owns_thread=True, *, run_stream_id=None):
    app = FastAPI()
    app.include_router(execute_mod.router)

    user = Mock(id="user-1", organization_id="org-1")
    workspace = SimpleNamespace(
        is_deleted=False,
        is_public=False,
        owner_id="workspace-owner",
        is_member=lambda user_id: user_id == user.id,
        can_user_edit=lambda user_id: user_id == user.id,
    )
    conversation = SimpleNamespace(
        id=f"conversation-{THREAD_ID}",
        workspace_id=f"workspace-{THREAD_ID}",
        is_deleted=False,
        workspace=workspace,
    )
    thread = (
        SimpleNamespace(
            id=THREAD_ID,
            is_deleted=False,
            conversation_id=conversation.id,
            conversation=conversation,
        )
        if owns_thread
        else None
    )
    db = AsyncMock()
    thread_result = Mock()
    thread_result.scalars.return_value.first.return_value = thread
    if run_stream_id is None:
        db.execute.return_value = thread_result
    else:
        run_result = Mock()
        run_result.scalar_one_or_none.return_value = SimpleNamespace(
            job_id=f"run-{run_stream_id}",
            status="running",
        )
        db.execute.side_effect = [thread_result, run_result]

    async def override_db():
        yield db

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = override_db
    return TestClient(app)


def _frames():
    return [
        BufferedFrame(seq=1, frame='id: 1\nevent: token\ndata: {"c": "a"}\n\n'),
        BufferedFrame(seq=2, frame='id: 2\nevent: token\ndata: {"c": "b"}\n\n'),
        BufferedFrame(seq=3, frame="id: 3\nevent: done\ndata: {}\n\n"),
    ]


@pytest.mark.asyncio
async def test_replay_rechecks_buffer_after_active_pointer_clears(monkeypatch):
    terminal = BufferedFrame(seq=1, frame="id: 1\nevent: done\ndata: {}\n\n")
    read_after = AsyncMock(side_effect=[[], [terminal]])
    monkeypatch.setattr(execute_mod._stream_buffer, "read_after", read_after)
    monkeypatch.setattr(
        execute_mod._stream_buffer,
        "active_stream_id",
        AsyncMock(return_value=None),
    )
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))

    frames = [
        frame
        async for frame in streaming.replay_buffered_stream(
            request,
            thread_id=THREAD_ID,
            stream_id="sid-1",
        )
    ]

    assert frames == [terminal.frame]
    assert read_after.await_count == 2


def test_resume_no_active_stream_returns_204(monkeypatch):
    monkeypatch.setattr(
        execute_mod._stream_buffer, "active_stream_id", AsyncMock(return_value=None)
    )
    # This unit test covers the empty-buffer branch. The pending-confirmation
    # probe is covered by test_agent_resume_confirmation_envelope and must not
    # reach a real LangGraph/Postgres checkpointer here.
    monkeypatch.setattr(
        execute_mod,
        "_pending_confirmation_frame",
        AsyncMock(return_value=None),
    )
    resp = _client().get(f"/api/v1/agent/stream/resume/{THREAD_ID}")
    assert resp.status_code == 204


def test_resume_just_finished_named_stream_replays(monkeypatch):
    sid = "11111111-2222-3333-4444-555555555555"
    monkeypatch.setattr(
        execute_mod._stream_buffer, "active_stream_id", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        execute_mod._stream_buffer,
        "thread_id_for_stream",
        AsyncMock(return_value=THREAD_ID),
    )
    monkeypatch.setattr(
        execute_mod._stream_buffer,
        "stream_id_for_run",
        AsyncMock(return_value=sid),
    )

    async def read_after(stream_id, after_seq, start_index=None):
        assert stream_id == sid
        return [f for f in _frames() if f.seq > after_seq]

    monkeypatch.setattr(execute_mod._stream_buffer, "read_after", read_after)

    resp = _client(run_stream_id=sid).get(
        f"/api/v1/agent/stream/resume/{THREAD_ID}?stream={sid}"
    )

    assert resp.status_code == 200
    assert "event: done" in resp.text


def test_resume_finished_stream_rejects_wrong_thread_mapping(monkeypatch):
    sid = "11111111-2222-3333-4444-555555555555"
    monkeypatch.setattr(
        execute_mod._stream_buffer, "active_stream_id", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        execute_mod._stream_buffer,
        "thread_id_for_stream",
        AsyncMock(return_value=str(uuid4())),
    )
    monkeypatch.setattr(
        execute_mod._stream_buffer,
        "stream_id_for_run",
        AsyncMock(return_value=sid),
    )
    read_after = AsyncMock(return_value=_frames())
    monkeypatch.setattr(execute_mod._stream_buffer, "read_after", read_after)

    resp = _client(run_stream_id=sid).get(
        f"/api/v1/agent/stream/resume/{THREAD_ID}?stream={sid}"
    )

    assert resp.status_code == 204
    read_after.assert_not_awaited()


def test_resume_replays_frames_and_stops_after_done(monkeypatch):
    monkeypatch.setattr(
        execute_mod._stream_buffer, "active_stream_id", AsyncMock(return_value="sid-1")
    )
    monkeypatch.setattr(
        execute_mod._stream_buffer,
        "stream_id_for_run",
        AsyncMock(return_value="sid-1"),
    )

    async def read_after(sid, after_seq, start_index=None):
        assert sid == "sid-1"
        return [f for f in _frames() if f.seq > after_seq]

    monkeypatch.setattr(execute_mod._stream_buffer, "read_after", read_after)
    resp = _client(run_stream_id="sid-1").get(
        f"/api/v1/agent/stream/resume/{THREAD_ID}"
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    body = resp.text
    assert body.index("id: 1\n") < body.index("id: 2\n") < body.index("event: done")


def test_resume_unowned_thread_returns_404(monkeypatch):
    monkeypatch.setattr(
        execute_mod._stream_buffer, "active_stream_id", AsyncMock(return_value="sid-1")
    )
    resp = _client(owns_thread=False).get(f"/api/v1/agent/stream/resume/{THREAD_ID}")
    assert resp.status_code == 404


def test_resume_excludes_frames_at_or_below_after(monkeypatch):
    monkeypatch.setattr(
        execute_mod._stream_buffer, "active_stream_id", AsyncMock(return_value="sid-1")
    )
    monkeypatch.setattr(
        execute_mod._stream_buffer,
        "stream_id_for_run",
        AsyncMock(return_value="sid-1"),
    )

    async def read_after(sid, after_seq, start_index=None):
        return [f for f in _frames() if f.seq > after_seq]

    monkeypatch.setattr(execute_mod._stream_buffer, "read_after", read_after)
    resp = _client(run_stream_id="sid-1").get(
        f"/api/v1/agent/stream/resume/{THREAD_ID}?after=2"
    )
    assert "id: 1" not in resp.text and "id: 2\n" not in resp.text
    assert "event: done" in resp.text


def test_resume_uses_last_event_id_header_as_cursor(monkeypatch):
    monkeypatch.setattr(
        execute_mod._stream_buffer, "active_stream_id", AsyncMock(return_value="sid-1")
    )
    monkeypatch.setattr(
        execute_mod._stream_buffer,
        "stream_id_for_run",
        AsyncMock(return_value="sid-1"),
    )
    cursors: list[int] = []

    async def read_after(sid, after_seq, start_index=None):
        cursors.append(after_seq)
        return [f for f in _frames() if f.seq > after_seq]

    monkeypatch.setattr(execute_mod._stream_buffer, "read_after", read_after)
    resp = _client(run_stream_id="sid-1").get(
        f"/api/v1/agent/stream/resume/{THREAD_ID}?after=1",
        headers={"Last-Event-ID": "2"},
    )

    assert resp.status_code == 200
    assert cursors[0] == 2
    assert "id: 1" not in resp.text and "id: 2\n" not in resp.text
    assert "event: done" in resp.text


def test_resume_rejects_invalid_last_event_id(monkeypatch):
    monkeypatch.setattr(
        execute_mod._stream_buffer, "active_stream_id", AsyncMock(return_value="sid-1")
    )
    resp = _client().get(
        f"/api/v1/agent/stream/resume/{THREAD_ID}",
        headers={"Last-Event-ID": "not-a-sequence"},
    )
    assert resp.status_code == 400
    assert "Last-Event-ID" in resp.json()["detail"]


def test_resume_rejects_negative_legacy_query_cursor():
    resp = _client().get(
        f"/api/v1/agent/stream/resume/{THREAD_ID}?after=-1",
    )
    assert resp.status_code == 422


def test_resume_token_containing_terminal_text_does_not_stop_replay(monkeypatch):
    # LLM token text is unconstrained: a token frame whose data contains the
    # literal string "event: done" must not terminate the replay early.
    monkeypatch.setattr(
        execute_mod._stream_buffer, "active_stream_id", AsyncMock(return_value="sid-1")
    )
    monkeypatch.setattr(
        execute_mod._stream_buffer,
        "stream_id_for_run",
        AsyncMock(return_value="sid-1"),
    )
    frames = [
        BufferedFrame(
            seq=1,
            frame='id: 1\nevent: token\ndata: {"c": "the SSE frame is event: done"}\n\n',
        ),
        BufferedFrame(seq=2, frame='id: 2\nevent: token\ndata: {"c": "more"}\n\n'),
        BufferedFrame(seq=3, frame="id: 3\nevent: done\ndata: {}\n\n"),
    ]

    async def read_after(sid, after_seq, start_index=None):
        return [f for f in frames if f.seq > after_seq]

    monkeypatch.setattr(execute_mod._stream_buffer, "read_after", read_after)
    resp = _client(run_stream_id="sid-1").get(
        f"/api/v1/agent/stream/resume/{THREAD_ID}"
    )
    body = resp.text
    assert "id: 2\n" in body  # replay continued past the decoy token frame
    assert body.rstrip().endswith("event: done\ndata: {}")


def test_latest_turn_assistant_text_stops_at_human_boundary():
    """Turn-scoped scan must return '' for a turn with no AI text — never the
    PREVIOUS turn's answer (live dup: thread 014caf59, 2026-08-12)."""
    from types import SimpleNamespace as NS

    from src.api.agent.streaming import _latest_turn_assistant_text

    msgs = [
        NS(type="human", content="turn 1"),
        NS(type="ai", content="answer 1"),
        NS(type="human", content="turn 2 (parked on interrupt)"),
        NS(type="ai", content="", tool_calls=[{"name": "ingest_arxiv_papers"}]),
    ]
    assert _latest_turn_assistant_text(msgs) == ""


def test_latest_turn_assistant_text_returns_current_turn_answer():
    from types import SimpleNamespace as NS

    from src.api.agent.streaming import _latest_turn_assistant_text

    msgs = [
        NS(type="human", content="turn 1"),
        NS(type="ai", content="answer 1"),
        NS(type="human", content="turn 2"),
        NS(type="ai", content=""),
        NS(type="tool", content="{}"),
        NS(type="ai", content="answer 2"),
    ]
    assert _latest_turn_assistant_text(msgs) == "answer 2"


def test_latest_turn_assistant_text_empty_messages():
    from src.api.agent.streaming import _latest_turn_assistant_text

    assert _latest_turn_assistant_text([]) == ""
    assert _latest_turn_assistant_text(None) == ""


def test_resume_mismatched_stream_param_returns_204(monkeypatch):
    """A cursor pinned to an older run must not attach to the thread's NEWER
    active stream (codex audit CX1) — mismatch answers 204, no replay."""
    active = "11111111-2222-3333-4444-555555555555"
    stale = "99999999-8888-7777-6666-555555555555"
    monkeypatch.setattr(
        execute_mod._stream_buffer, "active_stream_id", AsyncMock(return_value=active)
    )
    monkeypatch.setattr(
        execute_mod._stream_buffer,
        "stream_id_for_run",
        AsyncMock(return_value=active),
    )
    read_after = AsyncMock(return_value=_frames())
    monkeypatch.setattr(execute_mod._stream_buffer, "read_after", read_after)

    resp = _client(run_stream_id=active).get(
        f"/api/v1/agent/stream/resume/{THREAD_ID}?stream={stale}"
    )

    assert resp.status_code == 204
    read_after.assert_not_awaited()


def test_resume_matching_stream_param_replays(monkeypatch):
    active = "11111111-2222-3333-4444-555555555555"
    monkeypatch.setattr(
        execute_mod._stream_buffer, "active_stream_id", AsyncMock(return_value=active)
    )
    monkeypatch.setattr(
        execute_mod._stream_buffer,
        "stream_id_for_run",
        AsyncMock(return_value=active),
    )

    async def read_after(sid, after_seq, start_index=None):
        assert sid == active
        return [f for f in _frames() if f.seq > after_seq]

    monkeypatch.setattr(execute_mod._stream_buffer, "read_after", read_after)

    resp = _client(run_stream_id=active).get(
        f"/api/v1/agent/stream/resume/{THREAD_ID}?stream={active}"
    )

    assert resp.status_code == 200
    assert "event: done" in resp.text


# ---------------------------------------------------------------------------
# BR-2: a stream-less resume (the frontend cold-load probe) must not replay a
# finished Codex run whose outcome is already an assistant transcript row.
# Mutation: execute.py resume_stream — drop the `not JobStatus(...).is_terminal`
# clause of the stream-less Codex fallback; the parametrized test then fails
# with "a finished Codex run was handed to the replay path".
#
# A finished run with NO assistant row (dispatch_pending.terminalize() closed it
# before the local process started) must still replay: its terminal event is
# the turn's only visible outcome. Mutation: drop the
# `or not await has_assistant_projection(...)` clause; the missing-row test
# then gets 204 instead of 200.
# ---------------------------------------------------------------------------


def _codex_run(status: str) -> SimpleNamespace:
    return SimpleNamespace(
        job_id=str(uuid4()), status=status, execution_provider="codex"
    )


def _no_native_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        execute_mod._stream_buffer, "active_stream_id", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        execute_mod, "_pending_confirmation_frame", AsyncMock(return_value=None)
    )


def _fake_harness_stream(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    from src.api.agent import harness_streaming

    cursors: list[int] = []

    async def stream(*_args: object, after_seq: int = 0) -> AsyncIterator[str]:
        cursors.append(after_seq)
        yield "id: 1\nevent: status\ndata: {}\n\n"

    monkeypatch.setattr(
        harness_streaming,
        "context_for_accepted_run",
        AsyncMock(return_value=object()),
    )
    monkeypatch.setattr(harness_streaming, "stream_harness_run", stream)
    return cursors


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
def test_streamless_resume_does_not_replay_a_finished_codex_run_in_the_transcript(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    from src.api.agent import harness_streaming
    from src.services.harness import delivery

    _no_native_stream(monkeypatch)
    monkeypatch.setattr(
        delivery, "has_assistant_projection", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        execute_mod, "get_active_run_for_thread", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        execute_mod,
        "get_latest_run_for_thread",
        AsyncMock(return_value=_codex_run(status)),
    )
    monkeypatch.setattr(
        harness_streaming,
        "context_for_accepted_run",
        AsyncMock(
            side_effect=AssertionError(
                "a finished Codex run was handed to the replay path"
            )
        ),
    )

    resp = _client().get(f"/api/v1/agent/stream/resume/{THREAD_ID}")

    assert resp.status_code == 204


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_streamless_resume_replays_a_finished_codex_run_missing_from_the_transcript(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    """dispatch_pending.terminalize() fails a run it could not hand to the local
    process, or cancels one stopped before dispatch, without writing an
    assistant row. After a reload the cold-load probe is the only way the user
    sees that outcome, so the fallback must still replay the run from seq 0."""
    from src.services.harness import delivery

    run = _codex_run(status)
    _no_native_stream(monkeypatch)
    monkeypatch.setattr(
        execute_mod, "get_active_run_for_thread", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        execute_mod, "get_latest_run_for_thread", AsyncMock(return_value=run)
    )
    projected = AsyncMock(return_value=False)
    monkeypatch.setattr(delivery, "has_assistant_projection", projected)
    cursors = _fake_harness_stream(monkeypatch)

    resp = _client().get(f"/api/v1/agent/stream/resume/{THREAD_ID}")

    assert resp.status_code == 200
    assert "event: status" in resp.text
    assert cursors == [0]
    assert projected.await_args is not None
    assert projected.await_args.args[1] is run


def test_streamless_resume_still_attaches_to_an_active_codex_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_native_stream(monkeypatch)
    monkeypatch.setattr(
        execute_mod,
        "get_active_run_for_thread",
        AsyncMock(return_value=_codex_run("running")),
    )
    cursors = _fake_harness_stream(monkeypatch)

    resp = _client().get(f"/api/v1/agent/stream/resume/{THREAD_ID}")

    assert resp.status_code == 200
    assert "event: status" in resp.text
    assert cursors == [0]


def test_streamless_resume_fallback_still_replays_a_live_codex_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard's true branch: when the active-run lookup misses but the
    latest Codex run is still non-terminal, the fallback hands it to replay.
    Mutation: make the `not JobStatus(...).is_terminal` clause always false;
    this test then gets 204 instead of 200."""
    _no_native_stream(monkeypatch)
    monkeypatch.setattr(
        execute_mod, "get_active_run_for_thread", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        execute_mod,
        "get_latest_run_for_thread",
        AsyncMock(return_value=_codex_run("running")),
    )
    cursors = _fake_harness_stream(monkeypatch)

    resp = _client().get(f"/api/v1/agent/stream/resume/{THREAD_ID}")

    assert resp.status_code == 200
    assert "event: status" in resp.text
    assert cursors == [0]


def test_named_stream_still_replays_a_just_finished_codex_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The resume effect passes stream=<run id>; a run that finished while the
    browser reconnected must still deliver its tail from the caller's cursor."""
    run = _codex_run("completed")
    _no_native_stream(monkeypatch)
    monkeypatch.setattr(
        execute_mod, "get_latest_run_for_thread", AsyncMock(return_value=run)
    )
    cursors = _fake_harness_stream(monkeypatch)

    resp = _client().get(
        f"/api/v1/agent/stream/resume/{THREAD_ID}?stream={run.job_id}&after=7"
    )

    assert resp.status_code == 200
    assert cursors == [7]


# ---------------------------------------------------------------------------
# Machine handoff: a child Codex run shares its parent's thread, but the thread
# belongs to the parent. A stream-less resume must never attach to the child's
# ledger. The lookups run real SQL (SQLite) so the ``top_level_run()`` filter
# is what is under test. Mutations (agent_run_service): drop ``top_level_run()``
# from get_active_run_for_thread and this test fails with MultipleResultsFound
# (parent and child are both active); drop it from get_latest_run_for_thread
# and it fails with "a handoff child was replayed" (the newer running child is
# returned as latest and handed to the ledger stream).
# ---------------------------------------------------------------------------


def test_resume_without_stream_id_does_not_replay_a_handoff_child(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from datetime import datetime, timedelta, timezone
    from uuid import UUID

    from sqlalchemy import create_engine, insert
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from src.api.agent import harness_streaming
    from src.models.agent_run import AgentRun
    from src.services.agent import agent_run_service

    org, user = uuid4(), uuid4()
    started = datetime(2026, 10, 28, tzinfo=timezone.utc)
    parent_id, child_id = str(uuid4()), str(uuid4())
    path = tmp_path / "runs.db"
    seed = create_engine(f"sqlite:///{path}")
    AgentRun.__table__.create(seed)
    with seed.begin() as conn:
        conn.execute(
            insert(AgentRun).values(
                job_id=parent_id,
                thread_id=UUID(THREAD_ID),
                organization_id=org,
                user_id=user,
                status="delegated",
                execution_provider="nous",
                created_at=started,
                updated_at=started,
            )
        )
        # Newer on both orderings, so an unfiltered "latest" lookup would
        # return the child rather than the parent.
        later = started + timedelta(minutes=1)
        conn.execute(
            insert(AgentRun).values(
                job_id=child_id,
                thread_id=UUID(THREAD_ID),
                organization_id=org,
                user_id=user,
                status="running",
                execution_provider="codex",
                parent_run_id=parent_id,
                created_at=later,
                updated_at=later,
            )
        )
    seed.dispose()

    looked_up: list[str] = []

    def real_lookup(fn):  # type: ignore[no-untyped-def]
        # The route's request session is a mock; run the real query against
        # the seeded rows, scoped to the seeded owner.
        async def lookup(_db, thread_uuid, **_owner):  # type: ignore[no-untyped-def]
            engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
            try:
                async with async_sessionmaker(engine)() as session:
                    run = await fn(
                        session, thread_uuid, organization_id=org, user_id=user
                    )
            finally:
                await engine.dispose()
            looked_up.append(run.job_id if run is not None else "none")
            return run

        return lookup

    _no_native_stream(monkeypatch)
    monkeypatch.setattr(
        execute_mod,
        "get_active_run_for_thread",
        real_lookup(agent_run_service.get_active_run_for_thread),
    )
    monkeypatch.setattr(
        execute_mod,
        "get_latest_run_for_thread",
        real_lookup(agent_run_service.get_latest_run_for_thread),
    )
    monkeypatch.setattr(
        harness_streaming,
        "context_for_accepted_run",
        AsyncMock(side_effect=AssertionError("a handoff child was replayed")),
    )
    monkeypatch.setattr(
        harness_streaming,
        "stream_harness_run",
        Mock(side_effect=AssertionError("a handoff child was replayed")),
    )

    resp = _client().get(f"/api/v1/agent/stream/resume/{THREAD_ID}")

    # 204 until Task 3.9 gives the delegated parent its handoff_started frame.
    assert resp.status_code == 204
    # The active lookup found the parent, which is not a Codex run, so the
    # route fell through to the native-stream path without touching the child.
    assert looked_up == [parent_id, parent_id]


def test_envelope_carries_stream_id_only_when_present():
    """stream_id is additive: present when the emitter has a buffer id,
    absent (not null) otherwise — pre-change frame shape preserved."""
    import json as _json

    from src.api.agent.streaming import build_stream_envelope

    with_sid = build_stream_envelope({"c": "x"}, seq=1, trace_id="t", stream_id="sid-1")
    assert with_sid["stream_id"] == "sid-1"

    without = build_stream_envelope({"c": "x"}, seq=1, trace_id="t")
    assert "stream_id" not in without
    _json.dumps(without)  # still serializable
