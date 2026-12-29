"""The main path ends the turn on a pending draft, as the writing lane does.

GOO-472: ``general`` can call ``create_draft``. A pending draft must not go back
to the model with tools bound, or it could ask to start a second one.

Mutation check: drop the ``pending_create_draft`` call in ``llm_node`` and this
file fails.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig

from src.services.agent._nodes_llm import llm_node
from src.services.agent._nodes_tools import _batch_messages, pending_create_draft
from src.services.research.draft_generation_service import DraftGenerationStatus

pytestmark = pytest.mark.unit

_PENDING = {
    "status": "pending",
    "task_id": "task-123",
    "message": "Draft generation started.",
}
_PROJECT_ID = "00000000-0000-0000-0000-000000000001"


def _state(*names: str) -> dict[str, Any]:
    return {
        "intent": "general",
        "messages": [
            HumanMessage(content="Create a draft about retrieval."),
            AIMessage(
                content="",
                tool_calls=[{"id": f"{n}-call", "name": n, "args": {}} for n in names],
            ),
            *(
                ToolMessage(
                    content=json.dumps(
                        _PENDING if n == "create_draft" else {"status": "completed"}
                    ),
                    tool_call_id=f"{n}-call",
                )
                for n in names
            ),
        ],
    }


def _forbid(*_args: Any, **_kwargs: Any) -> None:
    raise AssertionError("this model must not be built")


@pytest.mark.asyncio
async def test_pending_draft_ends_the_turn_without_a_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("src.services.agent.graph._build_llm", _forbid)
    monkeypatch.setattr("src.services.agent.llm_factory.build_synthesis_llm", _forbid)

    result = await llm_node(_state("create_draft"), config={})

    assert result["messages"][0].content == (
        "Draft generation started.\n\nStatus: pending\nTask ID: task-123"
    )
    assert not result["messages"][0].tool_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("reasoning_effort", [None, "high"])
async def test_mixed_batch_is_synthesized_with_no_tools(
    monkeypatch: pytest.MonkeyPatch, reasoning_effort: str | None
) -> None:
    model = MagicMock()
    model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(return_value=AIMessage(content="Summary; draft pending."))

    def build(*_args: Any, **_kwargs: Any) -> MagicMock:
        return model

    synthesis, main = "llm_factory.build_synthesis_llm", "graph._build_llm"
    used, unused = (main, synthesis) if reasoning_effort else (synthesis, main)
    monkeypatch.setattr(f"src.services.agent.{used}", build)
    monkeypatch.setattr(f"src.services.agent.{unused}", _forbid)
    state = _state("summarize_document", "create_draft")
    state["reasoning_effort"] = reasoning_effort

    result = await llm_node(state, config={})

    assert model.bind_tools.call_args.args[0] == []
    assert result["messages"][0].content == "Summary; draft pending."
    system_text = "\n".join(
        str(message.content)
        for message in model.ainvoke.await_args_list[0].args[0]
        if isinstance(message, SystemMessage)
    )
    assert "pending and terminal" in system_text


@pytest.mark.asyncio
async def test_failed_draft_call_still_reaches_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = MagicMock()
    model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(return_value=AIMessage(content="It failed."))
    monkeypatch.setattr("src.services.agent.graph._build_llm", lambda **_: model)
    monkeypatch.setattr(
        "src.services.agent.llm_factory.build_synthesis_llm", lambda **_: model
    )
    state = _state("create_draft")
    state["messages"][-1].status = "error"

    await llm_node(state, config={})

    assert model.bind_tools.call_args.args[0]


@pytest.mark.asyncio
async def test_approved_pending_draft_runs_once_through_the_main_graph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from langgraph.checkpoint.memory import MemorySaver
    from langgraph.types import Command

    from src.services.agent import _builders, _nodes_tools, graph

    async def preprocess(_state: Any) -> dict[str, Any]:
        # Real preprocessing anchors a turn's writes the same way.
        return {
            "intent": "general",
            "tool_operation_protocol_version": 1,
            "tool_operation_turn_id": "turn-1",
        }

    async def save(_state: Any, config: RunnableConfig) -> dict[str, Any]:
        return {}

    call = {
        "id": "draft-call",
        "name": "create_draft",
        "args": {"themes": ["retrieval"], "project_id": _PROJECT_ID},
    }
    model = MagicMock()
    model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(return_value=AIMessage(content="", tool_calls=[call]))
    execute = AsyncMock(return_value=dict(_PENDING))
    monkeypatch.setattr(_builders, "preprocessing_node", preprocess)
    monkeypatch.setattr(_builders, "memory_save_node", save)
    monkeypatch.setattr(graph, "_build_llm", lambda **_: model)
    monkeypatch.setattr("src.services.agent.llm_factory.build_synthesis_llm", _forbid)
    monkeypatch.setattr(graph, "_get_execute_tool", lambda: execute)
    monkeypatch.setattr(_nodes_tools, "record_hitl_decision", AsyncMock())

    compiled = _builders.build_agent_graph().compile(checkpointer=MemorySaver())
    config: RunnableConfig = {
        "configurable": {
            "thread_id": "goo-472",
            "user_id": "00000000-0000-0000-0000-000000000002",
            "organization_id": "00000000-0000-0000-0000-000000000003",
        }
    }
    paused = await compiled.ainvoke(
        {"messages": [HumanMessage(content="Create a draft about retrieval.")]}, config
    )

    assert paused["__interrupt__"][0].value["tools"][0]["name"] == "create_draft"
    execute.assert_not_awaited()

    done = await compiled.ainvoke(Command(resume={"confirmed": True}), config)

    execute.assert_awaited_once()
    model.ainvoke.assert_awaited_once()
    assert "Task ID: task-123" in done["messages"][-1].content


_TERMINAL = {"completed", "failed", "cancelled", "interrupted"}
_ALL_STATUSES = sorted(
    value for name, value in vars(DraftGenerationStatus).items() if name.isupper()
)


@pytest.mark.parametrize("status", _ALL_STATUSES)
@pytest.mark.parametrize("batched", [False, True])
def test_every_running_status_ends_the_turn(status: str, batched: bool) -> None:
    """``create_draft`` returns the live status when its bounded wait runs out."""
    names = ["summarize_document", "create_draft"] if batched else ["create_draft"]
    messages = _state(*names)["messages"]
    messages[-1].content = json.dumps({**_PENDING, "status": status})

    reply, guidance = pending_create_draft(messages)

    running = status not in _TERMINAL
    assert bool(guidance) is (running and batched)
    assert (reply is not None) is (running and not batched)
    for text in filter(None, (reply and reply.content, guidance)):
        assert f"Status: {status}\nTask ID: task-123" in text


# Repeats a project name that the fabricated-search guard reads as a claim.
_CLAIM_LIKE = "Draft started for 'How I searched the knowledge graph'."
_LANES = [("general", "llm_node"), ("writing", "writing_llm_node")]


def _draft_batch(*results: dict[str, Any]) -> list[Any]:
    calls = [
        {"id": f"draft-{i}", "name": "create_draft", "args": {}}
        for i in range(len(results))
    ]
    return [
        HumanMessage(content="Create two drafts."),
        AIMessage(content="", tool_calls=calls),
        *(
            ToolMessage(
                content=json.dumps(result),
                tool_call_id=call["id"],
                status="error" if "error" in result else "success",
            )
            for call, result in zip(calls, results)
        ),
    ]


def test_reply_reports_every_draft_in_the_batch() -> None:
    reply, _ = pending_create_draft(
        _draft_batch(
            {"status": "completed", "task_id": "task-a", "message": "Draft ready."},
            {"status": "generating", "task_id": "task-b", "message": "Started."},
            {"status": "failed", "task_id": "task-c", "message": "secret trace"},
            {"error": "secret conflict"},
        )
    )

    assert reply is not None
    for text in ("Draft ready.", "task-a", "task-b", "task-c", "did not succeed"):
        assert text in reply.content
    assert "secret" not in reply.content


def test_running_draft_without_a_message_still_ends_the_turn() -> None:
    reply, _ = pending_create_draft(_draft_batch({"status": "pending"}))

    assert reply is not None and "Status: pending" in reply.content


def test_a_draft_from_an_earlier_turn_does_not_close_this_one() -> None:
    messages = [*_draft_batch(_PENDING), HumanMessage(content="Search arXiv.")]

    assert pending_create_draft(messages) == (None, "")


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", [lane for lane, _ in _LANES])
@pytest.mark.parametrize("draft_first", [False, True])
async def test_reused_call_id_does_not_hide_a_running_draft(
    monkeypatch: pytest.MonkeyPatch, lane: str, draft_first: bool
) -> None:
    from src.services.agent.subgraphs.writing_agent import writing_llm_node

    monkeypatch.setattr("src.services.agent.graph._build_llm", _forbid)
    monkeypatch.setattr("src.services.agent.llm_factory.build_synthesis_llm", _forbid)
    batches = [
        [
            AIMessage(
                content="", tool_calls=[{"id": "call-1", "name": name, "args": {}}]
            ),
            ToolMessage(content=json.dumps(result), tool_call_id="call-1"),
        ]
        for name, result in (
            ("list_projects", {"status": "completed"}),
            ("create_draft", {**_PENDING, "status": "generating"}),
        )
    ]
    if draft_first:
        batches.reverse()
    messages = [HumanMessage(content="Create a draft."), *batches[0], *batches[1]]

    node = writing_llm_node if lane == "writing" else llm_node
    result = await node({"intent": lane, "messages": messages}, config={})

    assert "Status: generating\nTask ID: task-123" in result["messages"][0].content


@pytest.mark.parametrize("first", ["failed", "reviewing"])
def test_terminal_notice_names_the_other_drafts_in_the_batch(first: str) -> None:
    def execution(status: str, task_id: str) -> dict[str, Any]:
        result = {"status": status, "task_id": task_id, "error": "secret trace"}
        return {"tool_name": "create_draft", "result": result}

    running = execution("generating", "b" * 12)
    done = execution("completed", "c" * 12)

    notice = _batch_messages([], [running, execution(first, "a" * 12), done])[-1]

    assert f"Another draft is still running. Task ID: {'b' * 12}." in notice.content
    assert f"Another draft is complete. Task ID: {'c' * 12}." in notice.content
    assert "a" * 12 in notice.content and "secret" not in notice.content
    assert _batch_messages([], [running, done]) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", [lane for lane, _ in _LANES])
async def test_oversized_batch_stays_closed_after_trimming(
    monkeypatch: pytest.MonkeyPatch, lane: str
) -> None:
    from src.services.agent.graph import _sanitize_messages
    from src.services.agent.subgraphs.writing_agent import writing_llm_node

    model = MagicMock()
    model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(return_value=AIMessage(content="Draft pending."))
    monkeypatch.setattr("src.services.agent.graph._build_llm", lambda **_: model)
    monkeypatch.setattr(
        "src.services.agent.llm_factory.build_synthesis_llm", lambda **_: model
    )
    state = _state("summarize_document", "create_draft")
    state["intent"] = lane
    state["messages"][2].content = json.dumps({"summary": "word " * 40_000})
    kept = _sanitize_messages(state["messages"])
    assert not any(isinstance(message, ToolMessage) for message in kept)

    node = writing_llm_node if lane == "writing" else llm_node
    await node(state, config={})

    assert model.bind_tools.call_args.args[0] == []
    system_text = str(model.ainvoke.await_args_list[0].args[0])
    assert "Task ID: task-123" in system_text


@pytest.mark.asyncio
@pytest.mark.parametrize("lane,node_name", _LANES)
@pytest.mark.parametrize("status", ["pending", "generating"])
@pytest.mark.parametrize("mixed", [False, True])
async def test_reflection_cannot_reopen_execution_while_a_draft_runs(
    monkeypatch: pytest.MonkeyPatch,
    lane: str,
    node_name: str,
    status: str,
    mixed: bool,
) -> None:
    """A major verdict must not bind the tools again (compiled graph)."""
    from langgraph.checkpoint.memory import MemorySaver
    from langgraph.types import Command

    from src.services.agent import _builders, _nodes_tools, graph

    async def preprocess(_state: Any) -> dict[str, Any]:
        return {
            "intent": lane,
            "tool_operation_protocol_version": 1,
            "tool_operation_turn_id": "turn-1",
        }

    async def save(_state: Any, config: RunnableConfig) -> dict[str, Any]:
        return {}

    calls = [
        {
            "id": "draft-call",
            "name": "create_draft",
            "args": {"themes": ["retrieval"], "project_id": _PROJECT_ID},
        }
    ]
    if mixed:
        calls.append(
            {
                "id": "summary-call",
                "name": "summarize_document",
                "args": {"document_id": _PROJECT_ID},
            }
        )

    bound: list[int] = []
    model = MagicMock()

    def bind(tools: list[Any], **_kwargs: Any) -> MagicMock:
        bound.append(len(tools))
        return model

    async def execute(*, tool_name: str, **_kwargs: Any) -> dict[str, Any]:
        if tool_name == "create_draft":
            return {**_PENDING, "status": status, "message": _CLAIM_LIKE}
        return {"status": "completed", "summary": "Short."}

    model.bind_tools.side_effect = bind
    model.ainvoke = AsyncMock(
        side_effect=[
            AIMessage(content="", tool_calls=calls),
            AIMessage(content="I searched the knowledge graph. Draft running."),
            AIMessage(content="The summary is done. The draft is running."),
        ]
    )
    monkeypatch.setattr(_builders, "preprocessing_node", preprocess)
    monkeypatch.setattr(_builders, "memory_save_node", save)
    monkeypatch.setattr(graph, "_build_llm", lambda **_: model)
    monkeypatch.setattr(
        "src.services.agent.llm_factory.build_synthesis_llm", lambda **_: model
    )
    monkeypatch.setattr(graph, "_get_execute_tool", lambda: execute)
    monkeypatch.setattr(_nodes_tools, "record_hitl_decision", AsyncMock())

    compiled = _builders.build_agent_graph().compile(checkpointer=MemorySaver())
    config: RunnableConfig = {
        "configurable": {
            "thread_id": f"goo-472-{node_name}",
            "user_id": "00000000-0000-0000-0000-000000000002",
            "organization_id": "00000000-0000-0000-0000-000000000003",
        }
    }
    await compiled.ainvoke(
        {"messages": [HumanMessage(content="Create a draft about retrieval.")]}, config
    )
    done = await compiled.ainvoke(Command(resume={"confirmed": True}), config)

    assert bound[0] > 0
    assert bound[1:] == ([0, 0] if mixed else [])
    final = done["messages"][-1].content
    if mixed:
        assert final == "The summary is done. The draft is running."
    else:
        assert final == f"{_CLAIM_LIKE}\n\nStatus: {status}\nTask ID: task-123"
        assert [m.content for m in done["messages"]].count(final) == 1
