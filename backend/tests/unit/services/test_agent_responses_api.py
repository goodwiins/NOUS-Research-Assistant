"""Unit tests for the Azure Responses API opt-in (AGENT_USE_RESPONSES_API).

Chat Completions rejects function tools sent with ``reasoning_effort``; the
Responses API accepts them (api-version >= 2025-04-01-preview). The flag lets
_build_llm switch, and ``normalize_ai_content`` hides the resulting typed
content blocks from everything downstream.
"""

from __future__ import annotations

import types
from collections.abc import Iterator
from typing import Any, Callable
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.messages import AIMessage


def _azure_module() -> types.ModuleType:
    module = types.ModuleType("langchain_openai")
    setattr(module, "AzureChatOpenAI", MagicMock())
    setattr(module, "ChatOpenAI", MagicMock())
    return module


@pytest.fixture
def build(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[[bool], dict[str, Any]]]:
    """Return (call_build_llm, azure_cls) with settings pinned to a gpt-5 deployment."""
    from src.services.agent import graph as graph_module

    settings = graph_module.get_settings()
    for key, value in {
        "AZURE_OPENAI_CHAT_ENDPOINT": "https://example.cognitiveservices.azure.com/",
        "AZURE_OPENAI_CHAT_API_KEY": "chat-key",
        "AZURE_OPENAI_CHAT_API_VERSION": "2025-04-01-preview",
        "AZURE_OPENAI_CHAT_DEPLOYMENT_NAME": "gpt-5.6-luna",
        "AGENT_MAIN_REASONING_EFFORT": "medium",
    }.items():
        monkeypatch.setattr(settings, key, value, raising=False)

    module = _azure_module()

    def _run(use_responses: bool) -> dict[str, Any]:
        monkeypatch.setattr(
            settings, "AGENT_USE_RESPONSES_API", use_responses, raising=False
        )
        graph_module._LLM_CACHE.clear()
        with patch.dict("sys.modules", {"langchain_openai": module}):
            graph_module._build_llm()
        return dict(module.AzureChatOpenAI.call_args.kwargs)

    yield _run
    graph_module._LLM_CACHE.clear()


def test_chat_completions_is_the_default_and_sends_no_effort(
    build: Callable[[bool], dict[str, Any]],
) -> None:
    kwargs = build(False)

    assert kwargs["use_responses_api"] is False
    assert "reasoning_effort" not in kwargs, (
        "Chat Completions 400s when function tools and reasoning_effort are "
        "sent together, and every _build_llm consumer binds tools"
    )


def test_responses_api_opt_in_requests_summarized_reasoning(
    build: Callable[[bool], dict[str, Any]],
) -> None:
    kwargs = build(True)

    assert kwargs["use_responses_api"] is True
    assert kwargs["reasoning"] == {"effort": "medium", "summary": "auto"}


class TestNormalizeAiContent:
    """The Responses API returns typed blocks where downstream expects str."""

    def test_string_content_passes_through_untouched(self) -> None:
        from src.services.agent._nodes_llm import normalize_ai_content

        msg = AIMessage(content="plain text")
        assert normalize_ai_content(msg) is msg

    def test_text_blocks_are_joined(self) -> None:
        from src.services.agent._nodes_llm import normalize_ai_content

        msg = AIMessage(
            content=[
                {"type": "text", "text": "Here are "},
                {"type": "text", "text": "two papers."},
            ]
        )
        assert normalize_ai_content(msg).content == "Here are two papers."

    def test_reasoning_blocks_are_dropped(self) -> None:
        """rs_ items are not user-facing and must never reach the SSE wire."""
        from src.services.agent._nodes_llm import normalize_ai_content

        msg = AIMessage(
            content=[
                {"type": "reasoning", "id": "rs_abc", "summary": []},
                {"type": "text", "text": "The answer."},
            ]
        )
        assert normalize_ai_content(msg).content == "The answer."

    def test_tool_calls_survive_normalisation(self) -> None:
        """The tool loop breaks if tool_calls are lost while rewriting content."""
        from src.services.agent._nodes_llm import normalize_ai_content

        msg = AIMessage(
            content=[{"type": "reasoning", "id": "rs_1", "summary": []}],
            tool_calls=[
                {
                    "name": "search_arxiv",
                    "args": {"query": "rag"},
                    "id": "call_1",
                    "type": "tool_call",
                }
            ],
        )
        out = normalize_ai_content(msg)

        assert out.content == ""
        assert len(out.tool_calls) == 1
        assert out.tool_calls[0]["id"] == "call_1"


@pytest.fixture
def direct_settings(monkeypatch: pytest.MonkeyPatch) -> Any:
    from src.services.agent import graph, llm_factory

    s = graph.get_settings()
    monkeypatch.setattr(s, "NOUS_LLM_PROVIDER", "openai")
    monkeypatch.setattr(s, "OPENAI_API_KEY", "direct-test")
    monkeypatch.setattr(s, "OPENAI_AGENT_MODEL", "gpt-6.2-sol")
    monkeypatch.setattr(s, "AGENT_USE_RESPONSES_API", False)
    monkeypatch.setattr(s, "AGENT_LIGHTWEIGHT_REASONING_EFFORT", "none")
    monkeypatch.setattr(s, "AGENT_SYNTHESIS_REASONING_EFFORT", None)
    monkeypatch.setattr(s, "AZURE_OPENAI_CHAT_ENDPOINT", "https://azure.invalid")
    monkeypatch.setattr(s, "AZURE_OPENAI_CHAT_API_KEY", "legacy-test")
    monkeypatch.setattr(graph, "_LLM_CACHE", {})
    for cache in (
        "_LIGHTWEIGHT_LLM_CACHE",
        "_FAST_PATH_LLM_CACHE",
        "_SYNTHESIS_LLM_CACHE",
    ):
        monkeypatch.setattr(llm_factory, cache, {})
    return s


def test_direct_agent_and_auxiliary_roles(direct_settings: Any) -> None:
    from src.services.agent import graph, llm_factory

    module = _azure_module()
    with patch.dict("sys.modules", {"langchain_openai": module}):
        graph._build_llm("model-router", reasoning_effort_override="high")
        llm_factory.build_synthesis_llm(tool_calling=True)
        llm_factory.build_lightweight_llm(tool_calling=True)
        llm_factory.build_fast_path_llm()
    module.AzureChatOpenAI.assert_not_called()
    calls = [c.kwargs for c in module.ChatOpenAI.call_args_list]
    assert [(c["model"], c["reasoning"]["effort"]) for c in calls] == [
        ("gpt-6.2-sol", "high"),
        ("gpt-6.2-sol", "low"),
        ("gpt-6-luna", "none"),
        ("gpt-6-luna", "none"),
    ]
    for options in calls:
        assert options["base_url"] == "https://api.openai.com/v1"
        assert options["api_key"] == "direct-test"
        assert options["use_responses_api"] and options["store"] is False
        assert "temperature" not in options


def test_direct_rotation_and_missing_key_never_fall_back(direct_settings: Any) -> None:
    from src.services.agent import graph, llm_factory

    module = _azure_module()
    with patch.dict("sys.modules", {"langchain_openai": module}):
        for key in ("direct-test", "rotated-test"):
            direct_settings.OPENAI_API_KEY = key
            assert llm_factory.validate_llm_config()
            graph._build_llm()
            llm_factory.build_synthesis_llm()
            llm_factory.build_lightweight_llm()
            llm_factory.build_fast_path_llm()
        assert [
            call.kwargs["api_key"] for call in module.ChatOpenAI.call_args_list
        ] == ["direct-test"] * 4 + ["rotated-test"] * 4
        direct_settings.OPENAI_API_KEY = ""
        assert not llm_factory.validate_llm_config()
        with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
            graph._build_llm()
    module.AzureChatOpenAI.assert_not_called()


def test_direct_model_selection_is_server_owned(direct_settings: Any) -> None:
    from src.services.agent.schemas import AgentExecuteRequest

    def request(model: str) -> AgentExecuteRequest:
        return AgentExecuteRequest.model_validate(
            {"messages": [{"role": "user", "content": "Test"}], "model": model}
        )

    assert request("gpt-6.2-sol").model == "gpt-6.2-sol"
    assert request("gpt-5-mini").model == "gpt-5-mini"
    with pytest.raises(ValueError, match="not enabled"):
        request("gpt-6-luna")
    direct_settings.NOUS_LLM_PROVIDER = "configured"
    with pytest.raises(ValueError, match="not enabled"):
        request("gpt-6.2-sol")


def test_direct_research_templates_and_judge(direct_settings: Any) -> None:
    from src.services.evaluation.llm_judge_service import LLMJudgeService
    from src.services.research_engine.blueprints.loader import BlueprintLoader

    loader = BlueprintLoader()
    data = loader.load_template("data_extraction")
    assert {step["model_id"] for step in data["steps"] if step.get("model_id")} == {
        "claude-sonnet-5-6"
    }
    with patch("src.services.evaluation.llm_judge_service.OpenAI") as ctor:
        judge = LLMJudgeService()
        assert judge.deployment_name == "gpt-6-luna"
        ctor.assert_called_once_with(
            api_key="direct-test", base_url="https://api.openai.com/v1"
        )


@pytest.mark.asyncio
async def test_direct_research_services_and_token_accounting(
    direct_settings: Any,
) -> None:
    from unittest.mock import AsyncMock

    from src.core.direct_openai import completion_text
    from src.services.infrastructure.azure_openai_service import AzureOpenAIService
    from src.services.research.extraction_matrix_service import ExtractionMatrixService

    response = types.SimpleNamespace(
        status="completed",
        output_text="answer",
        output=[],
        usage=types.SimpleNamespace(input_tokens=9, output_tokens=1, total_tokens=10),
    )
    messages = [{"role": "user", "content": "Test"}]
    with patch("src.services.infrastructure.azure_openai_service.AsyncOpenAI") as ctor:
        client = ctor.return_value.__aenter__.return_value
        client.responses.create = AsyncMock(return_value=response)
        service = AzureOpenAIService()
        assert service.is_chat_available()
        data = await service.chat_completion(messages, max_tokens=128, timeout=1)
        assert data["usage"] == {
            "prompt_tokens": 9,
            "completion_tokens": 1,
            "total_tokens": 10,
        }
        assert data["content"] == "answer"
        assert data["model"] == "gpt-6.2-sol"
        assert client.responses.create.call_args.kwargs["store"] is False
        response.status = "incomplete"
        with pytest.raises(RuntimeError, match="Incomplete"):
            await service.chat_completion(messages)
    with patch("openai.AsyncOpenAI") as ctor:
        response.status = "completed"
        matrix, model = ExtractionMatrixService._get_openai_client()
        ctor.assert_called_once_with(
            api_key="direct-test", base_url="https://api.openai.com/v1"
        )
        matrix.responses.create = AsyncMock(return_value=response)
        assert (
            await completion_text(
                matrix, model=model, messages=messages, max_tokens=100, temperature=0.1
            )
            == "answer"
        )
        matrix.responses.create.assert_awaited_once_with(
            model="gpt-6-luna",
            input=messages,
            max_output_tokens=100,
            store=False,
            reasoning={"effort": "none"},
        )


def test_direct_auxiliary_content_excludes_reasoning() -> None:
    from src.core.direct_openai import message_text

    assert (
        message_text(
            [
                {"type": "reasoning", "text": "private"},
                {"type": "text", "text": "a"},
                {"type": "text", "text": "b"},
            ]
        )
        == "ab"
    )
