"""Client-facing projection for stored processing diagnostics.

Workers retain the original error in job and document rows for operators.
Status responses must not expose that text: exception messages can contain
provider responses, file paths, URLs, or credentials. Projecting at read time
also covers rows written before this policy was introduced.
"""

from typing import Any, Mapping, cast

PUBLIC_PROCESSING_ERROR = "Document processing failed. Please retry or contact support."
PUBLIC_PROCESSING_WARNING = "Document processing encountered a warning."


def public_processing_error(error: Any) -> str | None:
    """Return a stable public failure message without inspecting raw text."""
    return PUBLIC_PROCESSING_ERROR if error else None


def public_processing_event_data(data: Mapping[str, Any]) -> dict[str, Any]:
    """Copy event/result data and replace known diagnostic fields recursively.

    Error and warning counters are numbers and remain useful; text and structured
    diagnostics are not safe to echo. The same projection covers old job result
    JSON and in-memory event history without altering stored diagnostics.
    """

    def project(value: Any, key: str | None = None) -> Any:
        if key and (
            key
            in {
                "error",
                "error_message",
                "processing_error",
                "exception",
                "traceback",
                "stderr",
            }
            or key.endswith("_error")
        ):
            if isinstance(value, (str, dict, list)):
                return public_processing_error(value)
        if key == "errors":
            if isinstance(value, list):
                return [public_processing_error(item) for item in value]
            # A stored object may use arbitrary keys such as ``detail``; do
            # not recurse into it and risk echoing an unrecognized diagnostic.
            if type(value) in (int, float) or value is None:
                return value
            if isinstance(value, str):
                return public_processing_error(value)
            return PUBLIC_PROCESSING_ERROR
        if key and (
            key in {"warning", "warnings"}
            or key.endswith("_warning")
            or key.endswith("_warnings")
        ):
            if isinstance(value, list):
                return [PUBLIC_PROCESSING_WARNING for _ in value]
            if type(value) in (int, float) or value is None:
                return value
            return PUBLIC_PROCESSING_WARNING
        if isinstance(value, dict):
            return {
                str(child_key): project(child, str(child_key))
                for child_key, child in value.items()
            }
        if isinstance(value, list):
            return [project(child) for child in value]
        return value

    return cast(dict[str, Any], project(dict(data)))
