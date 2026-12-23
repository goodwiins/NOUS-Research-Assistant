"""Direct OpenAI routing shared by the agent, research and background callers."""

from typing import Any, Literal, get_args

DIRECT_URL = "https://api.openai.com/v1"
DirectModel = Literal["gpt-6-luna", "gpt-6.2-sol"]
DIRECT_MODELS = frozenset(get_args(DirectModel))
LUNA = "gpt-6-luna"


def response_options(model: str, effort: str | None = None) -> dict[str, Any]:
    """Stateless Responses requests. Sol rejects none, even for simple tasks."""
    if model not in DIRECT_MODELS:
        raise ValueError("Unsupported direct OpenAI model")
    effort = effort or "none"
    if effort == "minimal" or (model != LUNA and effort == "none"):
        effort = "low"
    return {"model": model, "reasoning": {"effort": effort}, "store": False}


def completed_text(response: Any) -> str:
    if response.status != "completed" or not response.output_text.strip():
        raise RuntimeError("OpenAI returned incomplete or empty research text")
    return str(response.output_text)


async def completion_text(client: Any, **kwargs: Any) -> str:
    """Preserve legacy draft and matrix requests outside direct mode."""
    from src.core.config import get_settings

    if get_settings().NOUS_LLM_PROVIDER == "openai":
        response = await client.responses.create(
            **response_options(kwargs["model"]),
            input=kwargs["messages"],
            max_output_tokens=kwargs["max_tokens"],
        )
        return completed_text(response)
    legacy = await client.chat.completions.create(**kwargs)
    return (legacy.choices[0].message.content or "") if legacy.choices else ""


def message_text(content: Any) -> str:
    """Read only assistant text, excluding reasoning and function-call blocks."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(
        block if isinstance(block, str) else block["text"]
        for block in content
        if isinstance(block, str)
        or (
            isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        )
    )
