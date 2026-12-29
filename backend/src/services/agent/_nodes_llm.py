"""Main-graph LLM node + intent-scoped tool subsets.

Extracted from ``graph.py`` so the orchestration module stays under the
800-line house rule. ``graph.py`` re-exports ``llm_node`` so legacy
callers (LangGraph builder, tests) keep working unchanged.

Two responsibilities live here:

1. **Tool-binding policy.** Each intent (``research`` / ``writing`` /
   ``knowledge_graph`` / ``general``) gets a curated subset of
   ``ALL_TOOLS``. Binding all 20 tools on every "hi" wastes ~4k input
   tokens per turn.
2. **Synthesis-vs-reasoning model selection.** Post-tool turns and
   pure ``general`` turns route through ``build_synthesis_llm`` (faster,
   cheaper); everything else uses ``_build_llm`` (the main reasoning
   model). Behavior gated by ``AGENT_LIGHTWEIGHT_SYNTHESIS``.

This module is on the hot path (every user turn). Keep imports lazy and
avoid extra work outside the gated branches.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig

from src.core.config import get_settings
from src.core.direct_openai import message_text
from src.services.agent._nodes_rag import _coerce_text
from src.services.agent._nodes_tools import (
    AGENT_LLM_TIMEOUT_SECONDS,
    freeze_destructive_tool_calls,
    pending_create_draft,
)
from src.services.agent._prompts import _LLM_NODE_STATIC_PROMPT, _merge_run_config
from src.services.agent._sanitize import _sanitize_prompt_field
from src.services.agent.observability import (
    record_loop_exhaustion,
    track_node_execution,
)
from src.services.agent.pdf_identifier import exact_pdf_answer
from src.services.agent.retrieval_provenance import (
    NO_RETRIEVAL_GUIDANCE,
    render_retrieval_prompt,
)
from src.services.agent.state import AgentState
from src.services.agent.tool_registry import (
    AgentIntent,
    is_bare_greeting_text,
    runtime_tool_descriptors,
)
from src.services.agent.tools import ALL_TOOLS, TOOL_REGISTRY

logger = logging.getLogger(__name__)


def normalize_ai_content(response: AIMessage) -> AIMessage:
    """Collapse Responses-API typed content blocks into a plain string.

    Chat Completions returns ``content`` as ``str``. The Responses API returns
    a list of typed blocks — ``{"type": "text", ...}`` plus ``reasoning`` /
    ``function_call`` items — and roughly forty call sites downstream (the
    reflection gate, the iteration ledger, memory extraction, persistence, the
    SSE emitter) index, slice or ``.lower()`` that value expecting a string.

    Normalising here, at the one boundary where a model reply enters graph
    state, keeps every one of those sites unchanged. Reasoning blocks are
    dropped rather than surfaced: they are not user-facing, and a round-trip
    test against gpt-5.6-luna confirmed the model does not need them echoed
    back to continue a tool loop — a collapsed history is accepted exactly
    like a preserved one.

    ``tool_calls`` are carried across untouched; they live on the message, not
    in ``content``.
    """
    content = response.content
    if isinstance(content, str):
        return response
    if not isinstance(content, list):
        return response.model_copy(update={"content": str(content or "")})

    text = message_text(content)
    return response.model_copy(update={"content": text})


async def invoke_agent_model(
    model: Any, messages: list, config: RunnableConfig, state: AgentState
) -> AIMessage:
    """Keep candidate citations private until the full response is checked."""
    from src.services.agent.arxiv_citations import (
        VERIFY_TAG,
        check_citations,
        search_ids,
    )

    ids = search_ids(state["messages"])
    if ids is not None:
        config = {**config, "tags": [*(config.get("tags") or []), VERIFY_TAG]}
    response = normalize_ai_content(await model.ainvoke(messages, config=config))
    return response if ids is None else check_citations(response, ids)


def tools_for_runtime_snapshot(base_tools: list, state: AgentState) -> list:
    """Append the hidden loader only for a durable, non-empty frozen catalog."""
    settings = get_settings()
    if not (
        settings.PROJECT_SKILL_RUNTIME_ENABLED
        and state.get("runtime_snapshot_id")
        and state.get("project_skill_catalog")
    ):
        return list(base_tools)
    loader = TOOL_REGISTRY.descriptor("load_project_skill")
    return [*base_tools, loader.tool] if loader is not None else list(base_tools)


def tools_for_runtime_projection(state: AgentState, *, branch: str) -> list:
    """Return the actual bind set from the shared frozen capability projection."""
    return [
        descriptor.tool
        for descriptor in runtime_tool_descriptors(branch, state, TOOL_REGISTRY)
    ]


def direct_listing_message(
    messages: list, state: AgentState, *, branch: str
) -> AIMessage | None:
    """Request a projected read through the ordinary graph tool node."""
    from uuid import uuid4

    from src.services.agent.planner import direct_project_listing
    from src.services.agent.tool_registry import ToolEffectMode

    name = direct_project_listing(messages, state, branch)
    if not name or not any(
        descriptor.name == name and descriptor.effect_mode == ToolEffectMode.READ_ONLY
        for descriptor in runtime_tool_descriptors(branch, state, TOOL_REGISTRY)
    ):
        return None
    # The executor injects the active page project and checks access. Never
    # derive a project from arbitrary text or a previous search result here.
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": {}, "id": f"direct_{name}_{uuid4().hex}"}],
    )


# ---------------------------------------------------------------------------
# Intent-scoped tool subsets
# ---------------------------------------------------------------------------

RESEARCH_TOOLS_NAMES = frozenset(
    descriptor.name for descriptor in TOOL_REGISTRY.descriptors_for_intent("research")
)
WRITING_TOOLS_NAMES = frozenset(
    descriptor.name for descriptor in TOOL_REGISTRY.descriptors_for_intent("writing")
)
KG_TOOLS_NAMES = frozenset(
    descriptor.name
    for descriptor in TOOL_REGISTRY.descriptors_for_intent("knowledge_graph")
)

# "general" binds its own tools plus every specialist tool: weak or failed
# classification lands here, and the request must still be possible (GOO-472).
# Bare greetings bind nothing, so they do not pay for the schemas.
GENERAL_TOOLS_NAMES = frozenset(
    descriptor.name for descriptor in TOOL_REGISTRY.descriptors_for_main("general")
)


def _get_tools_for_intent(intent: str) -> list:
    """Return the tool subset for a given intent."""
    descriptors = TOOL_REGISTRY.descriptors_for_main(intent)
    if intent not in {item.value for item in AgentIntent}:
        return ALL_TOOLS
    return [descriptor.tool for descriptor in descriptors]


def _tools_for_turn(intent: str, *, last_user_msg: str, retrieved: list) -> list:
    """Return the tool subset to bind for THIS turn.

    A bare-greeting general turn ("hi") with no retrieved context calls no
    tool, so binding the ``GENERAL_TOOLS_NAMES`` schemas only inflates the
    prompt (~thousands of input tokens) and slows time-to-first-token. Bind
    nothing for those turns; everything else keeps its full intent subset.

    Deliberately uses the NARROW ``_is_greeting`` predicate, not
    ``is_conversational``: an ack like "yes"/"ok"/"proceed" routinely accepts
    an action the assistant just proposed, and with ``tools=[]`` the model
    cannot call the tool — it fabricates a narrated tool call instead
    (LangSmith trace 019f33ca-fc58-7102-b3da-bb36370b1957). A greeting cannot
    be answering a question, so only greetings are safe to strip.
    """
    if intent == "general" and not retrieved and _is_greeting(last_user_msg):
        return []
    return _get_tools_for_intent(intent)


# Bare greetings that warrant a templated, zero-LLM reply. Deliberately
# NARROWER than ``is_conversational`` — acks like "yes"/"no"/"thanks"/"ok"
# are excluded because they often answer a prior question (e.g. a HITL
# confirmation) and must still reach the model.
_GREETING_PATTERNS: frozenset[str] = frozenset(
    {
        "hi",
        "hii",
        "hiya",
        "hey",
        "heya",
        "hello",
        "hello there",
        "hi there",
        "hey there",
        "yo",
        "greetings",
        "good morning",
        "good afternoon",
        "good evening",
    }
)


def _is_greeting(content: str) -> bool:
    """Return ``True`` when *content* is a bare greeting.

    Exact match (punctuation- and whitespace-tolerant) against
    ``_GREETING_PATTERNS`` — e.g. ``"hi"``, ``"Hello!"``, ``"good morning"``.
    A greeting carrying a real request ("hi, can you search arxiv") does NOT
    match, so it still reaches the model.
    """
    return is_bare_greeting_text(content)


def _greeting_reply(
    last_user_msg: str, page_context: dict, messages: list
) -> str | None:
    """Templated greeting reply, or ``None`` when *last_user_msg* is not a bare
    greeting.

    Project-aware when the page context is a project; varies first-greeting vs
    repeat so it does not read as canned. Costs ZERO LLM round-trips — this is
    the whole point of the fast-path.
    """
    if not _is_greeting(last_user_msg):
        return None

    ctx = page_context or {}
    project = ctx.get("project_name") if ctx.get("type") == "project" else None
    if project:
        return f"Hi — back to “{project}”. What would you like to do next?"

    user_turns = sum(1 for m in messages if isinstance(m, HumanMessage))
    if user_turns > 1:
        return (
            "Hi again — what would you like to work on? I can find papers, "
            "manage projects, add documents, summarize, or take notes."
        )
    return "Hi — how can I help with your research today?"


# ---------------------------------------------------------------------------
# Main LLM node
# ---------------------------------------------------------------------------


# Injected instead of a Retrieved-context block when retrieval came back
# empty. Without it, the static "[Doc N]" citation rule plus a silently
# absent context block leads the model to improvise a bibliography from
# parametric memory (user-reproduced 2026-07-04: a fabricated "Cited
# sources" list with unverifiable references). Provenance over assertion:
# an honest "nothing retrieved" beats fake citations.
def _retrieval_context_part(retrieved: list, messages: list | None = None) -> str:
    """The system-prompt block for this turn's retrieval outcome.

    Non-empty retrieval renders the numbered [Doc N] context block the
    citation rule refers to; empty retrieval renders the explicit
    anti-fabrication guidance instead of silently omitting the block.
    """
    return render_retrieval_prompt(retrieved, messages or [])


def _attachment_status_part(statuses: list) -> str:
    """Explain unavailable requested attachments without exposing internals."""
    if not isinstance(statuses, list):
        return ""
    unavailable: list[str] = []
    for item in statuses:
        if not isinstance(item, dict) or item.get("status") == "ready":
            continue
        title = _sanitize_prompt_field(str(item.get("title") or "attached file"))
        status = item.get("status")
        if status == "processing":
            detail = "is still being processed"
        else:
            detail = "is not available to read"
        unavailable.append(f"- {title} {detail}.")
    if not unavailable:
        return ""
    return (
        "Requested attached files were not all readable for this turn:\n"
        + "\n".join(unavailable)
        + "\nDo not claim facts from an unavailable attachment or invent its content."
    )


@track_node_execution("llm_node")
async def llm_node(state: AgentState, config: RunnableConfig) -> dict:
    """Call the LLM with system prompt, RAG context, and bound tools."""
    # Lazy import — graph.py owns the canonical LLM builder + the message
    # sanitiser, but importing them at module load would create a cycle
    # (graph.py re-exports llm_node from here).
    from src.services.agent.graph import _build_llm, _sanitize_messages

    copied = exact_pdf_answer(state)
    if copied is not None:
        return {"messages": [AIMessage(content=copied)]}

    listing = direct_listing_message(state["messages"], state, branch="main")
    if listing is not None:
        return {"messages": [listing]}
    sanitized = _sanitize_messages(state["messages"])
    pending_reply, pending_guidance = pending_create_draft(state["messages"])
    mixed_pending_create = bool(pending_guidance)
    if pending_reply is not None:
        return {"messages": [pending_reply]}
    page_context = state.get("page_context", {})
    retrieved = state.get("retrieved_contexts", [])
    intent = state.get("intent", "general")
    reasoning_effort = state.get("reasoning_effort")

    # The actual last HumanMessage, regardless of content shape — NOT
    # filtered on isinstance(content, str). That filter used to walk past an
    # image-only turn's list content to the PREVIOUS turn's text, so a
    # multimodal turn following a greeting ("hi") inherited "hi" as its
    # last_user_msg (M4). _coerce_text flattens list content the same way
    # rag_node does for its own last_user_msg (_nodes_rag.py); an image with
    # no text block coerces to "", which is correctly never a greeting.
    last_human_msg = next(
        (m for m in reversed(state["messages"]) if isinstance(m, HumanMessage)),
        None,
    )
    last_user_msg = (
        _coerce_text(last_human_msg.content) if last_human_msg is not None else ""
    )

    # Greeting fast-path — a bare greeting needs no model. Return a templated
    # on-brand reply with ZERO LLM round-trip (~50ms vs ~1s). Fires only for
    # general intent with no retrieved context, only for true greetings (NOT
    # acks like "yes"/"thanks", which may answer a prior question), and never
    # for non-string content: an image/list-content turn is never a bare
    # greeting, so it must always reach the model instead of being answered
    # from stale coerced/previous-turn text (M4).
    if (
        intent == "general"
        and reasoning_effort is None
        and not retrieved
        and (last_human_msg is None or isinstance(last_human_msg.content, str))
    ):
        greeting = _greeting_reply(last_user_msg, page_context, state["messages"])
        if greeting is not None:
            return {"messages": [AIMessage(content=greeting)]}

    # Bind the per-turn tool subset. Conversational general turns ("hi") get
    # zero tools (see _tools_for_turn) so a greeting prompt stays small.
    # A pending draft closes execution for the turn.
    intent_tools = (
        []
        if mixed_pending_create
        else tools_for_runtime_projection(state, branch="main")
    )

    # Lightweight model selection. Two cases use the synthesis deployment:
    #
    # 1. Post-tool synthesis turn (last message is ToolMessage) — heavy
    #    reasoning already happened before the tool call; this turn is
    #    pure prose synthesis. Saves ~5-15s.
    #
    # 2. No tools bound this turn. Nothing can be called, so there is no
    #    decision to make and the cheap tier is strictly correct. "hi",
    #    "thanks" and small talk land here because _tools_for_turn strips
    #    tools for greetings — trace 019e19f2 ("hi" took 13s on gpt-5) stays
    #    fixed. This used to test intent == "general", which was a proxy for
    #    the same thing and a wrong one: general turns that DO carry the full
    #    tool set were sent to the cheap tier and then asked to choose among
    #    them. Deciding which tool to call is the job the small tiers are
    #    worst at, so derive the condition instead of proxying for it.
    #
    # Both cases gated by AGENT_LIGHTWEIGHT_SYNTHESIS so a single env var
    # disables the optimisation if quality regresses.
    settings = get_settings()
    last_is_tool_msg = bool(sanitized) and isinstance(sanitized[-1], ToolMessage)
    use_synthesis = reasoning_effort is None and (
        mixed_pending_create
        or (
            settings.AGENT_LIGHTWEIGHT_SYNTHESIS
            and (last_is_tool_msg or not intent_tools)
        )
    )
    try:
        if use_synthesis:
            from src.services.agent.llm_factory import build_synthesis_llm

            llm = build_synthesis_llm(max_tokens=4096, tool_calling=True)
            logger.debug(
                "llm_node: using synthesis model (intent=%s, last_is_tool=%s)",
                intent,
                last_is_tool_msg,
            )
        else:
            llm = _build_llm(
                model_override=state.get("model") or None,
                **(
                    {"reasoning_effort_override": reasoning_effort}
                    if reasoning_effort
                    else {}
                ),
            )
    except RuntimeError as exc:
        # Only the missing-Azure/OpenAI-config RuntimeError is degraded
        # gracefully; any other RuntimeError from the build propagates.
        if "must be configured" not in str(exc):
            raise
        logger.error(
            "llm_node: LLM build failed — Azure/OpenAI config missing (intent=%s)",
            intent,
            exc_info=True,
        )
        return {
            "messages": [
                AIMessage(
                    content=(
                        "The assistant is temporarily unavailable due to a "
                        "configuration issue. Please contact support or try again later."
                    ),
                ),
            ],
            "last_error": "llm_config_error",
            "error_count": state.get("error_count", 0) + 1,
        }
    from src.services.agent.llm_factory import (
        get_synthesis_model_name,
        resolve_chat_deployment,
    )
    from src.services.agent.runtime_context import (
        forced_synthesis_static_prompt,
        render_dynamic_context,
    )

    resolved_model = (
        get_synthesis_model_name()
        if use_synthesis
        else resolve_chat_deployment(state.get("model") or None)
    )
    dynamic_context = render_dynamic_context(
        state,
        config,
        resolved_model=resolved_model,
        execution_closed=mixed_pending_create,
        branch="main",
        messages=sanitized,
        server_guidance=[pending_guidance] if pending_guidance else (),
    )
    from src.services.agent.reflection import reflection_revision_messages

    messages = [
        SystemMessage(
            content=(
                forced_synthesis_static_prompt()
                if mixed_pending_create
                else _LLM_NODE_STATIC_PROMPT
            )
        ),
        SystemMessage(content=dynamic_context),
        *sanitized,
        # R8-A2: on a reflection "revise" pass, hand the review issues back.
        # Transient — never returned, so never checkpointed.
        *reflection_revision_messages(state),
    ]
    # parallel_tool_calls=False forces gpt-5 to emit one tool_call per turn.
    # Trace 019e18f0 showed 13+ parallel search_arxiv calls when this was
    # implicitly True — agent never got a chance to see the first result
    # before issuing more searches.
    llm_with_tools = llm.bind_tools(
        intent_tools,
        parallel_tool_calls=settings.AGENT_PARALLEL_TOOL_CALLS,
    )
    invoke_config = _merge_run_config(
        config,
        run_name=f"llm_node:{intent}",
        tags=[f"intent:{intent}", "subgraph:main"],
    )
    try:
        response = await asyncio.wait_for(
            invoke_agent_model(llm_with_tools, messages, invoke_config, state),
            timeout=AGENT_LLM_TIMEOUT_SECONDS,
        )
        response = freeze_destructive_tool_calls(response, page_context)
    except asyncio.TimeoutError:
        logger.warning(
            "llm_node: LLM exceeded %ds (intent=%s); emitting fallback",
            AGENT_LLM_TIMEOUT_SECONDS,
            intent,
        )
        return {
            "messages": [
                AIMessage(
                    response_metadata={"deferred_final": True},
                    content=(
                        "The model took too long to respond. Please try again "
                        "or rephrase your request."
                    ),
                ),
            ],
            "last_error": "llm_timeout",
            "error_count": state.get("error_count", 0) + 1,
        }

    return {
        "messages": [response],
    }


@track_node_execution("force_synthesis_node")
async def force_synthesis_node(state: AgentState, config: RunnableConfig) -> dict:
    """Final-answer LLM call when the main-graph tool-loop ceiling was hit
    (or a fully-deduped batch left nothing new to run).

    Mirrors ``research_force_synthesis_node`` in the research subgraph:
    when ``should_continue`` sees ``tool_loop_count >= MAX_TOOL_LOOPS`` but
    the model is still emitting tool_calls, we strip the unanswered
    tool_calls and re-invoke the LLM with NO tools bound so it must
    produce text. Without this guard, reflection sees an empty AIMessage
    plus orphan tool_calls and flags a "no response" major issue
    (cf. trace 019e1903 in the research subgraph).

    Uses the lightweight synthesis deployment — pure prose, no routing.
    Bumps ``tool_loop_count`` past the ceiling + sets ``_force_synthesis_fired``
    so should_continue cannot loop back here if the response still contains
    stray tool_calls (defective model).
    """
    from src.services.agent._builders import MAX_TOOL_LOOPS
    from src.services.agent.graph import _build_llm, _sanitize_messages
    from src.services.agent.llm_factory import build_synthesis_llm

    # Two routes land here: the tool-loop ceiling (degraded answer from
    # partial results) and a fully-deduped batch (route_after_tool_node — the
    # model only repeated finished calls). Only the ceiling is an exhaustion
    # (R8-A8).
    deduped = bool(state.get("tools_all_deduped"))
    if not deduped:
        record_loop_exhaustion(state.get("intent", "general"), "main")

    messages = list(state["messages"])
    # Drop trailing AIMessage with unanswered tool_calls so the synthesis
    # turn sees a clean conversational head.
    while messages and isinstance(messages[-1], AIMessage) and messages[-1].tool_calls:
        messages.pop()

    sanitized = _sanitize_messages(messages)
    reasoning_effort = state.get("reasoning_effort")
    llm = (
        _build_llm(
            model_override=state.get("model") or None,
            reasoning_effort_override=reasoning_effort,
        )
        if reasoning_effort is not None
        else build_synthesis_llm(max_tokens=4096)
    )
    from src.services.agent.llm_factory import (
        get_synthesis_model_name,
        resolve_chat_deployment,
    )
    from src.services.agent.runtime_context import (
        DEDUPED_BATCH_SYNTHESIS_GUIDANCE,
        forced_synthesis_static_prompt,
        render_dynamic_context,
    )

    dynamic_context = render_dynamic_context(
        state,
        config,
        resolved_model=(
            resolve_chat_deployment(state.get("model") or None)
            if reasoning_effort is not None
            else get_synthesis_model_name()
        ),
        execution_closed=True,
        branch="main",
        messages=sanitized,
        server_guidance=(
            DEDUPED_BATCH_SYNTHESIS_GUIDANCE
            if deduped
            else (
                f"Final synthesis reached the per-turn budget after {state.get('tool_loop_count', 0)} tool calls.",
                "Use completed tool results only. An unanswered or pending tool request is not completion evidence. State clearly what could not be completed.",
            )
        ),
    )
    full = [
        SystemMessage(content=forced_synthesis_static_prompt()),
        SystemMessage(content=dynamic_context),
        *sanitized,
    ]
    invoke_config = _merge_run_config(
        config,
        run_name="force_synthesis_node",
        tags=[
            f"intent:{state.get('intent', 'general')}",
            "subgraph:main",
            "phase:synthesis",
        ],
    )
    try:
        response = await asyncio.wait_for(
            invoke_agent_model(llm, full, invoke_config, state),
            timeout=AGENT_LLM_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "force_synthesis_node: LLM exceeded %ds; emitting fallback",
            AGENT_LLM_TIMEOUT_SECONDS,
        )
        # Honest fallback: do not claim "I gathered results" — the tool
        # results may have been empty or the synthesis may have produced
        # nothing usable. Surface the timeout plainly and tell the user what
        # to do; this must not read as a successful-but-empty completion
        # (the phantom-search failure mode).
        tool_count = state.get("tool_loop_count", 0)
        response = AIMessage(
            response_metadata={"deferred_final": True},
            content=(
                "I ran my tool calls but the final summary step timed out "
                f"({AGENT_LLM_TIMEOUT_SECONDS}s) before producing an answer. "
                "Please ask me again — the tool results are still in context "
                "so a retry can synthesize them directly."
                if tool_count
                else (
                    "The final response step timed out "
                    f"({AGENT_LLM_TIMEOUT_SECONDS}s) before producing an "
                    "answer. Please send your request again."
                )
            ),
        )

    return {
        "messages": [response],
        # Bump past ceiling so a defective response with stray tool_calls
        # cannot re-enter forced synthesis (would loop infinitely).
        "tool_loop_count": MAX_TOOL_LOOPS + 1,
        "_force_synthesis_fired": True,
    }


__all__ = [
    "RESEARCH_TOOLS_NAMES",
    "WRITING_TOOLS_NAMES",
    "KG_TOOLS_NAMES",
    "GENERAL_TOOLS_NAMES",
    "_get_tools_for_intent",
    "_tools_for_turn",
    "_is_greeting",
    "_greeting_reply",
    "llm_node",
    "force_synthesis_node",
]
