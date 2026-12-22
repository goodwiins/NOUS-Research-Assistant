"""Offline timing of a follow-up through the compiled NOUS graph.

Run from the repo root with PYTHONPATH=backend python backend/tests/perf/benchmark_agent_history.py.
Uses synthetic checkpoint history, no external retrieval or persistence, and
local classifier/model doubles. Timings exclude provider and HTTP latency.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import statistics
import time
from typing import Any
from unittest.mock import patch

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableConfig


def _history(turns: int, searches: int) -> list[BaseMessage]:
    messages: list[BaseMessage] = []
    for turn in range(turns):
        messages.append(HumanMessage(content="Find related papers", id=f"turn-{turn}"))
        for step in range(searches):
            index = turn * searches + step
            call_id = f"call-{index}"
            args = {"query": f"Neural networks topic {index}"}
            messages.append(
                AIMessage(
                    content="",
                    tool_calls=[{"id": call_id, "name": "search_arxiv", "args": args}],
                )
            )
            papers = [
                {
                    "id": f"2505.{index * 5 + n:05d}",
                    "title": f"Neural networks and representations {index * 5 + n}",
                    "abstract": ("An example abstract. " * 12)[:250],
                }
                for n in range(5)
            ]
            messages.append(
                ToolMessage(
                    content=json.dumps({"papers": papers}), tool_call_id=call_id
                )
            )
        messages.append(AIMessage(content="Here are the results."))
    messages.append(HumanMessage(content="Explain the findings.", id="follow-up"))
    return messages


class _LocalModel:
    def bind_tools(self, *_args: Any, **_kwargs: Any) -> _LocalModel:
        return self

    async def ainvoke(self, *_args: Any, **_kwargs: Any) -> AIMessage:
        return AIMessage(content="Offline reply.")


def _summary(samples: list[float]) -> dict[str, float]:
    return {
        "p50_ms": round(statistics.median(samples), 3),
        "p95_ms": round(sorted(samples)[math.ceil(0.95 * len(samples)) - 1], 3),
    }


async def main() -> None:
    os.environ.update(
        ENVIRONMENT="testing",
        DATABASE_URL="sqlite:///:memory:",
        LANGSMITH_TRACING="false",
        LANGCHAIN_TRACING_V2="false",
    )
    from src.services.agent import _builders, classifier, graph
    from src.services.agent.identity_ledger import harvest_legacy_tool_messages

    preprocess = _builders.preprocessing_node
    node_ms: list[float] = []

    async def timed(state: Any, config: RunnableConfig) -> dict:
        start = time.perf_counter()
        result: dict[str, Any] = await preprocess(state, config)
        node_ms.append((time.perf_counter() - start) * 1000)
        return result

    async def classify(**_kwargs: Any) -> classifier.ClassificationResult:
        return classifier.ClassificationResult("general", 1.0, "offline", "llm")

    with (
        patch.object(_builders, "preprocessing_node", timed),
        patch.object(classifier, "classify_intent_with_fallback", classify),
        patch.object(graph, "_build_llm", return_value=_LocalModel()),
    ):
        compiled = graph.compile_agent_graph()
        for turns, searches in [(0, 0), (10, 1), (20, 1), (20, 3)]:
            messages = _history(turns, searches)
            ledger = harvest_legacy_tool_messages(messages)
            state = {"messages": messages, "identity_ledger": ledger, "use_rag": False}
            await compiled.ainvoke(state)  # warm imports and graph machinery
            node_ms.clear()
            graph_ms = []
            for _ in range(20):
                start = time.perf_counter()
                output = await compiled.ainvoke(state)
                graph_ms.append((time.perf_counter() - start) * 1000)
                assert output["messages"][-1].content == "Offline reply."
                assert output["identity_ledger"] == ledger
            assert len(node_ms) == len(graph_ms)
            print(
                json.dumps(
                    {
                        "prior_turns": turns,
                        "searches_per_turn": searches,
                        "preprocessing": _summary(node_ms),
                        "graph": _summary(graph_ms),
                    }
                )
            )


if __name__ == "__main__":
    asyncio.run(main())
