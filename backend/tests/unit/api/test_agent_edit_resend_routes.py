"""Every route that persists a user turn must also resync the checkpoint.

There are THREE of them and the original change wired only one, so an edit sent
through the Luna fast path or through ``POST /agent/execute`` tombstoned the DB
rows and left the LangGraph checkpoint holding the replaced turn — the model
kept answering the question the user had already edited away.

These tests assert the wiring, not the resync itself (that is
``test_agent_edit_resend_checkpoint.py``): whichever writer owns this turn's
user row reports tombstones, the route calls ``resync_thread_checkpoint`` for
the resolved thread, and a non-edit turn calls it for NO thread at all.

Two writers exist on ``/stream`` since P0-C (#1330). The primary one is the
atomic accept transaction, which persists the user row (and, on an edit, its
tombstones) BEFORE the generator emits ``accepted``; the route then reads the
outcome off ``AcceptedSubmission.tombstoned``. The degraded path — no
ownership-verified thread the accept transaction can key on — still runs
``_persist_user_message_guarded`` and reads the outcome off its
``TombstoneReport``. Both are covered here, because a resync wired to only one
of them is a resync that silently stops happening for most real traffic.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, Optional
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
from langchain_core.messages import AIMessageChunk

from tests.utils.agent_job_status import stub_durable_status_projection

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _stub_durable_status_projection(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_durable_status_projection(monkeypatch)


def _user() -> Any:  # SimpleNamespace stand-in for models.user.User
    return SimpleNamespace(id=uuid4(), organization_id=uuid4())


def _persist_reporting(tombstoned: bool, count: int = 3) -> Any:
    """Stand-in for ``_persist_user_message_guarded`` that fills the report."""
    calls: list = []

    async def _persist(
        db: Any,
        current_user: Any,
        request: Any,
        *,
        tombstoned_out: Any = None,
        **kw: Any,
    ) -> bool:
        calls.append(request)
        if tombstoned_out is not None and tombstoned:
            tombstoned_out.record(count)
        return True

    _persist.calls = calls  # type: ignore[attr-defined]
    return _persist


def _acceptance(thread_id: Any, *, tombstoned: bool, count: int = 3) -> Any:
    """What the committed accept transaction hands the generator."""
    from src.services.agent.agent_submission_service import AcceptedSubmission

    return AcceptedSubmission(
        run_id=str(uuid4()),
        thread_id=str(thread_id),
        user_message_id=str(uuid4()),
        outbox_id=str(uuid4()),
        idempotency_key="agent-stream:test",
        tombstoned=tombstoned,
        tombstoned_count=count if tombstoned else 0,
    )


class _FakeLuna:
    async def astream(
        self, _messages: Any, *, config: Any = None
    ) -> AsyncIterator[AIMessageChunk]:
        yield AIMessageChunk(content="hello")


class _LunaGraph:
    """Fast-path graph seam: records the post-answer checkpoint append."""

    def __init__(self) -> None:
        self.aupdate_state = AsyncMock(return_value=None)

    async def astream_events(self, *_a: Any, **_k: Any) -> AsyncIterator[Any]:
        raise AssertionError("fast-path turn entered LangGraph execution")
        yield  # pragma: no cover


class _ReducerLunaGraph(_LunaGraph):
    """Same seam, but ``aupdate_state`` goes through langgraph's real reducer.

    The mock-only graph above cannot see the defect this exists for: whether the
    post-answer append REPAIRS a checkpoint the resync seeded with a stopped
    partial answer. That is a property of ``add_messages``, so run the real one.
    """

    def __init__(self, head: Optional[list] = None) -> None:
        super().__init__()
        from langgraph.graph.message import add_messages

        self.head = list(head or [])
        self._add_messages = add_messages

        async def _apply(config: Any, values: Any, as_node: Any = None) -> None:
            self.head = list(self._add_messages(self.head, values["messages"]))

        self.aupdate_state = AsyncMock(side_effect=_apply)


async def _run_luna(
    monkeypatch: pytest.MonkeyPatch,
    *,
    tombstoned: bool,
    assistant_row_id: Optional[str] = "assistant-row-id",
    graph: Any = None,
    resync: Any = None,
    user_cmid: Any = None,
    accepted: bool = True,
    late_deletion: bool = False,
) -> SimpleNamespace:
    from src.api.agent import streaming as streaming_mod
    from src.api.agent.execute import AgentExecuteRequest, AgentMessage
    from src.core.config import get_settings
    from src.services.agent import agent_execution_service as jobs_mod
    from src.services.agent import llm_factory

    user = _user()
    thread = SimpleNamespace(id=uuid4(), conversation_id=uuid4())
    user_cmid = user_cmid or uuid4()
    body = AgentExecuteRequest(
        messages=[
            AgentMessage(
                role="user",
                content="Explain why the sky appears blue",
                client_message_id=user_cmid,
            )
        ],
        page_context={"type": "chat"},
        use_rag=False,
        thread_id=str(thread.id),
        supersedes_client_message_id=uuid4() if tombstoned else None,
    )
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))

    settings = get_settings()
    monkeypatch.setattr(settings, "AGENT_FAST_PATH_ENABLED", True)
    monkeypatch.setattr(settings, "AGENT_FAST_PATH_MAX_INPUT_CHARS", 8_000)
    monkeypatch.setattr(llm_factory, "build_fast_path_llm", lambda: _FakeLuna())

    graph = graph if graph is not None else _LunaGraph()
    resync = resync if resync is not None else AsyncMock(return_value=True)
    persist = _persist_reporting(tombstoned)
    accept = AsyncMock(
        return_value=_acceptance(thread.id, tombstoned=tombstoned),
    )

    with (
        patch.object(
            streaming_mod,
            "AsyncSessionLocal",
            return_value=SimpleNamespace(
                close=AsyncMock(), commit=AsyncMock(), rollback=AsyncMock()
            ),
        ),
        patch.object(
            streaming_mod,
            "_resolve_thread",
            new=AsyncMock(return_value=(thread, str(thread.conversation_id))),
        ),
        # `accepted=False` models the degraded path: no thread the accept
        # transaction can key on, so the guarded persist owns the user row.
        patch.object(streaming_mod, "_accept_eligible", new=lambda _t: accepted),
        patch.object(streaming_mod, "accept_submission", new=accept),
        patch.object(
            streaming_mod,
            "start_ephemeral_stream_run",
            new=AsyncMock(return_value="eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"),
        ),
        patch.object(streaming_mod, "finish_ephemeral_stream_run", new=AsyncMock()),
        patch.object(
            streaming_mod,
            "mark_submission_dispatched",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            streaming_mod, "finalize_submission", new=AsyncMock(return_value=None)
        ),
        patch.object(streaming_mod, "_persist_user_message_guarded", new=persist),
        patch.object(streaming_mod, "resync_thread_checkpoint", new=resync),
        patch.object(
            streaming_mod,
            "_resolve_and_bind_project",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            jobs_mod,
            "deleted_thread_message_count",
            new=(
                AsyncMock(side_effect=[0, 1])
                if late_deletion
                else AsyncMock(return_value=0)
            ),
        ),
        patch.object(
            jobs_mod,
            "reconcile_deleted_thread_messages",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            jobs_mod,
            "_persist_assistant_message_safe",
            new=AsyncMock(return_value=assistant_row_id),
        ),
        patch.object(
            streaming_mod._stream_buffer,
            "start_stream",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.services.agent.checkpointer.get_checkpointer",
            new=AsyncMock(return_value=object()),
        ),
        patch(
            "src.services.agent.memory.get_memory_store",
            new=AsyncMock(return_value=object()),
        ),
        patch("src.services.agent.graph.compile_agent_graph", new=lambda **_k: graph),
    ):
        events = [
            e async for e in streaming_mod.stream_event_generator(body, request, user)
        ]

    return SimpleNamespace(
        events=events,
        graph=graph,
        resync=resync,
        user=user,
        thread=thread,
        user_cmid=user_cmid,
        persist=persist,
        accept=accept,
    )


async def test_luna_route_resyncs_when_the_accept_reports_tombstones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _run_luna(monkeypatch, tombstoned=True)

    run.resync.assert_awaited_once()
    kwargs = run.resync.await_args.kwargs
    assert kwargs["thread_id"] == str(run.thread.id)
    assert kwargs["user"] is run.user
    # The answer still reached the client.
    assert any('"content": "hello"' in e for e in run.events)
    assert any("event: done" in e for e in run.events)


async def test_luna_route_append_repairs_a_partial_row_seeded_by_the_resync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The post-answer append must run even when the resync already seeded.

    Failure this pins: a cancelled attempt persisted a STOPPED partial answer
    under the deterministic assistant cmid. The retry's assistant insert dedups
    onto that row (content is NOT updated), so the resync seeds the checkpoint
    with the PARTIAL text while the client received the full answer. Skipping
    the append as "redundant" would leave the model's context permanently
    holding the truncated answer.

    Asserted through langgraph's real ``add_messages``, because the repair is
    exactly its same-id replace semantics.
    """
    import uuid as _uuid

    from langchain_core.messages import AIMessage, HumanMessage

    user_cmid = uuid4()
    # Same derivation the route uses (streaming._assistant_client_message_id):
    # deterministic in the user cmid, which is precisely why a cancelled
    # attempt's partial row is the one the retry dedups onto.
    assistant_id = str(_uuid.uuid5(_uuid.NAMESPACE_URL, f"nous-assistant:{user_cmid}"))

    async def _seeding_resync(graph: Any, *, thread_id: Any, user: Any) -> bool:
        # Stand in for resync_thread_checkpoint: whole-head reseed from a DB
        # whose assistant row still holds the cancelled attempt's partial text.
        graph.head = [
            HumanMessage(content="Explain why the sky appears blue", id="u-seed"),
            AIMessage(content="hel", id=assistant_id),
        ]
        return True

    graph = _ReducerLunaGraph()
    resync = AsyncMock(side_effect=_seeding_resync)

    run = await _run_luna(
        monkeypatch,
        tombstoned=True,
        graph=graph,
        resync=resync,
        user_cmid=user_cmid,
    )
    assert run.user_cmid == user_cmid
    expected_assistant_id = assistant_id

    resync.assert_awaited_once()

    ai = [m for m in graph.head if isinstance(m, AIMessage)]
    # Fails with the partial "hel" if the post-resync append is ever skipped.
    assert [m.content for m in ai] == ["hello"], graph.head
    assert ai[0].id == expected_assistant_id
    assert graph.aupdate_state.await_count == 1
    # ...and the seeded partial row was REPLACED, not appended beside.
    assert len(graph.head) == len({m.id for m in graph.head})


async def test_luna_route_still_appends_when_the_assistant_row_was_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed assistant persist means the seed lacks this answer.

    Skipping the append there would drop the answer out of the checkpoint
    entirely — worse than a redundant write.
    """
    run = await _run_luna(monkeypatch, tombstoned=True, assistant_row_id=None)

    run.resync.assert_awaited_once()
    assert run.graph.aupdate_state.await_count == 1
    assert any("event: error" in event for event in run.events)
    assert not any("event: done" in event for event in run.events)


async def test_luna_route_does_not_resync_a_plain_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _run_luna(monkeypatch, tombstoned=False)

    run.resync.assert_not_awaited()
    # ...and the normal post-answer append still happens.
    assert run.graph.aupdate_state.await_count == 1


async def test_luna_stops_if_deletion_commits_after_route_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _run_luna(monkeypatch, tombstoned=False, late_deletion=True)
    assert any("event: error" in event for event in run.events)
    assert not any('"content": "hello"' in event for event in run.events)
    assert run.graph.aupdate_state.await_count == 0


async def test_luna_route_under_accept_does_not_rewrite_the_user_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The accept transaction already committed it (P0-C).

    A second write here would insert a SECOND user row for a legacy client that
    sends no client_message_id — there is nothing for ON CONFLICT to infer.
    """
    run = await _run_luna(monkeypatch, tombstoned=True)

    assert run.persist.calls == []


async def test_luna_route_degraded_path_still_resyncs_from_the_persist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No accept-eligible thread: the guarded persist owns the tombstones."""
    run = await _run_luna(monkeypatch, tombstoned=True, accepted=False)

    assert len(run.persist.calls) == 1
    run.resync.assert_awaited_once()
    assert run.resync.await_args.kwargs["thread_id"] == str(run.thread.id)


async def test_luna_route_degraded_path_plain_turn_does_not_resync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _run_luna(monkeypatch, tombstoned=False, accepted=False)

    assert len(run.persist.calls) == 1
    run.resync.assert_not_awaited()


# --------------------------------------------------------------------------- #
# Graph (SSE) route
# --------------------------------------------------------------------------- #


class _GraphRoute:
    def __init__(self) -> None:
        self.astream_called = False
        self.inputs: list[Any] = []
        self._snapshot = SimpleNamespace(values={"messages": []}, tasks=())
        self.aupdate_state = AsyncMock(return_value=None)

    async def astream_events(self, *_a: Any, **_k: Any) -> AsyncIterator[Any]:
        self.astream_called = True
        self.inputs.append(_a[0] if _a else _k.get("input"))
        if False:  # pragma: no cover
            yield

    async def aget_state(self, _config: Any) -> Any:
        return self._snapshot


async def _run_graph_route(
    monkeypatch: pytest.MonkeyPatch,
    *,
    tombstoned: bool,
    accepted: bool = True,
    reconcile_error: bool = False,
    deleted_history: bool = False,
    late_deletion: bool = False,
    missing_cmid: bool = False,
    server_side_history: Optional[bool] = None,
    verified_input: Optional[list] = None,
    deleted_turn: bool = False,
) -> SimpleNamespace:
    from src.api.agent import streaming as streaming_mod
    from src.api.agent.execute import AgentExecuteRequest, AgentMessage
    from src.core.config import get_settings
    from src.services.agent import agent_execution_service as jobs_mod

    user = _user()
    thread = SimpleNamespace(id=uuid4(), conversation_id=uuid4(), source_project=None)
    body = AgentExecuteRequest(
        messages=[
            AgentMessage(
                role="user",
                content="Search my documents",
                client_message_id=(
                    uuid4()
                    if (deleted_history or late_deletion) and not missing_cmid
                    else None
                ),
            )
        ],
        page_context=(
            {"type": "chat"}
            if (deleted_history or late_deletion)
            else {"type": "documents"}
        ),
        use_rag=not (deleted_history or late_deletion),
        thread_id=str(thread.id),
        supersedes_client_message_id=uuid4() if tombstoned else None,
    )
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
    monkeypatch.setattr(get_settings(), "AGENT_FAST_PATH_ENABLED", True)
    if server_side_history is None:
        server_side_history = True if (deleted_history or late_deletion) else None
    if server_side_history is not None:
        monkeypatch.setattr(
            get_settings(), "AGENT_SERVER_SIDE_HISTORY", server_side_history
        )

    graph = _GraphRoute()
    # BD-4: the server-side builder used when a deleted thread's turn would
    # otherwise replay the client window. Its own behavior is covered in
    # test_agent_checkpoint_deletion.py; here only the route wiring matters.
    reconcile_count_at_verified_build: list[int] = []

    async def _verified_after_reconcile(*_args: Any, **_kwargs: Any) -> Any:
        reconcile_count_at_verified_build.append(reconcile.await_count)
        return verified_input

    verified_build = AsyncMock(side_effect=_verified_after_reconcile)
    monkeypatch.setattr(
        jobs_mod, "build_deleted_history_input_messages", verified_build, raising=False
    )
    resync = AsyncMock(return_value=True)
    reconcile = AsyncMock(
        side_effect=(
            RuntimeError("checkpoint unavailable") if reconcile_error else None
        ),
        return_value=deleted_history or late_deletion,
    )
    deleted_turn_check = AsyncMock(return_value=deleted_turn)
    # monkeypatch, not one more ``with`` item: the block below is already at
    # Python's limit of 20 statically nested blocks.
    monkeypatch.setattr(jobs_mod, "newest_turn_row_is_deleted", deleted_turn_check)
    finalize = AsyncMock(return_value=None)
    reconcile_count_at_assembly: list[int] = []

    async def _build_after_reconcile(*_args: Any, **_kwargs: Any) -> Any:
        reconcile_count_at_assembly.append(reconcile.await_count)
        return None if missing_cmid else ["new-turn"]

    persist = _persist_reporting(tombstoned)
    accept = AsyncMock(return_value=_acceptance(thread.id, tombstoned=tombstoned))

    # Ordering probe: model input is assembled here, so this records whether the
    # resync had already run. "Resynced eventually" is not the contract — a
    # resync AFTER assembly still hands the model the edited-away turn.
    real_build = jobs_mod.build_user_history_messages
    resync_count_at_assembly: list[int] = []

    def _recording_build(*a: Any, **k: Any) -> Any:
        resync_count_at_assembly.append(resync.await_count)
        return real_build(*a, **k)

    with (
        patch.object(
            streaming_mod,
            "AsyncSessionLocal",
            return_value=SimpleNamespace(
                close=AsyncMock(), commit=AsyncMock(), rollback=AsyncMock()
            ),
        ),
        patch.object(
            streaming_mod,
            "_resolve_thread",
            new=AsyncMock(return_value=(thread, str(thread.conversation_id))),
        ),
        patch.object(streaming_mod, "_accept_eligible", new=lambda _t: accepted),
        patch.object(streaming_mod, "accept_submission", new=accept),
        patch.object(
            streaming_mod,
            "start_ephemeral_stream_run",
            new=AsyncMock(return_value="eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"),
        ),
        patch.object(streaming_mod, "finish_ephemeral_stream_run", new=AsyncMock()),
        patch.object(
            streaming_mod,
            "mark_submission_dispatched",
            new=AsyncMock(return_value=None),
        ),
        patch.object(streaming_mod, "finalize_submission", new=finalize),
        patch.object(streaming_mod, "_persist_user_message_guarded", new=persist),
        patch.object(streaming_mod, "resync_thread_checkpoint", new=resync),
        patch.object(
            jobs_mod,
            "deleted_thread_message_count",
            new=AsyncMock(return_value=1 if deleted_history else 0),
        ),
        patch.object(
            streaming_mod,
            "_resolve_and_bind_project",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            jobs_mod,
            "reconcile_deleted_thread_messages",
            new=reconcile,
        ),
        patch.object(
            jobs_mod,
            "build_graph_input_messages",
            new=(
                _build_after_reconcile
                if deleted_history or late_deletion
                else jobs_mod.build_graph_input_messages
            ),
        ),
        patch.object(jobs_mod, "build_user_history_messages", new=_recording_build),
        patch.object(
            jobs_mod,
            "_persist_assistant_message_safe",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            streaming_mod._stream_buffer,
            "start_stream",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.services.agent.checkpointer.get_checkpointer",
            new=AsyncMock(return_value=object()),
        ),
        patch(
            "src.services.agent.memory.get_memory_store",
            new=AsyncMock(return_value=object()),
        ),
        patch("src.services.agent.graph.compile_agent_graph", new=lambda **_k: graph),
    ):
        events = [
            e async for e in streaming_mod.stream_event_generator(body, request, user)
        ]

    return SimpleNamespace(
        graph=graph,
        resync=resync,
        user=user,
        thread=thread,
        persist=persist,
        resync_count_at_assembly=resync_count_at_assembly,
        reconcile_count_at_assembly=reconcile_count_at_assembly,
        reconcile=reconcile,
        events=events,
        verified_build=verified_build,
        reconcile_count_at_verified_build=reconcile_count_at_verified_build,
        deleted_turn_check=deleted_turn_check,
        finalize=finalize,
    )


async def test_graph_route_resyncs_before_entering_the_graph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _run_graph_route(monkeypatch, tombstoned=True)

    run.resync.assert_awaited_once()
    assert run.resync.await_args.kwargs["thread_id"] == str(run.thread.id)
    assert run.resync.await_args.kwargs["user"] is run.user
    # The accept transaction owns the user row under P0-C.
    assert run.persist.calls == []
    # ...and it precedes model-input assembly, or the model is handed the
    # edited-away turn anyway.
    assert run.resync_count_at_assembly == [1]


async def test_graph_route_does_not_resync_a_plain_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _run_graph_route(monkeypatch, tombstoned=False)

    run.resync.assert_not_awaited()


async def test_graph_route_rechecks_after_deletion_follows_route_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Initial route selection saw zero deleted rows. The graph-boundary
    # reconciliation sees the new marker and replaces stale model input.
    run = await _run_graph_route(monkeypatch, tombstoned=False, late_deletion=True)

    run.reconcile.assert_awaited_once()
    assert "deleted_count" not in run.reconcile.await_args.kwargs
    assert run.reconcile_count_at_assembly == [1]
    assert run.graph.astream_called


async def test_graph_route_degraded_path_resyncs_from_the_persist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No accept-eligible thread: the guarded persist owns the tombstones."""
    run = await _run_graph_route(monkeypatch, tombstoned=True, accepted=False)

    assert len(run.persist.calls) == 1
    run.resync.assert_awaited_once()
    assert run.resync.await_args.kwargs["thread_id"] == str(run.thread.id)


async def test_graph_route_degraded_path_plain_turn_does_not_resync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _run_graph_route(monkeypatch, tombstoned=False, accepted=False)

    assert len(run.persist.calls) == 1
    run.resync.assert_not_awaited()


# --------------------------------------------------------------------------- #
# /agent/execute job route
# --------------------------------------------------------------------------- #


async def _run_execute_route(
    monkeypatch: pytest.MonkeyPatch,
    *,
    tombstoned: bool,
    reconcile_error: bool = False,
    deleted_history: bool = False,
    server_side_history: bool = True,
    verified_input: Optional[list] = None,
    deleted_turn: bool = False,
) -> SimpleNamespace:
    from src.core.config import get_settings
    from src.services.agent import agent_execution_service as aes

    if deleted_history:
        monkeypatch.setattr(
            get_settings(), "AGENT_SERVER_SIDE_HISTORY", server_side_history
        )

    user = _user()
    thread = SimpleNamespace(id=uuid4(), conversation_id=uuid4())
    request = SimpleNamespace(
        thread_id=str(thread.id),
        messages=[SimpleNamespace(role="user", content="hi", client_message_id=None)],
        supersedes_client_message_id=uuid4() if tombstoned else None,
        page_context={"type": "chat"},
        model="",
        use_rag=False,
        max_context_docs=5,
    )

    class _Graph:
        def __init__(self) -> None:
            self.entered = False
            self.inputs: list[Any] = []

        async def ainvoke(self, *_a: Any, **_k: Any) -> Any:
            self.entered = True
            self.inputs.append(_a[0] if _a else _k.get("input"))
            raise RuntimeError("stop here — wiring is what this test asserts")

        async def aget_state(self, _c: Any) -> Any:
            return SimpleNamespace(values={"messages": []}, tasks=())

    graph = _Graph()
    resync = AsyncMock(return_value=True)
    persist = _persist_reporting(tombstoned)
    reconcile = AsyncMock(
        side_effect=(
            RuntimeError("checkpoint unavailable") if reconcile_error else None
        ),
        return_value=deleted_history,
    )
    reconcile_count_at_verified_build: list[int] = []

    async def _verified_after_reconcile(*_args: Any, **_kwargs: Any) -> Any:
        reconcile_count_at_verified_build.append(reconcile.await_count)
        return verified_input

    verified_build = AsyncMock(side_effect=_verified_after_reconcile)
    monkeypatch.setattr(
        aes, "build_deleted_history_input_messages", verified_build, raising=False
    )
    deleted_turn_check = AsyncMock(return_value=deleted_turn)
    publish = AsyncMock(wraps=aes._publish_producer_status)
    monkeypatch.setattr(aes, "_publish_producer_status", publish)
    legacy_calls: list[Any] = []
    real_legacy = aes.build_user_history_messages

    def _recording_legacy(*a: Any, **k: Any) -> Any:
        legacy_calls.append(a)
        return real_legacy(*a, **k)

    class _Session:
        async def __aenter__(self) -> Any:
            return AsyncMock()

        async def __aexit__(self, *a: Any) -> bool:
            return False

    with (
        patch.object(aes, "AsyncSessionLocal", lambda: _Session()),
        patch.object(
            aes, "_resolve_thread", new=AsyncMock(return_value=(thread, "conv"))
        ),
        patch.object(aes, "_persist_user_message_guarded", new=persist),
        patch.object(aes, "resync_thread_checkpoint", new=resync),
        patch.object(aes, "reconcile_deleted_thread_messages", new=reconcile),
        patch.object(aes, "newest_turn_row_is_deleted", new=deleted_turn_check),
        patch.object(
            aes,
            "build_graph_input_messages",
            new=(
                AsyncMock(return_value=None)
                if deleted_history
                else aes.build_graph_input_messages
            ),
        ),
        patch.object(aes, "build_user_history_messages", new=_recording_legacy),
        patch.object(
            aes,
            "_resolve_and_bind_project",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.services.agent.checkpointer.get_checkpointer",
            new=AsyncMock(return_value=object()),
        ),
        patch(
            "src.services.agent.memory.get_memory_store",
            new=AsyncMock(return_value=object()),
        ),
        patch("src.services.agent.graph.compile_agent_graph", new=lambda **_k: graph),
        patch.object(aes, "_set_job", new=lambda *a, **k: None),
    ):
        await aes._run_agent_graph("job-1", request, user)

    return SimpleNamespace(
        resync=resync,
        thread=thread,
        user=user,
        graph=graph,
        verified_build=verified_build,
        legacy_calls=legacy_calls,
        reconcile_count_at_verified_build=reconcile_count_at_verified_build,
        deleted_turn_check=deleted_turn_check,
        publish=publish,
    )


async def test_graph_stream_stops_before_model_when_delete_repair_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _run_graph_route(monkeypatch, tombstoned=False, reconcile_error=True)
    assert run.graph.astream_called is False
    assert any("event: error" in event for event in run.events)


async def test_deleted_thread_bypasses_client_window_fast_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _run_graph_route(monkeypatch, tombstoned=False, deleted_history=True)
    assert run.graph.astream_called is True
    assert run.reconcile_count_at_assembly == [1]


@pytest.mark.parametrize(
    ("server_side_history", "missing_cmid"),
    [(True, True), (False, False), (False, True)],
    ids=["option-b-declined", "flag-off", "flag-off-no-client-id"],
)
async def test_deleted_thread_never_falls_back_to_resent_client_window(
    monkeypatch: pytest.MonkeyPatch, server_side_history: bool, missing_cmid: bool
) -> None:
    # BD-4: the turn runs on verified server-side input instead of failing,
    # and the resent client window never reaches the model.
    from langchain_core.messages import HumanMessage

    verified = [HumanMessage(content="Search my documents", id="verified-turn")]
    run = await _run_graph_route(
        monkeypatch,
        tombstoned=False,
        deleted_history=True,
        missing_cmid=missing_cmid,
        server_side_history=server_side_history,
        verified_input=verified,
    )
    assert run.graph.astream_called is True
    assert not any("event: error" in event for event in run.events)
    run.verified_build.assert_awaited_once()
    assert run.verified_build.await_args.args[2] == str(run.thread.id)
    assert run.verified_build.await_args.kwargs["current_user"] is run.user
    # Built from the checkpoint only after deletion reconciliation ran.
    assert run.reconcile_count_at_verified_build == [1]
    assert run.resync_count_at_assembly == []  # legacy builder never ran
    assert run.graph.inputs[0]["messages"] is verified


async def test_deleted_thread_refuses_turn_without_verified_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _run_graph_route(
        monkeypatch,
        tombstoned=False,
        deleted_history=True,
        missing_cmid=True,
        server_side_history=False,
        verified_input=None,
    )
    assert run.graph.astream_called is False
    assert any("event: error" in event for event in run.events)
    assert run.resync_count_at_assembly == []


@pytest.mark.parametrize("server_side_history", [True, False], ids=["on", "off"])
async def test_deleted_thread_refuses_turn_that_names_a_deleted_message(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    server_side_history: bool,
) -> None:
    # A resent request can carry the client_message_id of a message deleted
    # since. Option B would accept it (flag on), so the refusal must come
    # before any model input is assembled, flag on or off.
    # Guard: backend/src/api/agent/streaming.py:2596-2599, the
    # ``newest_turn_row_is_deleted`` check in ``stream_event_generator``.
    # Mutation check: make that ``if`` never true; both cases fail.
    #   pytest -q backend/tests/unit/api/test_agent_edit_resend_routes.py \
    #     -k refuses_turn_that_names_a_deleted_message
    #
    # The run row and the replayed RUN_FAILED event carry the refusal's own
    # text, and a client fault logs nothing at ERROR.
    # Guard: the ``refused_turn`` branches in the ``except Exception`` handler
    # of ``stream_event_generator`` (find ``refused_turn`` in streaming.py).
    # Mutation check: drop ``refused_turn`` from either branch; both cases
    # fail, on the stored text or on the ERROR record.
    from langchain_core.messages import HumanMessage

    from src.services.agent.agent_execution_service import DeletedTurnRefused

    with caplog.at_level(logging.INFO):
        run = await _run_graph_route(
            monkeypatch,
            tombstoned=False,
            deleted_history=True,
            server_side_history=server_side_history,
            verified_input=[HumanMessage(content="Search my documents", id="turn")],
            deleted_turn=True,
        )
    run.deleted_turn_check.assert_awaited_once()
    assert run.deleted_turn_check.await_args.args[1] == str(run.thread.id)
    assert run.graph.astream_called is False
    assert any("event: error" in event for event in run.events)
    assert run.reconcile_count_at_assembly == []
    run.verified_build.assert_not_awaited()

    run.finalize.assert_awaited_once()
    stored = run.finalize.await_args.kwargs
    assert stored["error"] == DeletedTurnRefused.client_message
    assert stored["payload"]["message"] == DeletedTurnRefused.client_message
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []


async def test_live_thread_does_not_pay_for_the_deleted_turn_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _run_graph_route(monkeypatch, tombstoned=False)

    run.deleted_turn_check.assert_not_awaited()


@pytest.mark.parametrize("server_side_history", [True, False], ids=["on", "off"])
async def test_job_refuses_turn_that_names_a_deleted_message(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    server_side_history: bool,
) -> None:
    # Guard: backend/src/services/agent/agent_execution_service.py:3038-3041,
    # the ``newest_turn_row_is_deleted`` check in ``_run_agent_graph``.
    # Mutation check: make that ``if`` never true; both cases fail.
    #   pytest -q backend/tests/unit/api/test_agent_edit_resend_routes.py \
    #     -k refuses_turn_that_names_a_deleted_message
    #
    # The job's stored error is the refusal's own text, and a client fault
    # logs nothing at ERROR.
    # Guard: the ``except DeletedTurnRefused`` clause of ``_run_agent_graph``
    # (find it by name in agent_execution_service.py).
    # Mutation check: delete that clause; both cases fail, on the generic
    # retry text and on the ERROR record.
    from langchain_core.messages import HumanMessage

    from src.services.agent.agent_execution_service import DeletedTurnRefused
    from src.shared.enums import JobStatus

    with caplog.at_level(logging.INFO):
        run = await _run_execute_route(
            monkeypatch,
            tombstoned=False,
            deleted_history=True,
            server_side_history=server_side_history,
            verified_input=[HumanMessage(content="hi", id="turn")],
            deleted_turn=True,
        )
    run.deleted_turn_check.assert_awaited_once()
    assert run.deleted_turn_check.await_args.args[1] == str(run.thread.id)
    assert run.graph.entered is False
    run.verified_build.assert_not_awaited()
    assert run.legacy_calls == []

    failed = [
        call.args[1]
        for call in run.publish.await_args_list
        if call.args[1].get("status") == JobStatus.FAILED
    ]
    assert [status["error"] for status in failed] == [DeletedTurnRefused.client_message]
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []


async def test_job_stops_before_model_when_delete_repair_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _run_execute_route(monkeypatch, tombstoned=False, reconcile_error=True)
    assert run.graph.entered is False


@pytest.mark.parametrize("server_side_history", [True, False], ids=["on", "off"])
async def test_job_never_falls_back_to_resent_client_window_after_delete(
    monkeypatch: pytest.MonkeyPatch, server_side_history: bool
) -> None:
    from langchain_core.messages import HumanMessage

    verified = [HumanMessage(content="hi", id="verified-turn")]
    run = await _run_execute_route(
        monkeypatch,
        tombstoned=False,
        deleted_history=True,
        server_side_history=server_side_history,
        verified_input=verified,
    )
    assert run.graph.entered is True
    run.verified_build.assert_awaited_once()
    assert run.verified_build.await_args.args[2] == str(run.thread.id)
    assert run.verified_build.await_args.kwargs["current_user"] is run.user
    assert run.reconcile_count_at_verified_build == [1]
    assert run.legacy_calls == []
    assert run.graph.inputs[0]["messages"] is verified


async def test_job_refuses_deleted_history_turn_without_verified_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _run_execute_route(
        monkeypatch,
        tombstoned=False,
        deleted_history=True,
        server_side_history=False,
        verified_input=None,
    )
    assert run.graph.entered is False
    assert run.legacy_calls == []


async def test_execute_route_resyncs_when_tombstones_were_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _run_execute_route(monkeypatch, tombstoned=True)

    run.resync.assert_awaited_once()
    assert run.resync.await_args.kwargs["thread_id"] == str(run.thread.id)
    assert run.resync.await_args.kwargs["user"] is run.user


async def test_execute_route_does_not_resync_a_plain_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _run_execute_route(monkeypatch, tombstoned=False)

    run.resync.assert_not_awaited()
