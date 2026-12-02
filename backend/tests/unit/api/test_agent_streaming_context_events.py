"""Transport tests for the ``context.usage`` and ``context.compacted`` frames.

Both public SSE generators run with a fake graph whose ``astream_events``
yields a user-facing model start, an internal model start and the
``context.compacted`` custom event ``compactor_node`` dispatches. The frames
are parsed from the real formatted output.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from langchain_core.messages import HumanMessage, SystemMessage

from src.services.agent.compactor import (
    MODEL_HISTORY_TOKEN_BUDGET,
    estimate_context_usage,
)
from tests.utils.agent_approval import isolated_confirmation_identity  # noqa: F401
from tests.utils.agent_stream import frames_of_type, make_stream_request, sse_data

pytestmark = pytest.mark.unit

_PROMPT = [
    SystemMessage(content="You are a research assistant. " * 40),
    HumanMessage(content="Summarise the attached paper. " * 60),
]
_COMPACTED = {"round": 1, "tokens_before": 9000, "tokens_after": 800}


def _model_start(node: str) -> dict[str, Any]:
    # Chat models report their prompt as a list of message lists.
    return {
        "event": "on_chat_model_start",
        "name": "AzureChatOpenAI",
        "metadata": {"langgraph_node": node},
        "data": {"input": {"messages": [list(_PROMPT)]}},
    }


def _context_events() -> list[dict[str, Any]]:
    return [
        _model_start("classify_node"),
        {
            "event": "on_custom_event",
            "name": "context.compacted",
            "metadata": {"langgraph_node": "compactor_node"},
            "data": dict(_COMPACTED),
        },
        # Another custom event name is not relayed.
        {"event": "on_custom_event", "name": "other", "data": {"round": 1}},
        _model_start("llm_node"),
    ]


class _InitialGraph:
    async def astream_events(
        self, *args: Any, **kwargs: Any
    ) -> AsyncIterator[dict[str, Any]]:
        for event in _context_events():
            yield event

    async def aget_state(self, config: Any) -> Any:
        return SimpleNamespace(
            values={
                "user_id": "user-1",
                "messages": [SimpleNamespace(type="ai", content="Answer.")],
                "tool_executions": [],
                "retrieved_contexts": [],
            },
            tasks=(),
        )


class _ConfirmGraph:
    async def astream_events(
        self, *args: Any, **kwargs: Any
    ) -> AsyncIterator[dict[str, Any]]:
        for event in _context_events():
            yield event

    async def aget_state(self, config: Any) -> Any:
        return SimpleNamespace(
            values={
                "user_id": "user-1",
                "page_context": {"type": "general"},
                "messages": [SimpleNamespace(type="ai", content="Confirmed answer.")],
                "tool_executions": [],
                "retrieved_contexts": [],
            },
            tasks=(),
            config={},
        )


async def _run_initial() -> list[str]:
    from src.api.agent.streaming import stream_event_generator

    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
    body = make_stream_request(thread_id="11111111-1111-1111-1111-111111110437")
    current_user = Mock(id="user-1", organization_id="org-1")

    with (
        patch(
            "src.services.agent.job_store._get_redis",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.services.agent.observability.configure_langsmith",
            return_value=None,
        ),
        patch(
            "src.services.agent.checkpointer.get_checkpointer",
            new=AsyncMock(return_value=object()),
        ),
        patch(
            "src.services.agent.memory.get_memory_store",
            new=AsyncMock(return_value=object()),
        ),
        patch(
            "src.services.agent.graph.compile_agent_graph",
            return_value=_InitialGraph(),
        ),
        patch(
            "src.api.agent.streaming.AsyncSessionLocal",
            return_value=AsyncMock(),
        ),
        patch(
            "src.api.agent.streaming._resolve_thread",
            new=AsyncMock(return_value=(None, None)),
        ),
    ):
        return [
            frame async for frame in stream_event_generator(body, request, current_user)
        ]


async def _run_confirm() -> list[str]:
    from src.api.agent.streaming import stream_confirm_event_generator

    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
    body = SimpleNamespace(
        thread_id="22222222-2222-2222-2222-222222220437",
        confirmed=True,
        model="gpt-5",
        approval_id="a" * 64,
    )
    current_user = Mock(id="user-1", organization_id="org-1")
    fake_db = AsyncMock()
    fake_db.close = AsyncMock()

    with (
        patch(
            "src.services.agent.job_store._get_redis",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.services.agent.observability.configure_langsmith",
            return_value=None,
        ),
        patch(
            "src.services.agent.checkpointer.get_checkpointer",
            new=AsyncMock(return_value=object()),
        ),
        patch(
            "src.services.agent.checkpointer.reset_checkpointer",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.services.agent.memory.get_memory_store",
            new=AsyncMock(return_value=object()),
        ),
        patch(
            "src.services.agent.graph.compile_agent_graph",
            return_value=_ConfirmGraph(),
        ),
        patch(
            "src.api.agent.streaming.AsyncSessionLocal",
            return_value=fake_db,
        ),
        patch(
            "src.api.agent.streaming._resolve_thread",
            new=AsyncMock(return_value=(SimpleNamespace(id=body.thread_id), None)),
        ),
        patch(
            "src.api.agent.streaming.get_active_run_for_thread",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    job_id="run-1",
                    user_message_id=None,
                    client_message_id=None,
                )
            ),
        ),
        patch(
            "src.api.agent.streaming.claim_awaiting_run_for_confirmation",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "src.api.agent.streaming._finalize_run_id",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "src.api.agent.streaming.process_local_confirmation_coordination_allowed",
            return_value=True,
        ),
        patch(
            "src.api.agent.streaming._latest_user_client_message_id",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.services.agent.agent_execution_service._persist_assistant_message_safe",
            new=AsyncMock(return_value="assistant-message-1"),
        ),
    ):
        return [
            frame
            async for frame in stream_confirm_event_generator(
                body, request, current_user
            )
        ]


def _fields(frame: str, keys: tuple[str, ...]) -> dict[str, Any]:
    # The emitter adds the stream envelope (sequence, trace ids) to every frame.
    data = sse_data(frame)
    return {key: data[key] for key in keys if key in data}


def _assert_context_frames(frames: list[str]) -> None:
    used, reserved = estimate_context_usage(list(_PROMPT))
    usage = [
        _fields(frame, ("used", "budget", "reserved"))
        for frame in frames_of_type(frames, "context.usage")
    ]
    # One frame for the user-facing start; none for classify_node.
    assert usage == [
        {"used": used, "budget": MODEL_HISTORY_TOKEN_BUDGET, "reserved": reserved}
    ]
    assert usage[0]["budget"] == 24000
    assert used > 0 and reserved > 0

    compacted = [
        _fields(frame, ("round", "tokens_before", "tokens_after"))
        for frame in frames_of_type(frames, "context.compacted")
    ]
    assert compacted == [_COMPACTED]

    # Integers only: no prompt text reaches either frame.
    for frame in frames_of_type(frames, "context.usage") + frames_of_type(
        frames, "context.compacted"
    ):
        assert "research assistant" not in frame
        assert "Summarise" not in frame


@pytest.mark.asyncio
async def test_main_stream_emits_context_usage_and_compacted_frames() -> None:
    frames = await _run_initial()

    assert frames_of_type(frames, "done"), frames
    _assert_context_frames(frames)


@pytest.mark.asyncio
async def test_confirm_stream_emits_context_usage_and_compacted_frames() -> None:
    frames = await _run_confirm()

    assert frames_of_type(frames, "done"), frames
    _assert_context_frames(frames)


def test_compacted_payload_drops_a_frame_with_a_missing_field() -> None:
    from src.api.agent.streaming import _context_compacted_payload

    event = {
        "event": "on_custom_event",
        "name": "context.compacted",
        "data": {"round": 1, "tokens_before": 9000},
    }

    assert _context_compacted_payload(event) is None


def test_usage_payload_skips_a_start_without_messages() -> None:
    from src.api.agent.streaming import _context_usage_payload

    event = {
        "event": "on_chat_model_start",
        "metadata": {"langgraph_node": "llm_node"},
        "data": {"input": {"messages": [[]]}},
    }

    assert _context_usage_payload(event) is None


@pytest.mark.parametrize(
    "data",
    [
        None,
        "not a dict",
        {"input": None},
        {"input": "prompt text"},
        {"input": {"messages": None}},
        {"input": {"messages": "prompt text"}},
    ],
)
def test_usage_payload_skips_a_malformed_start(data: Any) -> None:
    from src.api.agent.streaming import _context_usage_payload

    event = {
        "event": "on_chat_model_start",
        "metadata": {"langgraph_node": "llm_node"},
        "data": data,
    }

    assert _context_usage_payload(event) is None


def test_usage_payload_skips_a_start_the_counter_rejects() -> None:
    from src.api.agent.streaming import _context_usage_payload

    event = {
        "event": "on_chat_model_start",
        "metadata": {"langgraph_node": "llm_node"},
        "data": {"input": {"messages": [[HumanMessage(content="hi")]]}},
    }

    with patch(
        "src.api.agent.streaming.estimate_context_usage",
        side_effect=ValueError("unsupported content block"),
    ):
        assert _context_usage_payload(event) is None
