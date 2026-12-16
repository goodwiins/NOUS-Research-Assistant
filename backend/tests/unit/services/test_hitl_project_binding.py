"""Approval shows the same project argument that a resumed tool executes."""

from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables import RunnableConfig

from src.services.agent._nodes_llm import llm_node
from src.services.agent._nodes_tools import (
    _execute_single_tool,
    freeze_destructive_tool_calls,
    has_unapproved_project_target,
    interrupt_node,
)
from src.services.agent.subgraphs.research_agent import (
    research_interrupt_node,
    research_llm_node,
)
from src.services.agent.subgraphs.writing_agent import (
    writing_interrupt_node,
    writing_llm_node,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_ORIGINAL_PAGE = {"type": "project", "project_id": "project-approved"}
_CHANGED_PAGE = {"type": "project", "project_id": "project-later"}


def _raw_note_call(*, valid: bool = True) -> AIMessage:
    args = {"content": "Body"}
    if valid:
        args["title"] = "Title"
    return AIMessage(
        content="",
        tool_calls=[{"id": "call-1", "name": "create_project_note", "args": args}],
    )


def _config() -> RunnableConfig:
    return {
        "configurable": {
            "user_id": str(uuid4()),
            "organization_id": str(uuid4()),
            "thread_id": "thread-1",
        }
    }


@pytest.mark.parametrize("node", [llm_node, research_llm_node, writing_llm_node])
async def test_llm_nodes_checkpoint_resolved_destructive_args(node: Any) -> None:
    raw = _raw_note_call()
    llm = MagicMock()
    llm.bind_tools.return_value.ainvoke = AsyncMock(return_value=raw)
    state = {
        "messages": [HumanMessage(content="Create a project note")],
        "page_context": _ORIGINAL_PAGE,
        "retrieved_contexts": [],
        "intent": "writing",
        "tool_loop_count": 0,
    }
    with (
        patch("src.services.agent.graph._build_llm", return_value=llm),
        patch("src.services.agent.llm_factory.build_synthesis_llm", return_value=llm),
        patch("src.services.agent.llm_factory.build_lightweight_llm", return_value=llm),
    ):
        result = await node(state, _config())

    saved_call = result["messages"][0].tool_calls[0]
    assert saved_call["args"] == {
        "title": "Title",
        "content": "Body",
        "project_id": "project-approved",
        "tags": None,
    }
    assert "project_id" not in raw.tool_calls[0]["args"]


@pytest.mark.parametrize(
    "node,interrupt_path",
    [
        (interrupt_node, "src.services.agent._nodes_tools.interrupt"),
        (
            research_interrupt_node,
            "src.services.agent.subgraphs._factory.interrupt",
        ),
        (
            writing_interrupt_node,
            "src.services.agent.subgraphs._factory.interrupt",
        ),
    ],
)
async def test_main_and_specialist_approval_and_audit_show_frozen_target(
    node: Any, interrupt_path: str
) -> None:
    assert node is not None
    saved = freeze_destructive_tool_calls(_raw_note_call(), _ORIGINAL_PAGE)
    approval: dict[str, Any] = {}

    def confirm(payload: dict[str, Any]) -> dict[str, bool]:
        approval.update(payload)
        return {"confirmed": True}

    with (
        patch(interrupt_path, side_effect=confirm),
        patch(
            "src.services.agent._nodes_tools._write_hitl_audit_row",
            new_callable=AsyncMock,
        ) as audit,
    ):
        result = await node({"messages": [saved]}, _config())

    assert result["user_confirmed"] is True
    assert approval["tools"][0]["args"]["project_id"] == "project-approved"
    assert audit.await_args is not None
    assert audit.await_args.kwargs["tool_args"][0]["project_id"] == "project-approved"


async def test_approved_target_survives_page_context_change() -> None:
    saved = freeze_destructive_tool_calls(_raw_note_call(), _ORIGINAL_PAGE)
    approval: dict[str, Any] = {}

    def confirm(payload: dict[str, Any]) -> dict[str, bool]:
        approval.update(payload)
        return {"confirmed": True}

    with (
        patch("src.services.agent._nodes_tools.interrupt", side_effect=confirm),
        patch(
            "src.services.agent._nodes_tools._write_hitl_audit_row",
            new_callable=AsyncMock,
        ),
    ):
        await interrupt_node(
            {"messages": [saved], "page_context": _CHANGED_PAGE}, _config()
        )

    executor = AsyncMock(return_value={"status": "success"})
    with patch("src.services.agent.graph._get_execute_tool", return_value=executor):
        result = await _execute_single_tool(
            cast(dict[str, Any], saved.tool_calls[0]),
            _config(),
            _CHANGED_PAGE,
            {"tool_operation_protocol_version": 1, "tool_operation_turn_id": "turn-1"},
        )

    assert approval["tools"][0]["args"]["project_id"] == "project-approved"
    assert executor.await_args is not None
    assert executor.await_args.kwargs["args"]["project_id"] == "project-approved"
    assert result["execution"]["status"] == "completed"


async def test_invalid_destructive_args_still_fail_before_dispatch() -> None:
    saved = freeze_destructive_tool_calls(_raw_note_call(valid=False), _ORIGINAL_PAGE)
    assert saved.tool_calls[0]["args"]["project_id"] == "project-approved"
    executor = AsyncMock(return_value={"status": "success"})

    with patch("src.services.agent.graph._get_execute_tool", return_value=executor):
        result = await _execute_single_tool(
            cast(dict[str, Any], saved.tool_calls[0]),
            _config(),
            _CHANGED_PAGE,
            {"tool_operation_protocol_version": 1, "tool_operation_turn_id": "turn-1"},
        )

    executor.assert_not_awaited()
    assert result["execution"]["status"] == "failed"


@pytest.mark.parametrize(
    "node,interrupt_path",
    [
        (interrupt_node, "src.services.agent._nodes_tools.interrupt"),
        (
            research_interrupt_node,
            "src.services.agent.subgraphs._factory.interrupt",
        ),
        (
            writing_interrupt_node,
            "src.services.agent.subgraphs._factory.interrupt",
        ),
    ],
)
async def test_legacy_pending_approval_cannot_inject_hidden_target_on_resume(
    node: Any, interrupt_path: str
) -> None:
    assert node is not None
    raw = _raw_note_call()
    approval: dict[str, Any] = {}

    def confirm(payload: dict[str, Any]) -> dict[str, bool]:
        approval.update(payload)
        return {"confirmed": True}

    with (
        patch(interrupt_path, side_effect=confirm),
        patch(
            "src.services.agent._nodes_tools._write_hitl_audit_row",
            new_callable=AsyncMock,
        ) as audit,
    ):
        result = await node(
            {"messages": [raw], "page_context": _ORIGINAL_PAGE}, _config()
        )

    assert "project_id" not in approval["tools"][0]["args"]
    assert result["user_confirmed"] is False
    assert "project was missing" in result["messages"][-1].content
    assert audit.await_args is not None
    assert audit.await_args.kwargs["confirmed"] is True


def test_legacy_guard_leaves_projectless_and_explicit_targets_alone() -> None:
    assert not has_unapproved_project_target(
        [{"id": "call-2", "name": "create_project", "args": {"name": "New"}}],
        _ORIGINAL_PAGE,
    )
    assert not has_unapproved_project_target(
        [
            {
                "id": "call-1",
                "name": "create_project_note",
                "args": {
                    "title": "Title",
                    "content": "Body",
                    "project_id": "project-approved",
                },
            }
        ],
        _CHANGED_PAGE,
    )
