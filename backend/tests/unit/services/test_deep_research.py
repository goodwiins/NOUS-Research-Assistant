"""Exercise the optional research path without network calls or provider keys."""

import sys
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from src.core.config import get_settings
from src.services.agent import _nodes_llm, deep_research, llm_factory
from src.services.agent.arxiv_citations import VERIFY_TAG
from src.services.agent.state import AgentState
from src.services.agent.subgraphs.research_agent import research_llm_node
from src.services.agent.tools import search_arxiv

pytestmark = pytest.mark.unit


@pytest.fixture
def turn(monkeypatch: pytest.MonkeyPatch) -> AgentState:
    settings = get_settings()
    for key, value in dict(
        AGENT_DEEP_RESEARCH_ENABLED=True,
        ENVIRONMENT="dev",
        NOUS_LLM_PROVIDER="openai",
        OPENAI_AGENT_MODEL="gpt-6-luna",
    ).items():
        monkeypatch.setattr(settings, key, value)
    return cast(
        AgentState,
        dict(
            messages=[
                HumanMessage(
                    content="Search arXiv for papers on visual tokens. Compare the results."
                )
            ],
            page_context={},
        ),
    )


@pytest.mark.parametrize(
    "key,value",
    [
        ("AGENT_DEEP_RESEARCH_ENABLED", False),
        ("ENVIRONMENT", "production"),
        ("ENVIRONMENT", "development"),
        ("NOUS_LLM_PROVIDER", "configured"),
        ("OPENAI_AGENT_MODEL", "other"),
    ],
)
def test_requires_explicit_dev_configuration(
    turn: AgentState, monkeypatch: pytest.MonkeyPatch, key: str, value: Any
) -> None:
    assert deep_research.eligible(turn)
    monkeypatch.setattr(get_settings(), key, value)
    assert not deep_research.eligible(turn)


@pytest.mark.parametrize(
    "context",
    [
        dict(attachment_ids=["doc"]),
        dict(model="override"),
        dict(reasoning_effort="high"),
        dict(page_context={"project_id": "p"}),
        dict(retrieved_contexts=["private"]),
        dict(project_skill_catalog=["skill"]),
        dict(document_only=True),
        dict(pending_confirmation=True),
        dict(messages=[HumanMessage(content="Search arXiv for papers and save them.")]),
        dict(messages=[HumanMessage(content="What is a transformer?")]),
    ],
)
def test_other_requests_stay_on_nous(turn: AgentState, context: dict[str, Any]) -> None:
    assert not deep_research.eligible(cast(AgentState, {**turn, **context}))


def action(tool: str = "search_arxiv") -> AIMessage:
    return AIMessage(
        content="hidden",
        tool_calls=[dict(name=tool, id="call", args={"query": "visual tokens"})],
    )


@pytest.mark.asyncio
async def test_projection_and_missing_overlay(
    turn: AgentState, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_nodes_llm, "tools_for_runtime_projection", lambda *a, **k: [])
    assert await deep_research.deep_turn(turn, {}) is None
    monkeypatch.setattr(
        _nodes_llm, "tools_for_runtime_projection", lambda *a, **k: [search_arxiv]
    )
    monkeypatch.setitem(sys.modules, "deepagents", None)
    assert await deep_research.deep_turn(turn, {}) is None


@pytest.mark.asyncio
async def test_stop_before_tools_and_verify_final(
    turn: AgentState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The NOUS tool executor owns every read. The UI receives checked text."""
    invoke = AsyncMock()
    monkeypatch.setattr(
        _nodes_llm, "tools_for_runtime_projection", lambda *a, **k: [search_arxiv]
    )
    monkeypatch.setattr(llm_factory, "build_synthesis_llm", lambda **kw: object())
    monkeypatch.setitem(
        sys.modules,
        "deepagents",
        SimpleNamespace(create_deep_agent=lambda **kw: SimpleNamespace(ainvoke=invoke)),
    )
    monkeypatch.setitem(
        sys.modules,
        "langchain.agents.middleware",
        SimpleNamespace(
            wrap_model_call=lambda f: f, after_model=lambda **kw: lambda f: f
        ),
    )
    for invalid in [action("save"), AIMessage(content="no tool")]:
        invoke.return_value = {"messages": [invalid]}
        assert await deep_research.deep_turn(turn, {}) is None
    invoke.return_value = {"messages": [action()]}
    call = (await research_llm_node(turn, {}))["messages"][0]
    assert call.content == ""
    assert call.response_metadata["deep_research"]
    assert invoke.await_args is not None
    assert invoke.await_args.kwargs["interrupt_before"] == ["tools"]
    assert VERIFY_TAG in invoke.await_args.kwargs["config"]["tags"]
    tool = ToolMessage(
        content='{"papers":[{"id":"2301.12345","title":"Visual tokens"}]}',
        tool_call_id="call",
    )
    turn["messages"].extend([call, tool])
    assert deep_research.eligible(turn)
    invoke.return_value = {"messages": [AIMessage(content="arXiv:2401.99999")]}
    answer = (await research_llm_node(turn, {}))["messages"][0]
    assert answer.response_metadata["arxiv_checked"]
    assert "2401.99999" not in answer.text
    invoke.return_value = {"messages": [action()]}
    assert await deep_research.deep_turn(turn, {}) is None
    for invalid_tool in [
        tool.model_copy(update={"tool_call_id": "other"}),
        tool.model_copy(update={"content": "broken"}),
        tool.model_copy(update={"status": "error"}),
        tool.model_copy(update={"content": '{"error":"failed"}'}),
    ]:
        turn["messages"][-1] = invalid_tool
        assert not deep_research.eligible(turn)
    turn["messages"][-1] = tool
    turn["messages"][1] = action()
    assert not deep_research.eligible(turn)
