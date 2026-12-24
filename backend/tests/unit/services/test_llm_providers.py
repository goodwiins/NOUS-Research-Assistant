"""Unit tests for LLM provider abstraction layer."""

import pytest

# CI jobs that pytest-collect backend/tests/ but don't install respx
# (resilience-tests) would error on collection without this.
pytest.importorskip("respx")

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import respx

from src.services.research_engine.providers.base import (
    LLMProvider,
    LLMRequest,
    LLMResponse,
    ProviderConfig,
)
from src.services.research_engine.providers.claude_provider import ClaudeProvider
from src.services.research_engine.providers.ollama_provider import OllamaProvider
from src.services.research_engine.providers.openai_provider import OpenAIProvider

# ---------------------------------------------------------------------------
# Dataclass / defaults tests
# ---------------------------------------------------------------------------


class TestLLMRequestDefaults:
    """Test that LLMRequest has deterministic defaults."""

    def test_temperature_default_is_zero(self):
        request = LLMRequest(prompt="test")
        assert request.temperature == 0.0

    def test_seed_default_is_42(self):
        request = LLMRequest(prompt="test")
        assert request.seed == 42

    def test_max_tokens_default(self):
        request = LLMRequest(prompt="test")
        assert request.max_tokens == 2048

    def test_system_prompt_default_is_none(self):
        request = LLMRequest(prompt="test")
        assert request.system_prompt is None

    def test_response_format_default_is_none(self):
        request = LLMRequest(prompt="test")
        assert request.response_format is None


class TestLLMResponse:
    """Test LLMResponse properties."""

    def test_total_tokens_property(self):
        response = LLMResponse(
            content="hello",
            model_id="test-model",
            input_tokens=10,
            output_tokens=20,
        )
        assert response.total_tokens == 30

    def test_total_tokens_defaults_to_zero(self):
        response = LLMResponse(content="hello", model_id="test-model")
        assert response.total_tokens == 0


class TestProviderConfig:
    """Test ProviderConfig dataclass."""

    def test_minimal_config(self):
        config = ProviderConfig(provider_type="claude", model_id="claude-3-opus")
        assert config.provider_type == "claude"
        assert config.model_id == "claude-3-opus"
        assert config.api_key is None
        assert config.base_url is None
        assert config.extra == {}

    def test_full_config(self):
        config = ProviderConfig(
            provider_type="openai",
            model_id="gpt-4",
            model_version="0613",
            api_key="sk-test",
            base_url="https://api.openai.com",
            extra={"org_id": "org-123"},
        )
        assert config.model_version == "0613"
        assert config.extra["org_id"] == "org-123"


# ---------------------------------------------------------------------------
# ClaudeProvider tests
# ---------------------------------------------------------------------------


class TestClaudeProvider:
    """Test ClaudeProvider with mocked Anthropic client."""

    @pytest.mark.asyncio
    async def test_sonnet_reads_only_text_and_omits_temperature(self):
        provider = ClaudeProvider(ProviderConfig("claude", "claude-sonnet-5-6"))
        response = MagicMock(
            stop_reason="end_turn",
            content=[
                MagicMock(type="thinking", text="hidden"),
                MagicMock(type="text", text="First"),
                MagicMock(type="text", text=" second"),
            ],
        )
        provider.client = AsyncMock()
        provider.client.messages.create.return_value = response
        result = await provider.complete(LLMRequest(prompt="Hello"))
        assert result.content == "First second"
        assert "temperature" not in provider.client.messages.create.call_args.kwargs

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stop", ["max_tokens", "refusal", "end_turn"])
    async def test_sonnet_rejects_incomplete_or_thinking_only(self, stop):
        provider = ClaudeProvider(ProviderConfig("claude", "claude-sonnet-5-6"))
        provider.client = AsyncMock()
        provider.client.messages.create.return_value = MagicMock(
            stop_reason=stop,
            content=[
                MagicMock(
                    type="thinking" if stop == "end_turn" else "text", text="partial"
                )
            ],
        )
        with pytest.raises(RuntimeError, match="Claude"):
            await provider.complete(LLMRequest(prompt="Hello"))

    @pytest.mark.asyncio
    async def test_complete_passes_correct_params(self):
        config = ProviderConfig(
            provider_type="claude",
            model_id="claude-3-opus-20240229",
            model_version="2024-02-29",
            api_key="test-key",
        )
        provider = ClaudeProvider(config)

        mock_content_block = MagicMock()
        mock_content_block.type = "text"
        mock_content_block.text = "Test response"

        mock_usage = MagicMock()
        mock_usage.input_tokens = 10
        mock_usage.output_tokens = 5

        mock_response = MagicMock()
        mock_response.stop_reason = "end_turn"
        mock_response.content = [mock_content_block]
        mock_response.usage = mock_usage
        mock_response.model = "claude-3-opus-20240229"

        provider.client = MagicMock()
        provider.client.messages.create = AsyncMock(return_value=mock_response)

        request = LLMRequest(prompt="Hello", temperature=0.0)
        response = await provider.complete(request)

        call_kwargs = provider.client.messages.create.call_args[1]
        assert call_kwargs["temperature"] == 0.0
        assert call_kwargs["model"] == "claude-3-opus-20240229"
        assert call_kwargs["max_tokens"] == 2048

        assert response.content == "Test response"
        assert response.input_tokens == 10
        assert response.output_tokens == 5
        assert response.model_id == "claude-3-opus-20240229"
        assert response.model_version == "2024-02-29"
        assert response.temperature == 0.0
        assert response.seed is None

    @pytest.mark.asyncio
    async def test_complete_with_system_prompt(self):
        config = ProviderConfig(
            provider_type="claude",
            model_id="claude-3-opus-20240229",
            api_key="test-key",
        )
        provider = ClaudeProvider(config)

        mock_content_block = MagicMock()
        mock_content_block.type = "text"
        mock_content_block.text = "Response"
        mock_usage = MagicMock()
        mock_usage.input_tokens = 5
        mock_usage.output_tokens = 3
        mock_response = MagicMock()
        mock_response.stop_reason = "end_turn"
        mock_response.content = [mock_content_block]
        mock_response.usage = mock_usage
        mock_response.model = "claude-3-opus-20240229"

        provider.client = MagicMock()
        provider.client.messages.create = AsyncMock(return_value=mock_response)

        request = LLMRequest(prompt="Hello", system_prompt="You are helpful")
        await provider.complete(request)

        call_kwargs = provider.client.messages.create.call_args[1]
        assert call_kwargs["system"] == "You are helpful"

    @pytest.mark.asyncio
    async def test_is_model_available(self):
        config = ProviderConfig(
            provider_type="claude",
            model_id="claude-3-opus-20240229",
            api_key="test-key",
        )
        provider = ClaudeProvider(config)
        result = await provider.is_model_available()
        assert result is True

    @pytest.mark.asyncio
    async def test_is_model_available_no_key(self):
        config = ProviderConfig(
            provider_type="claude",
            model_id="claude-3-opus-20240229",
        )
        provider = ClaudeProvider(config)
        result = await provider.is_model_available()
        assert result is False


# ---------------------------------------------------------------------------
# OpenAIProvider tests
# ---------------------------------------------------------------------------


class TestOpenAIProvider:
    """Test OpenAIProvider with mocked OpenAI client."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "model,effort", [("gpt-6-luna", "none"), ("gpt-6.2-sol", "low")]
    )
    async def test_responses_models(self, model, effort):
        provider = OpenAIProvider(ProviderConfig("openai", model))
        provider.client = AsyncMock()
        provider.client.responses.create.return_value = MagicMock(
            status="completed",
            output_text="{}",
            model=model,
            usage=MagicMock(input_tokens=14, output_tokens=2),
        )
        schema = {"name": "result", "schema": {"type": "object"}}
        result = await provider.complete(
            LLMRequest(
                prompt="Hello",
                system_prompt="Respond in JSON",
                max_tokens=100,
                response_format={"type": "json_schema", "json_schema": schema},
            )
        )
        provider.client.responses.create.assert_awaited_once_with(
            model=model,
            input="Hello",
            instructions="Respond in JSON",
            max_output_tokens=100,
            store=False,
            reasoning={"effort": effort},
            text={"format": {"type": "json_schema", **schema}},
        )
        assert result.content == "{}"
        assert result.total_tokens == 16
        assert result.seed is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "status,text", [("incomplete", "partial"), ("completed", "")]
    )
    async def test_responses_rejects_truncated_and_empty_output(self, status, text):
        provider = OpenAIProvider(ProviderConfig("openai", "gpt-6-luna"))
        provider.client = AsyncMock()
        provider.client.responses.create.return_value = MagicMock(
            status=status, output_text=text
        )
        with pytest.raises(RuntimeError, match="incomplete"):
            await provider.complete(LLMRequest(prompt="Hello"))

    @pytest.mark.asyncio
    async def test_complete_passes_correct_params(self):
        config = ProviderConfig(
            provider_type="openai",
            model_id="gpt-4",
            model_version="0613",
            api_key="sk-test",
        )
        provider = OpenAIProvider(config)

        mock_message = MagicMock()
        mock_message.content = "OpenAI response"

        mock_choice = MagicMock()
        mock_choice.message = mock_message

        mock_usage = MagicMock()
        mock_usage.prompt_tokens = 15
        mock_usage.completion_tokens = 8

        mock_response = MagicMock()
        mock_response.choices = [mock_choice]
        mock_response.usage = mock_usage
        mock_response.model = "gpt-4"

        provider.client = MagicMock()
        provider.client.chat.completions.create = AsyncMock(return_value=mock_response)

        request = LLMRequest(prompt="Hello", temperature=0.0, seed=42)
        response = await provider.complete(request)

        call_kwargs = provider.client.chat.completions.create.call_args[1]
        assert call_kwargs["temperature"] == 0.0
        assert call_kwargs["seed"] == 42
        assert call_kwargs["model"] == "gpt-4"

        assert response.content == "OpenAI response"
        assert response.input_tokens == 15
        assert response.output_tokens == 8
        assert response.model_id == "gpt-4"
        assert response.model_version == "0613"
        assert response.temperature == 0.0
        assert response.seed == 42

    @pytest.mark.asyncio
    async def test_complete_with_system_prompt(self):
        config = ProviderConfig(
            provider_type="openai",
            model_id="gpt-4",
            api_key="sk-test",
        )
        provider = OpenAIProvider(config)

        mock_message = MagicMock()
        mock_message.content = "Response"
        mock_choice = MagicMock()
        mock_choice.message = mock_message
        mock_usage = MagicMock()
        mock_usage.prompt_tokens = 5
        mock_usage.completion_tokens = 3
        mock_response = MagicMock()
        mock_response.choices = [mock_choice]
        mock_response.usage = mock_usage
        mock_response.model = "gpt-4"

        provider.client = MagicMock()
        provider.client.chat.completions.create = AsyncMock(return_value=mock_response)

        request = LLMRequest(prompt="Hello", system_prompt="You are helpful")
        await provider.complete(request)

        call_kwargs = provider.client.chat.completions.create.call_args[1]
        messages = call_kwargs["messages"]
        assert messages[0]["role"] == "system"
        assert messages[0]["content"] == "You are helpful"
        assert messages[1]["role"] == "user"

    @pytest.mark.asyncio
    async def test_is_model_available(self):
        config = ProviderConfig(
            provider_type="openai",
            model_id="gpt-4",
            api_key="sk-test",
        )
        provider = OpenAIProvider(config)
        result = await provider.is_model_available()
        assert result is True

    @pytest.mark.asyncio
    async def test_is_model_available_no_key(self):
        config = ProviderConfig(
            provider_type="openai",
            model_id="gpt-4",
        )
        provider = OpenAIProvider(config)
        result = await provider.is_model_available()
        assert result is False


# ---------------------------------------------------------------------------
# OllamaProvider tests
# ---------------------------------------------------------------------------


class TestOllamaProvider:
    """Test OllamaProvider with mocked httpx client."""

    @pytest.mark.asyncio
    @respx.mock
    async def test_complete_sends_correct_payload(self):
        """respx intercepts the POST to /api/chat and validates URL + response."""
        config = ProviderConfig(
            provider_type="ollama",
            model_id="llama3",
            model_version="3.0",
            base_url="http://localhost:11434",
        )
        provider = OllamaProvider(config)

        route = respx.post("http://localhost:11434/api/chat").mock(
            return_value=httpx.Response(
                200,
                json={
                    "message": {"content": "Ollama response"},
                    "model": "llama3",
                    "prompt_eval_count": 12,
                    "eval_count": 6,
                },
            )
        )

        response = await provider.complete(LLMRequest(prompt="Hello"))

        assert route.called
        assert respx.calls.call_count == 1

        # Verify the payload that was actually sent to the endpoint
        sent_payload = respx.calls.last.request.content
        import json as _json

        payload = _json.loads(sent_payload)

        assert payload["model"] == "llama3"
        assert payload["stream"] is False
        assert payload["options"]["temperature"] == 0.0
        assert payload["options"]["seed"] == 42

        assert response.content == "Ollama response"
        assert response.input_tokens == 12
        assert response.output_tokens == 6
        assert response.model_id == "llama3"
        assert response.model_version == "3.0"
        assert response.temperature == 0.0
        assert response.seed == 42

    @pytest.mark.asyncio
    async def test_default_base_url(self):
        config = ProviderConfig(
            provider_type="ollama",
            model_id="llama3",
        )
        provider = OllamaProvider(config)
        assert provider.base_url == "http://localhost:11434"

    @pytest.mark.asyncio
    @respx.mock
    async def test_is_model_available_success(self):
        """respx intercepts GET /api/tags and returns a model list containing llama3."""
        config = ProviderConfig(
            provider_type="ollama",
            model_id="llama3",
            base_url="http://localhost:11434",
        )
        provider = OllamaProvider(config)

        respx.get("http://localhost:11434/api/tags").mock(
            return_value=httpx.Response(
                200,
                json={"models": [{"name": "llama3"}, {"name": "mistral"}]},
            )
        )

        result = await provider.is_model_available()

        assert result is True
        assert respx.calls.call_count == 1

    @pytest.mark.asyncio
    @respx.mock
    async def test_is_model_available_model_not_found(self):
        """respx intercepts GET /api/tags; model absent from list → False."""
        config = ProviderConfig(
            provider_type="ollama",
            model_id="nonexistent",
            base_url="http://localhost:11434",
        )
        provider = OllamaProvider(config)

        respx.get("http://localhost:11434/api/tags").mock(
            return_value=httpx.Response(
                200,
                json={"models": [{"name": "llama3"}]},
            )
        )

        result = await provider.is_model_available()

        assert result is False
        assert respx.calls.call_count == 1
