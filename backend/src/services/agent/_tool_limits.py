"""Count arguments shared by the model-facing schemas and direct tool calls."""

from typing import Annotated

from pydantic import BeforeValidator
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


def _model_count(value: object) -> int:
    # Validation precedes dispatch. Preserve the declared default for malformed
    # counts instead of rejecting the whole call or converting True to 1.
    count = _parse_count(value)
    if count is None:
        raise PydanticUseDefault()
    return count


ModelCount = Annotated[int, BeforeValidator(_model_count)]


def coerce_int(value: object, default: int, lo: int, hi: int) -> int:
    """Clamp a count to the handler's bounds, including for direct calls."""
    count = _parse_count(value)
    return max(lo, min(default if count is None else count, hi))
