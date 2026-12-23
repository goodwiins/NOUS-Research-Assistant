"""Anthropic Claude LLM provider."""

import structlog

from src.services.research_engine.providers.base import (
    LLMProvider,
    LLMRequest,
    LLMResponse,
    ProviderConfig,
)

try:
    import anthropic
except ImportError:
    anthropic = None  # type: ignore[assignment]

logger = structlog.get_logger(__name__)


class ClaudeProvider(LLMProvider):
    """LLM provider for Anthropic Claude models."""

    def __init__(self, config: ProviderConfig) -> None:
        super().__init__(config)
        if anthropic is not None and config.api_key:
            self.client = anthropic.AsyncAnthropic(api_key=config.api_key)
        else:
            self.client = None  # type: ignore[assignment]

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """Send a completion request to the Claude API."""
        if self.client is None:
            raise RuntimeError(
                "Anthropic client not initialized. "
                "Ensure the 'anthropic' package is installed and an API key is set."
            )

        kwargs = {
            "model": self.config.model_id,
            "max_tokens": request.max_tokens,
            "messages": [{"role": "user", "content": request.prompt}],
        }
        # Sonnet 5.6 rejects sampling controls, even at their default values.
        if self.config.model_id != "claude-sonnet-5-6":
            kwargs["temperature"] = request.temperature

        if request.system_prompt:
            kwargs["system"] = request.system_prompt

        logger.debug(
            "claude_completion_request",
            model=self.config.model_id,
            temperature=kwargs.get("temperature"),
        )

        response = await self.client.messages.create(**kwargs)

        if response.stop_reason not in ("end_turn", "stop_sequence"):
            raise RuntimeError("Claude did not complete the research response")
        text = "".join(block.text for block in response.content if block.type == "text")
        if not text.strip():
            raise RuntimeError("Claude returned no research text")

        return LLMResponse(
            content=text,
            model_id=response.model,
            model_version=self.config.model_version,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            temperature=request.temperature,
            seed=None,
        )

    async def is_model_available(self) -> bool:
        """Check availability by verifying an API key is configured."""
        return self.config.api_key is not None
