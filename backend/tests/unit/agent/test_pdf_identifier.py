"""Exact identifier answers must be copied from the current physical page."""

from typing import Any, cast

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from src.services.agent import _nodes_classify, _nodes_llm
from src.services.agent.state import AgentState

pytestmark = pytest.mark.unit

VALUE = "SampleAb42df190aEE7c31cd998b7cc9320af604"
PROMPT = (
    "> Physical\n\nWhat is the exact sample identifier in the selected pages? "
    "Reply with only that identifier and its source citation using [Doc N]. "
    "Do not discuss other pages."
)


def lookup_state() -> dict[str, Any]:
    return {
        "messages": [HumanMessage(content=PROMPT)],
        "intent": "research",
        "document_only": True,
        "use_rag": True,
        "selection_page_range": (1, 1),
        "attachment_ids": ["book"],
        "attachment_status": [{"document_id": "book", "status": "ready"}],
        "retrieved_contexts": [
            {
                "context_origin": "attachment",
                "document_id": "book",
                "page_number": 2,
                "content": f"Physical page 2\nThe exact sample identifier on this physical page is:\n{VALUE}",
                "truncated": False,
            }
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("branch_document_id", [None, "book"])
async def test_answer_preserves_source_and_citation(
    monkeypatch: pytest.MonkeyPatch, branch_document_id: str | None
) -> None:
    state = lookup_state()
    state["branch_document_id"] = branch_document_id
    monkeypatch.setattr(
        _nodes_llm,
        "tools_for_runtime_projection",
        lambda *a, **kw: pytest.fail("unexpected model path"),
    )
    assert _nodes_classify.route_by_intent(cast(AgentState, state)) == "llm_node"
    result = await _nodes_llm.llm_node(state, {})
    assert result["messages"][0].content == f"{VALUE} [Doc 1]"


@pytest.mark.parametrize(
    "label,value",
    [
        ("Study ID", "R3-KtQ.014"),
        ("Batch code", "A14_ZZZ"),
        ("Signal token", "Sample-017"),
    ],
)
def test_distinct_field_names(label: str, value: str) -> None:
    from src.services.agent.pdf_identifier import exact_pdf_answer

    state = lookup_state()
    state["messages"] = [HumanMessage(content=f"What is the exact {label}?")]
    state["retrieved_contexts"][0]["content"] = f"{label}: {value}"
    assert exact_pdf_answer(state) == f"{value} [Doc 1]"


@pytest.mark.parametrize(
    "change",
    [
        {"attachment_ids": ["other"]},
        {"branch_document_id": "other"},
        {"attachment_ids": ["book", "extra"]},
        {"attachment_status": []},
        {"document_only": False},
        {"use_rag": False},
        {"selection_page_range": (0, 0)},
        {"selection_page_range": (1, 2)},
        {"reasoning_effort": "high"},
        {"messages": [AIMessage(content=PROMPT)]},
        {"messages": [HumanMessage(content="What is the exact batch code?")]},
        {"messages": [HumanMessage(content=PROMPT + " Also summarize it.")]},
        {"messages": [HumanMessage(content="Explain the sample identifier.")]},
    ],
)
def test_other_requests_retain_model_route(change: dict[str, Any]) -> None:
    assert (
        _nodes_classify.route_by_intent(cast(AgentState, {**lookup_state(), **change}))
        == "research_subgraph"
    )


@pytest.mark.parametrize(
    "change",
    [
        {"content": "Sample identifier: ABC123\nSample identifier: CDE456"},
        {"content": "Sample identifier: ABC123 or DEF456"},
        {"content": "Sample identifier: Example."},
        {"content": "Previous sample identifier: OLD123"},
        {"page_number": 3},
        {"document_id": "other"},
        {"truncated": True},
        {"context_origin": "project"},
    ],
)
def test_ambiguous_or_unusable_source_falls_back(change: dict[str, Any]) -> None:
    state = lookup_state()
    state["retrieved_contexts"][0].update(change)
    assert (
        _nodes_classify.route_by_intent(cast(AgentState, state)) == "research_subgraph"
    )
