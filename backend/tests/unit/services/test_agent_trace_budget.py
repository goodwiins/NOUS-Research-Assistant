"""The trace endpoint must bound checkpoint reads and rendered output."""

from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.services.agent.visualization import get_execution_trace_mermaid


@pytest.mark.asyncio
async def test_trace_reads_only_latest_checkpoints_and_orders_them() -> None:
    seen = []

    class Graph:
        async def aget_state_history(
            self, config: dict[str, object], *, limit: int
        ) -> AsyncIterator[SimpleNamespace]:
            assert config == {"configurable": {"thread_id": "thread-1"}}
            assert limit == 50
            for index in range(limit, 0, -1):
                seen.append(index)
                yield SimpleNamespace(values={}, next=(f"step-{index}",))

    with (
        patch(
            "src.services.agent.checkpointer.get_checkpointer",
            new=AsyncMock(return_value=object()),
        ),
        patch("src.services.agent.graph.compile_agent_graph", return_value=Graph()),
    ):
        diagram = await get_execution_trace_mermaid("thread-1")

    assert diagram is not None
    assert len(seen) == 50
    lines = diagram.splitlines()
    assert lines.index("    G->>G: -> step-1") < lines.index("    G->>G: -> step-50")
    assert "step-51" not in diagram


@pytest.mark.asyncio
async def test_trace_bounds_large_accumulated_tool_history() -> None:
    class Graph:
        async def aget_state_history(
            self, config: dict[str, object], *, limit: int
        ) -> AsyncIterator[SimpleNamespace]:
            assert limit == 50
            yield SimpleNamespace(
                values={
                    "tool_executions": [
                        {"tool_name": f"tool-{index}", "status": "done"}
                        for index in range(10_000)
                    ]
                },
                next=(),
            )

    with (
        patch(
            "src.services.agent.checkpointer.get_checkpointer",
            new=AsyncMock(return_value=object()),
        ),
        patch("src.services.agent.graph.compile_agent_graph", return_value=Graph()),
    ):
        diagram = await get_execution_trace_mermaid("thread-1")

    assert diagram is not None
    assert len(diagram) <= 30_000
    assert diagram.count("G->>T:") <= 100
    assert "Trace truncated" in diagram
    assert "tool-9999" not in diagram


@pytest.mark.asyncio
async def test_trace_keeps_no_history_message_for_fifty_empty_checkpoints() -> None:
    class Graph:
        async def aget_state_history(
            self, config: dict[str, object], *, limit: int
        ) -> AsyncIterator[SimpleNamespace]:
            assert limit == 50
            for _ in range(limit):
                yield SimpleNamespace(values={}, next=())

    with (
        patch(
            "src.services.agent.checkpointer.get_checkpointer",
            new=AsyncMock(return_value=object()),
        ),
        patch("src.services.agent.graph.compile_agent_graph", return_value=Graph()),
    ):
        diagram = await get_execution_trace_mermaid("thread-1")

    assert diagram is not None
    assert "No execution history for this thread" in diagram
    assert "Showing at most the latest 50 checkpoints" not in diagram
