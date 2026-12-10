"""A committed deletion keeps populated agent checkpoints on the live DB view."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Annotated, Any
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.graph.message import add_messages
from typing_extensions import NotRequired, TypedDict

from src.models.chat_message import ChatMessage, MessageRole
from src.services.agent import agent_execution_service as aes
from tests.unit.api.test_agent_history_deletion import history

pytestmark = pytest.mark.asyncio


class _RealState(TypedDict):
    messages: Annotated[list, add_messages]
    deleted_history_reconciled_count: NotRequired[int]


class _Graph:
    def __init__(self, messages: list[Any]) -> None:
        self.state: dict[str, Any] = {
            "messages": list(messages),
            "tool_executions": [{"id": "completed-tool", "result": "kept"}],
            "pending_confirmation": {"operation": "unrelated"},
        }
        self.fail_update = False
        self.updates = 0

    async def aget_state(self, _config: Any) -> Any:
        return SimpleNamespace(values=self.state)

    async def aupdate_state(
        self, _config: Any, values: dict[str, Any], *, as_node: str
    ) -> None:
        if self.fail_update:
            raise RuntimeError("checkpointer unavailable")
        assert as_node == "memory_save_node"
        self.state["messages"] = add_messages(
            self.state["messages"], values["messages"]
        )
        self.state.update(
            {key: value for key, value in values.items() if key != "messages"}
        )
        self.updates += 1


class _DB:
    def __init__(self) -> None:
        self.deleted = False
        self.fail_read = False

    async def scalar(self, _query: Any) -> Any:
        if self.fail_read:
            raise RuntimeError("database unavailable")
        return 1 if self.deleted else 0


def _setup(monkeypatch: pytest.MonkeyPatch, db: _DB, live_rows: list[Any]) -> None:
    class _Session:
        async def __aenter__(self) -> Any:
            return db

        async def __aexit__(self, *_args: Any) -> bool:
            return False

    async def _seed(_db: Any, _thread_id: str) -> list[Any]:
        # The DB selector returns the latest 40 live rows after GOO-949.
        return list(live_rows[-40:])

    monkeypatch.setattr(aes, "AsyncSessionLocal", lambda: _Session())
    monkeypatch.setattr(aes, "build_thread_seed_messages", _seed)


async def test_populated_checkpoint_removes_deleted_content_before_next_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db: Any = _DB()
    thread_id = str(uuid4())
    user = SimpleNamespace(id=uuid4(), organization_id=uuid4())
    live_rows = [HumanMessage(content=f"live-{i}", id=f"live-{i}") for i in range(41)]
    current_turn = HumanMessage(content="new turn", id="new-turn")
    live_rows.append(current_turn)
    _setup(monkeypatch, db, live_rows)
    graph = _Graph(
        [
            HumanMessage(content="deleted secret", id="deleted-user"),
            AIMessage(content="answer about secret", id="model-generated-answer"),
        ]
    )

    # Before the delete, no marker means a normal populated checkpoint is left
    # alone. The committed soft-delete row then becomes the pending marker.
    await aes.reconcile_deleted_thread_messages(
        db, graph, thread_id=thread_id, user=user
    )
    assert graph.updates == 0
    db.deleted = True
    await aes.reconcile_deleted_thread_messages(
        db, graph, thread_id=thread_id, user=user
    )

    messages = graph.state["messages"]
    assert [message.content for message in messages] == [
        message.content for message in live_rows[-40:]
    ]
    assert current_turn.id in {message.id for message in messages}
    assert "deleted secret" not in [message.content for message in messages]
    assert "answer about secret" not in [message.content for message in messages]
    assert graph.state["tool_executions"] == [
        {"id": "completed-tool", "result": "kept"}
    ]
    assert graph.state["pending_confirmation"] == {"operation": "unrelated"}
    assert graph.state["deleted_history_reconciled_count"] == 1

    # A later completed turn can have checkpoint-only assistant/tool context.
    # The matching marker keeps that valid content rather than reseeding the
    # checkpoint from DB on every subsequent turn.
    graph.state["messages"].append(
        AIMessage(content="checkpoint-only live answer", id="live-answer")
    )
    graph.state["messages"].append(
        ToolMessage(content="live tool result", id="live-tool", tool_call_id="call-1")
    )
    graph.state["messages"].append(
        HumanMessage(content="another live question", id="next-question")
    )
    later_editor = SimpleNamespace(id=uuid4(), organization_id=user.organization_id)
    await aes.reconcile_deleted_thread_messages(
        db, graph, thread_id=thread_id, user=later_editor
    )
    assert "checkpoint-only live answer" in [
        message.content for message in graph.state["messages"]
    ]
    assert "live tool result" in [
        message.content for message in graph.state["messages"]
    ]
    assert graph.updates == 1

    # A graph run that started before the deletion writes its old snapshot
    # after the repair. It restores the old marker together with old content;
    # the next fresh turn detects that marker and repairs HEAD again.
    graph.state["deleted_history_reconciled_count"] = 0
    graph.state["messages"].append(
        HumanMessage(content="deleted secret", id="stale-writer")
    )
    await aes.reconcile_deleted_thread_messages(
        db, graph, thread_id=thread_id, user=later_editor
    )
    assert "deleted secret" not in [
        message.content for message in graph.state["messages"]
    ]
    assert graph.updates == 2


async def test_real_graph_keeps_reconciliation_marker_through_later_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from langgraph.checkpoint.memory import MemorySaver
    from langgraph.graph import END, START, StateGraph

    builder = StateGraph(_RealState)
    builder.add_node("memory_save_node", lambda _state: {})
    builder.add_edge(START, "memory_save_node")
    builder.add_edge("memory_save_node", END)
    graph: Any = builder.compile(checkpointer=MemorySaver())
    thread_id = str(uuid4())
    config: Any = {"configurable": {"thread_id": thread_id}}
    user = SimpleNamespace(id=uuid4(), organization_id=uuid4())
    db: Any = _DB()
    _setup(monkeypatch, db, [HumanMessage(content="surviving", id="live")])

    await graph.ainvoke(
        {"messages": [HumanMessage(content="deleted secret", id="deleted")]},
        config,
    )
    db.deleted = True
    assert await aes.reconcile_deleted_thread_messages(
        db, graph, thread_id=thread_id, user=user
    )
    repaired = await graph.aget_state(config)
    assert repaired.values["deleted_history_reconciled_count"] == 1
    assert [message.content for message in repaired.values["messages"]] == ["surviving"]

    await graph.ainvoke(
        {
            "messages": [
                AIMessage(content="later answer", id="answer"),
                ToolMessage(
                    content="later tool output", id="tool", tool_call_id="call-1"
                ),
            ]
        },
        config,
    )
    later = await graph.aget_state(config)
    assert later.values["deleted_history_reconciled_count"] == 1
    assert await aes.reconcile_deleted_thread_messages(
        db, graph, thread_id=thread_id, user=user
    )
    retained = await graph.aget_state(config)
    assert [message.content for message in retained.values["messages"]] == [
        "surviving",
        "later answer",
        "later tool output",
    ]


async def test_failed_reconciliation_stops_turn_and_retries_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db: Any = _DB()
    db.deleted = True
    live_rows = [HumanMessage(content="kept", id="kept")]
    _setup(monkeypatch, db, live_rows)
    graph = _Graph([HumanMessage(content="deleted secret", id="deleted")])
    thread_id = str(uuid4())
    user = SimpleNamespace(id=uuid4(), organization_id=uuid4())

    graph.fail_update = True
    with pytest.raises(RuntimeError, match="could not be reconciled"):
        await aes.reconcile_deleted_thread_messages(
            db, graph, thread_id=thread_id, user=user
        )
    assert [message.content for message in graph.state["messages"]] == [
        "deleted secret"
    ]

    graph.fail_update = False
    await aes.reconcile_deleted_thread_messages(
        db, graph, thread_id=thread_id, user=user
    )
    assert [message.content for message in graph.state["messages"]] == ["kept"]

    db.fail_read = True
    with pytest.raises(RuntimeError, match="database unavailable"):
        await aes.reconcile_deleted_thread_messages(
            db, graph, thread_id=thread_id, user=user
        )


async def test_deleted_last_message_with_empty_checkpoint_is_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db: Any = _DB()
    db.deleted = True
    _setup(monkeypatch, db, [])
    graph = _Graph([])
    user = SimpleNamespace(id=uuid4(), organization_id=uuid4())

    assert await aes.reconcile_deleted_thread_messages(
        db, graph, thread_id=str(uuid4()), user=user
    )
    assert graph.state["messages"] == []
    assert graph.state["deleted_history_reconciled_count"] == 1
    assert graph.updates == 1


async def test_confirmation_requires_current_deletion_count_after_reconciliation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db: Any = _DB()
    db.deleted = True
    _setup(monkeypatch, db, [HumanMessage(content="live", id="live")])
    graph = _Graph([HumanMessage(content="old", id="old")])
    thread_id = str(uuid4())
    user = SimpleNamespace(id=uuid4(), organization_id=uuid4())

    # The saved interrupt predates the deletion, so its tool state cannot be
    # resumed until a fresh turn reconciles the checkpoint.
    assert not await aes.confirmation_history_is_current(
        db, thread_id, await graph.aget_state({})
    )
    await aes.reconcile_deleted_thread_messages(
        db, graph, thread_id=thread_id, user=user
    )
    assert await aes.confirmation_history_is_current(
        db, thread_id, await graph.aget_state({})
    )
    assert graph.state["pending_confirmation"] == {"operation": "unrelated"}

    # A later deletion increments the monotonic count. The prior checkpoint
    # marker is stale even if an in-flight graph writer still holds it.
    async def _two_deletions(_query: Any) -> int:
        return 2

    monkeypatch.setattr(db, "scalar", _two_deletions)
    assert not await aes.confirmation_history_is_current(
        db, thread_id, await graph.aget_state({})
    )


async def test_deletion_during_seed_read_retries_before_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db: Any = _DB()
    counts = iter([1, 2, 2])

    async def _count(_query: Any) -> int:
        return next(counts)

    db.scalar = _count  # type: ignore[method-assign]
    graph = _Graph([HumanMessage(content="old", id="old")])
    seed_reads = 0

    class _Session:
        async def __aenter__(self) -> Any:
            return db

        async def __aexit__(self, *_args: Any) -> bool:
            return False

    async def _seed(_db: Any, _thread_id: str) -> list[Any]:
        nonlocal seed_reads
        seed_reads += 1
        if seed_reads == 1:
            # A deletion committed just after this stale DB seed was read.
            return [HumanMessage(content="deleted secret", id="stale-seed")]
        return [HumanMessage(content="surviving", id="live-seed")]

    monkeypatch.setattr(aes, "AsyncSessionLocal", lambda: _Session())
    monkeypatch.setattr(aes, "build_thread_seed_messages", _seed)
    user = SimpleNamespace(id=uuid4(), organization_id=uuid4())

    assert await aes.reconcile_deleted_thread_messages(
        db, graph, thread_id=str(uuid4()), user=user
    )
    assert seed_reads == 2
    assert graph.state["deleted_history_reconciled_count"] == 2
    assert [message.content for message in graph.state["messages"]] == ["surviving"]


async def test_continuous_deletions_fail_closed_after_bounded_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db: Any = _DB()
    counts = iter([1, 2, 3, 4])

    async def _count(_query: Any) -> int:
        return next(counts)

    db.scalar = _count  # type: ignore[method-assign]
    _setup(monkeypatch, db, [HumanMessage(content="live", id="live")])
    graph = _Graph([HumanMessage(content="old", id="old")])
    user = SimpleNamespace(id=uuid4(), organization_id=uuid4())

    with pytest.raises(RuntimeError, match="changed during reconciliation"):
        await aes.reconcile_deleted_thread_messages(
            db, graph, thread_id=str(uuid4()), user=user
        )
    assert graph.updates == 3


async def test_committed_message_delete_repairs_populated_checkpoint(
    history: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise the committed soft-delete marker and seed against SQLite."""
    db = history.db
    thread_id = str(history.thread.id)
    surviving = ChatMessage(
        id=uuid4(),
        thread_id=history.thread.id,
        user_id=history.user.id,
        role=MessageRole.USER,
        content="surviving turn",
        client_message_id=uuid4(),
    )
    newest = ChatMessage(
        id=uuid4(),
        thread_id=history.thread.id,
        user_id=history.user.id,
        role=MessageRole.USER,
        content="new turn",
        client_message_id=uuid4(),
    )
    db.add_all([surviving, newest])
    await db.commit()
    graph = _Graph(
        [
            HumanMessage(content=str(history.message.content), id="old-client-id"),
            AIMessage(content="model generated reply", id="model-generated-id"),
            HumanMessage(
                content=str(surviving.content), id=str(surviving.client_message_id)
            ),
        ]
    )

    class _Session:
        async def __aenter__(self) -> Any:
            return db

        async def __aexit__(self, *_args: Any) -> bool:
            return False

    monkeypatch.setattr(aes, "AsyncSessionLocal", lambda: _Session())
    history.message.is_deleted = True
    await db.commit()
    assert await aes.deleted_thread_message_count(db, thread_id) == 1

    await aes.reconcile_deleted_thread_messages(
        db, graph, thread_id=thread_id, user=history.user
    )
    assert [message.content for message in graph.state["messages"]] == [
        "surviving turn",
        "new turn",
    ]
    assert graph.state["tool_executions"] == [
        {"id": "completed-tool", "result": "kept"}
    ]
