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
from src.services.agent._nodes_tools import pending_create_draft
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

    reply, mixed = pending_create_draft(messages)

    running = status not in _TERMINAL
    assert mixed is (running and batched)
    assert (reply is not None) is (running and not batched)
    if reply is not None:
        assert f"Status: {status}\nTask ID: task-123" in reply.content
