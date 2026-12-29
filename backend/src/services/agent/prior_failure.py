"""Show the model an earlier failure before the user approves the same call again.

The node runs before the approval pause, as a step of its own: a node that
calls ``interrupt()`` runs again from its start on resume, so a lookup inside
the pause could replace an approval the user has already given.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Awaitable, Callable, Hashable, cast

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.runnables import RunnableConfig

from src.services.agent._nodes_tools import _operation_key_for_call
from src.services.agent.error_recovery import classify_error_from_payload
from src.services.agent.observability import track_node_execution
from src.services.agent.state import AgentState
from src.services.agent.tool_operations import find_prior_failure
from src.services.agent.tool_registry import ToolEffectMode, ToolPolicyTag
from src.services.agent.tool_session import tool_session
from src.services.agent.tools import TOOL_REGISTRY
from src.services.agent.tools_impl import (
    INGEST_METADATA_FAILED_REASON,
    INGEST_STATUS_PARTIAL,
)
from src.services.arxiv.persistence import STORAGE_FAILED_REASON

logger = logging.getLogger(__name__)

_Node = Callable[[AgentState, RunnableConfig], Awaitable[dict]]

# Failures that say nothing about whether the same call would fail again. A
# draft stopped by the user or by a restart, and an import that saved some of
# its papers, are normally repeated on purpose.
_REPEATABLE_STATUSES = frozenset({"cancelled", "interrupted", INGEST_STATUS_PARTIAL})
_TEMPORARY_ERROR_CATEGORIES = frozenset(
    {"draft_generation_conflict", "draft_generation_rate_limited"}
)
# The tool's own service failed or ran out of time, or the sandbox reached its run
# limit, which is cleared with the sandbox. Kept out of error_recovery's hints because those also
# decide whether a failure counts toward the turn's error limit.
_TEMPORARY_TOOL_ERRORS = frozenset(
    {
        ("execute_code", "execution_error"),
        ("execute_code", "execution_limit_exceeded"),
        ("execute_code", "package_install_timeout"),
        ("execute_code", "sandbox_budget_exhausted"),
        ("execute_code", "timeout"),
        ("forget_memory", "forget_memory: memory store unavailable"),
    }
)
# An import that saved nothing because file storage or arXiv's metadata request
# failed, not because of the papers asked for.
_TEMPORARY_IMPORT_REASONS = frozenset(
    {STORAGE_FAILED_REASON, INGEST_METADATA_FAILED_REASON}
)
# Losing the race for a draft version. The live status has only this text; the
# retained status has only the code.
_VERSION_CONFLICT_CODE = "version_conflict"
_VERSION_CONFLICT_TEXT = "Another draft generation for this project finished first"

# A draft stores the raw text of what stopped it. A model timeout has no text,
# and a model outage keeps the client's "Error code: 5xx".
_DRAFT_MODEL_OUTAGE = re.compile(r"Error code: 5\d\d\b")

_NOTICE_GUIDANCE = (
    "Change the request, or explain the problem to the user. If the user "
    "explicitly asked to try again, or something relevant has changed (for "
    "example documents were added), make the same call again and it will go to "
    "the user for approval."
)


def _is_draft_model_outage(tool_name: str, error_text: str) -> bool:
    return tool_name == "create_draft" and (
        not error_text.strip() or _DRAFT_MODEL_OUTAGE.match(error_text) is not None
    )


def _is_import_outage(failure: dict[str, Any]) -> bool:
    papers = failure.get("failed_papers")
    return isinstance(papers, list) and any(
        isinstance(paper, dict) and paper.get("reason") in _TEMPORARY_IMPORT_REASONS
        for paper in papers
    )


def _sounds_temporary(tool_name: str, error_text: str) -> bool:
    # The user's own code writes this text, so its words say nothing about the
    # sandbox. The sandbox's own failures are listed above.
    if tool_name == "execute_code":
        return False
    # Only the text: every failed draft is stored as "fatal", and a declared
    # type is honoured before the transient keywords are read.
    error = classify_error_from_payload(tool_name, {"error": error_text})
    return error.category == "transient"


def _is_temporary(tool_name: str, failure: dict[str, Any]) -> bool:
    error_text = str(failure.get("error") or "")
    return (
        failure.get("error_type") == "transient"
        or failure.get("status") in _REPEATABLE_STATUSES
        or failure.get("error_category") in _TEMPORARY_ERROR_CATEGORIES
        or failure.get("error_code") == _VERSION_CONFLICT_CODE
        or (tool_name, error_text) in _TEMPORARY_TOOL_ERRORS
        or error_text.startswith(_VERSION_CONFLICT_TEXT)
        or _is_draft_model_outage(tool_name, error_text)
        or _is_import_outage(failure)
        or _sounds_temporary(tool_name, error_text)
    )


async def _due_notice(
    tc: dict, state: AgentState, config: RunnableConfig
) -> tuple[str, dict[str, Any]] | None:
    """Return the notice id and stored failure when this call is due a notice."""
    tool_name = tc["name"]
    descriptor = TOOL_REGISTRY.descriptor(tool_name)
    if (
        descriptor is None
        or descriptor.effect_mode is not ToolEffectMode.EXTERNAL
        or not TOOL_REGISTRY.has_policy(tool_name, ToolPolicyTag.DESTRUCTIVE)
    ):
        return None
    try:
        key, _ = _operation_key_for_call(
            tc, config, state.get("page_context") or {}, dict(state)
        )
    except (TypeError, ValueError):
        # Execution reports an unusable call; it is not this node's to answer.
        return None
    notice_id = f"{key.tool_name}:{key.args_hash}"
    if notice_id in (state.get("prior_failure_notices") or []):
        return None
    try:
        async with tool_session() as db:
            failure = await find_prior_failure(db, key)
    except Exception as exc:
        # Only the type: a database error's text can carry bound values.
        logger.warning(
            "Prior failure lookup failed for %s (%s); continuing to approval",
            tool_name,
            type(exc).__name__,
        )
        return None
    if failure is None or _is_temporary(tool_name, failure):
        return None
    return notice_id, failure


def _notice_payload(tool_name: str, failure: dict[str, Any]) -> dict[str, Any]:
    error = classify_error_from_payload(tool_name, failure)
    # Only lasting failures get here, whatever words the user's code printed.
    category = "fatal" if error.category == "transient" else error.category
    return {
        "error": (
            "This call was not run. The same call failed in an earlier turn: "
            f"{error.message}"
        ),
        "error_type": category,
        "error_category": failure.get("error_category") or category,
        "retry_guidance": _NOTICE_GUIDANCE,
    }


_NOT_RUN_PAYLOAD = {
    "error": (
        "This call was not run, because another call in the same batch failed "
        "in an earlier turn. It can be called again."
    ),
    "error_type": "recoverable",
}


def make_prior_failure_node(node_name: str, max_tool_loops: int) -> _Node:
    """Build the step before an approval pause, for the main path or a branch.

    ``max_tool_loops`` is the ceiling of the router that leads here.
    """

    @track_node_execution(node_name)
    async def prior_failure_node(state: AgentState, config: RunnableConfig) -> dict:
        """Answer the batch with an earlier failure, or leave it for approval."""
        last_message = state["messages"][-1]
        if not isinstance(last_message, AIMessage) or not last_message.tool_calls:
            return {}
        if state.get("tool_loop_count", 0) + 1 >= max_tool_loops:
            # A notice costs a loop. Here that would be the last one, so the
            # call could not be made again and approval would be out of reach.
            return {}

        due = [await _due_notice(tc, state, config) for tc in last_message.tool_calls]
        shown = [notice[0] for notice in due if notice is not None]
        if not shown:
            return {}

        return {
            "messages": [
                ToolMessage(
                    content=json.dumps(
                        (
                            _notice_payload(tc["name"], notice[1])
                            if notice is not None
                            else _NOT_RUN_PAYLOAD
                        ),
                        ensure_ascii=False,
                    ),
                    tool_call_id=str(tc.get("id") or ""),
                    status="error",
                )
                for tc, notice in zip(last_message.tool_calls, due, strict=True)
            ],
            "prior_failure_notices": [
                *(state.get("prior_failure_notices") or []),
                *dict.fromkeys(shown),
            ],
            "tool_loop_count": state.get("tool_loop_count", 0) + 1,
            "tools_all_deduped": False,
        }

    return cast(_Node, prior_failure_node)


def make_route_after_prior_failure(
    pause_node: str, compactor_node: str
) -> Callable[[AgentState], Hashable]:
    """Route to the pause, or back to the model once a notice answered the batch."""

    def route_after_prior_failure(state: AgentState) -> Hashable:
        answered = isinstance(state["messages"][-1], ToolMessage)
        return compactor_node if answered else pause_node

    return route_after_prior_failure
