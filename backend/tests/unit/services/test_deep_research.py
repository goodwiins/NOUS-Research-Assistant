"""Exercise the optional research path without network calls or provider keys."""

import asyncio
import json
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
        dict(project_memories=[{"value": "Use APA citations"}]),
        dict(project_skill_catalog=["skill"]),
        dict(document_only=True),
        dict(pending_confirmation=True),
        dict(messages=[HumanMessage(content="Search arXiv for papers and save them.")]),
        dict(messages=[HumanMessage(content="What is a transformer?")]),
    ],
)
def test_other_requests_stay_on_nous(turn: AgentState, context: dict[str, Any]) -> None:
    assert not deep_research.eligible(cast(AgentState, {**turn, **context}))


@pytest.mark.parametrize(
    "follow_up",
    [
        ". Run Python to plot their publication years.",
        " and plot their publication years",
        ", then compute the median year",
        ". Can you calculate how many appeared each year?",
        ". Chart the results by year.",
        ". Show me a bar chart of the years.",
        " using Python",
        ". Check the knowledge base for related work.",
        ". Write a note about the best one.",
    ],
)
def test_requests_needing_other_tools_stay_on_nous(
    turn: AgentState, follow_up: str
) -> None:
    """The reader only has search_arxiv, so it cannot finish these requests."""
    turn["messages"] = [
        HumanMessage(content=f"Search arXiv for papers on visual tokens{follow_up}")
    ]
    assert not deep_research.eligible(turn)


@pytest.mark.parametrize(
    "topic",
    [
        "Python code generation",
        "chart understanding and graph neural networks",
        "plot generation in stories",
        "knowledge base completion",
        "how to compute attention efficiently. Compare two results.",
    ],
)
def test_topics_naming_tools_can_use_reader(turn: AgentState, topic: str) -> None:
    turn["messages"] = [HumanMessage(content=f"Search arXiv for papers on {topic}")]
    assert deep_research.eligible(turn)


@pytest.mark.parametrize(
    "request_text",
    [
        "Search arXiv for papers related to our earlier conversation.",
        "Search arXiv for more papers like those we discussed.",
        "Search arXiv for papers based on saved preferences.",
        "Search arXiv for papers about my interests.",
        "Search arXiv for papers like the last one.",
    ],
)
def test_personalized_search_stays_on_nous(turn: AgentState, request_text: str) -> None:
    turn["user_memories"] = [{"value": {"query": "private topic"}}]
    turn["messages"] = [HumanMessage(content=request_text)]
    assert not deep_research.eligible(turn)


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
    memories = [{"value": {"query": "private topic", "intent": "insight"}}]
    turn["user_memories"] = memories
    assert deep_research.eligible(turn)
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
    assert "private topic" not in str(invoke.await_args.args[0])
    assert invoke.await_args.kwargs["interrupt_before"] == ["tools"]
    assert VERIFY_TAG in invoke.await_args.kwargs["config"]["tags"]
    tool = ToolMessage(
        content='{"papers":[{"id":"2301.12345","title":"Visual tokens"}]}',
        tool_call_id="call",
    )
    turn["messages"].extend([call, tool])
    assert deep_research.eligible(turn)
    # The Responses API reports truncation here instead of in finish_reason.
    for metadata in [
        {"status": "incomplete"},
        {"incomplete_details": {"reason": "max_output_tokens"}},
        {"status": "failed"},
        {"status": "cancelled"},
        {"finish_reason": "length"},
    ]:
        partial = AIMessage(content="Cut off mid", response_metadata=metadata)
        invoke.return_value = {"messages": [partial]}
        assert await deep_research.deep_turn(turn, {}) is None, metadata
    complete = AIMessage(content="Done.", response_metadata={"status": "completed"})
    invoke.return_value = {"messages": [complete]}
    assert await deep_research.deep_turn(turn, {}) is not None
    invoke.return_value = {"messages": [AIMessage(content="arXiv:2401.99999")]}
    answer = (await research_llm_node(turn, {}))["messages"][0]
    assert answer.response_metadata["arxiv_checked"]
    assert "2401.99999" not in answer.text
    tool.content = json.dumps(
        {
            "papers": [
                {
                    "id": "2301.12345v2",
                    "title": "Visual tokens",
                    "abstract": "A new\ncontrastive objecti",
                },
                {
                    "id": "2302.54321",
                    "title": "Other",
                    "abstract": "A contrastive objective",
                },
            ]
        }
    )
    for bad in [
        "arXiv:2301.12345 “contrastive objective”",
        'arXiv:2301.12345 "A contrastive objective"',
        "arXiv:2301.12345 “new contrastive” and “a false claim”",
        "arXiv:2301.12345, arXiv:2302.54321 “A contrastive objective”",
        "“A contrastive objective”",
        "arXiv:2301.12345 “new contrastive",
        "arXiv:2301.12345 Unsupported claim",
    ]:
        invoke.return_value = {"messages": [AIMessage(content=bad)]}
        rejected = (await research_llm_node(turn, {}))["messages"][0]
        assert rejected.response_metadata["arxiv_quotes_verified"] is False
        assert "2301.12345" not in rejected.text
        assert bad not in rejected.text
    good = (
        'arXiv:2301.12345 “new contrastive”\narXiv:2302.54321 "A contrastive objective"'
    )
    invoke.return_value = {"messages": [AIMessage(content=good)]}
    verified = (await research_llm_node(turn, {}))["messages"][0]
    assert verified.text == good
    assert verified.response_metadata["arxiv_quotes_verified"] is True
    assert "private topic" not in str(invoke.await_args.args[0])
    assert turn["user_memories"] == memories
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


@pytest.mark.asyncio
async def test_stalled_reader_shares_the_model_step_deadline(
    turn: AgentState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hung provider costs one step budget, not one for each path."""
    from src.services.agent import graph
    from src.services.agent.subgraphs import research_agent

    clock = [100.0]
    timeouts: list[float] = []

    async def stall(awaitable: Any, timeout: float) -> None:
        awaitable.close()
        timeouts.append(timeout)
        clock[0] += timeout
        raise asyncio.TimeoutError

    monkeypatch.setattr(graph, "AGENT_LLM_TIMEOUT_SECONDS", 50)
    monkeypatch.setattr(
        graph, "_build_llm", lambda **kw: SimpleNamespace(bind_tools=lambda *a, **k: a)
    )
    monkeypatch.setattr(
        research_agent,
        "asyncio",
        SimpleNamespace(wait_for=stall, TimeoutError=asyncio.TimeoutError),
    )
    monkeypatch.setattr(
        research_agent,
        "time",
        SimpleNamespace(monotonic=lambda: clock[0]),
        raising=False,
    )

    result = await research_llm_node(turn, {})

    assert result["last_error"] == "research_llm_timeout"
    assert len(timeouts) == 2
    # Both paths get usable time, and together they fit one step.
    assert min(timeouts) >= 20
    assert sum(timeouts) == pytest.approx(50)


def test_reader_is_told_when_an_author_list_is_partial() -> None:
    assert "authors_total" in deep_research._READ
    assert "et al." in deep_research._READ
