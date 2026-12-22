"""Count arguments shared by the model-facing schemas and direct tool calls."""

from typing import Annotated

from pydantic import BeforeValidator, ValidationInfo
from pydantic_core import PydanticUseDefault


def _parse_count(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _model_count(value: object, info: ValidationInfo) -> object:
    # The integrations gateway uses the same schemas with strict validation.
    # Only agent dispatch opts in to coercion and fallback defaults.
    if not (info.context or {}).get("coerce_model_counts"):
        return value
    count = _parse_count(value)
    if count is None:
        raise PydanticUseDefault()
    return count


ModelCount = Annotated[int, BeforeValidator(_model_count)]


def coerce_int(value: object, default: int, lo: int, hi: int) -> int:
    """Clamp a count to the handler's bounds, including for direct calls."""
    count = _parse_count(value)
    return max(lo, min(default if count is None else count, hi))
