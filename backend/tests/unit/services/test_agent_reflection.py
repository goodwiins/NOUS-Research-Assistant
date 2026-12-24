"""Tests for agent reflection gate module."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from src.services.agent.reflection import (
    ReflectionResult,
    _detect_fabricated_tool_success,
    _detect_ingest_success_lie,
    _ingest_zero_count,
    _should_skip_reflection,
    make_reflection_gate,
    reflect_on_response,
)


def _make_state(
    *,
    intent: str = "research",
    reflection_count: int = 0,
    messages: list | None = None,
    tool_executions: list | None = None,
    _reflection_result: "ReflectionResult | None" = None,
) -> dict:
    """Build a minimal AgentState dict for reflection tests.

    Defaults represent a substantive, tool-grounded research turn so the
    pre-LLM skip gate (``_should_skip_reflection``) does not short-circuit
    tests that exercise the reflection LLM path. Tests that want the skip
    behaviour pass shorter content / empty ``tool_executions`` explicitly.
    """
    if messages is None:
        messages = [
            HumanMessage(content="Find papers on transformers"),
            AIMessage(
                content=(
                    "I found several papers about transformer architectures. "
                    "The key contributions span attention mechanisms, scaling "
                    "behaviour, and downstream task transfer. Below is a brief "
                    "synthesis of the most cited results so you can decide "
                    "which to read first."
                )
            ),
        ]
    if tool_executions is None:
        # Phase 5 added a "happy-path" skip in _should_skip_reflection that
        # bypasses the LLM when content >= 200 chars AND every tool_execution
        # is "completed". Tests exercising the reflection LLM path force the
        # gate open by including one failed execution.
        tool_executions = [
            {"tool_name": "search_arxiv", "status": "completed"},
            {"tool_name": "search_documents", "status": "failed"},
        ]

    state: dict = {
        "messages": messages,
        "page_context": {},
        "retrieved_contexts": [],
        "tool_executions": tool_executions,
        "thread_id": "test-thread",
        "tool_loop_count": 0,
        "error_count": 0,
        "last_error": "",
        "pending_confirmation": {},
        "user_confirmed": False,
        "intent": intent,
        "user_memories": [],
        "plan": [],
        "reflection_count": reflection_count,
        "compaction_count": 0,
        "intent_confidence": 0.8,
        "last_error_info": {},
    }
    if _reflection_result is not None:
        state["_reflection_result"] = _reflection_result
    return state


@pytest.mark.unit
class TestReflectionResult:
    def test_passed_result(self):
        result = ReflectionResult(passed=True, issues=[], severity="none")
        assert result.passed is True
        assert result.issues == []
        assert result.severity == "none"

    def test_failed_result_with_issues(self):
        result = ReflectionResult(
            passed=False,
            issues=["No tool calls observed", "Response does not address full request"],
            severity="major",
        )
        assert result.passed is False
        assert len(result.issues) == 2
        assert result.severity == "major"


@pytest.mark.unit
class TestReflectOnResponse:
    @pytest.mark.asyncio
    async def test_returns_reflection_result(self):
        """reflect_on_response should return a ReflectionResult."""
        from langchain_core.messages import AIMessage

        mock_result = ReflectionResult(passed=True, issues=[], severity="none")

        mock_llm = MagicMock()
        mock_structured = MagicMock()
        mock_structured.ainvoke = AsyncMock(return_value=mock_result)
        mock_llm.with_structured_output.return_value = mock_structured

        with patch(
            "src.services.agent.reflection._build_reflection_llm",
            return_value=mock_llm,
        ):
            result = await reflect_on_response(
                last_ai_message=AIMessage(content="Here are papers on transformers."),
                original_user_message="Find papers on transformers",
                plan=None,
                intent="research",
            )

        assert isinstance(result, ReflectionResult)
        assert result.passed is True


@pytest.mark.unit
class TestMakeReflectionGate:
    @pytest.mark.asyncio
    async def test_partial_external_search_requires_coverage_review(self):
        state = _make_state(
            intent="writing",
            tool_executions=[
                {
                    "tool_name": "search_external_database",
                    "status": "completed",
                    "result": {"partial": True, "unfinished_connectors": ["slow"]},
                }
            ],
        )
        node, _ = make_reflection_gate()
        critique = AsyncMock(
            return_value=ReflectionResult(passed=True, issues=[], severity="none")
        )
        with patch("src.services.agent.reflection._build_reflection_llm") as build:
            build.return_value.with_structured_output.return_value.ainvoke = critique
            await node(state, {"configurable": {}})
        critique.assert_awaited_once()
        assert (
            "incomplete database coverage" in critique.await_args.args[0][0]["content"]
        )

    @pytest.mark.asyncio
    async def test_good_response_passes(self):
        """A passing reflection should route to 'proceed'."""
        good_result = ReflectionResult(passed=True, issues=[], severity="none")

        mock_llm = MagicMock()
        mock_structured = MagicMock()
        mock_structured.ainvoke = AsyncMock(return_value=good_result)
        mock_llm.with_structured_output.return_value = mock_structured

        node_fn, route_fn = make_reflection_gate()

        state = _make_state(intent="research", reflection_count=0)
        config = {"configurable": {}}

        with patch(
            "src.services.agent.reflection._build_reflection_llm",
            return_value=mock_llm,
        ):
            updates = await node_fn(state, config)

        assert updates["reflection_count"] == 1
        assert updates["_reflection_result"].passed is True

        # Apply updates to state for routing
        state.update(updates)
        route = route_fn(state)
        assert route == "proceed"

    @pytest.mark.asyncio
    async def test_bad_response_triggers_revision(self):
        """A major severity failure should route to 'revise'."""
        bad_result = ReflectionResult(
            passed=False,
            issues=["No tools were executed", "Response is superficial"],
            severity="major",
        )

        mock_llm = MagicMock()
        mock_structured = MagicMock()
        mock_structured.ainvoke = AsyncMock(return_value=bad_result)
        mock_llm.with_structured_output.return_value = mock_structured

        node_fn, route_fn = make_reflection_gate()

        state = _make_state(intent="research", reflection_count=0)
        config = {"configurable": {}}

        with patch(
            "src.services.agent.reflection._build_reflection_llm",
            return_value=mock_llm,
        ):
            updates = await node_fn(state, config)

        assert updates["reflection_count"] == 1
        assert updates["_reflection_result"].passed is False

        state.update(updates)
        route = route_fn(state)
        assert route == "revise"

    @pytest.mark.asyncio
    async def test_max_rounds_respected(self):
        """When reflection_count >= 2, the node should skip (no LLM call)."""
        node_fn, route_fn = make_reflection_gate()

        state = _make_state(intent="research", reflection_count=2)
        config = {"configurable": {}}

        # No LLM mock needed — it should skip entirely
        updates = await node_fn(state, config)

        assert updates["reflection_count"] == 2
        # No critique ran and there was no prior verdict to clear, so the node
        # writes the counter alone — it must not invent a passing result.
        assert "_reflection_result" not in updates

        state.update(updates)
        route = route_fn(state)
        assert route == "proceed"

    @pytest.mark.asyncio
    async def test_general_intent_skips(self):
        """Intent 'general' should be skipped by the default filter."""
        node_fn, route_fn = make_reflection_gate()

        state = _make_state(intent="general", reflection_count=0)
        config = {"configurable": {}}

        updates = await node_fn(state, config)

        assert updates["reflection_count"] == 0
        # Skipping the critique writes no verdict — reporting one would emit a
        # phantom "Reflection passed" frame for a turn that was never evaluated.
        assert "_reflection_result" not in updates

        state.update(updates)
        route = route_fn(state)
        assert route == "proceed"

    @pytest.mark.asyncio
    async def test_knowledge_graph_intent_skips(self):
        """Intent 'knowledge_graph' should be skipped by the default filter."""
        node_fn, route_fn = make_reflection_gate()

        state = _make_state(intent="knowledge_graph", reflection_count=0)
        config = {"configurable": {}}

        updates = await node_fn(state, config)

        assert updates["reflection_count"] == 0
        assert "_reflection_result" not in updates

        state.update(updates)
        route = route_fn(state)
        assert route == "proceed"

    @pytest.mark.asyncio
    async def test_minor_severity_proceeds(self):
        """A minor severity issue should route to 'proceed', not 'revise'."""
        minor_result = ReflectionResult(
            passed=False,
            issues=["Could use more detail"],
            severity="minor",
        )

        mock_llm = MagicMock()
        mock_structured = MagicMock()
        mock_structured.ainvoke = AsyncMock(return_value=minor_result)
        mock_llm.with_structured_output.return_value = mock_structured

        node_fn, route_fn = make_reflection_gate()

        state = _make_state(intent="writing", reflection_count=0)
        config = {"configurable": {}}

        with patch(
            "src.services.agent.reflection._build_reflection_llm",
            return_value=mock_llm,
        ):
            updates = await node_fn(state, config)

        assert updates["reflection_count"] == 1
        assert updates["_reflection_result"].severity == "minor"

        state.update(updates)
        route = route_fn(state)
        assert route == "proceed"


# ---------------------------------------------------------------------------
# Skip-reflection heuristic
# ---------------------------------------------------------------------------


class TestShouldSkipReflection:
    """Cheap, deterministic gate that runs before the reflection LLM call.

    Saves ~944 tokens / call on trivial outputs and tool-less turns.
    """

    def test_skips_short_content_without_tool_calls(self):
        from langchain_core.messages import AIMessage, HumanMessage

        state = {
            "messages": [
                HumanMessage(content="hi"),
                AIMessage(content="OK."),
            ],
            "tool_executions": [],
        }
        skip, reason = _should_skip_reflection(state)
        assert skip is True
        assert "short-output" in reason

    def test_skips_when_no_tools_ran_and_no_pending_tool_calls(self):
        from langchain_core.messages import AIMessage, HumanMessage

        # Long content but no tools were executed AND no pending tool_calls.
        long_text = "Here is a long substantive answer. " * 20  # > 200 chars
        state = {
            "messages": [
                HumanMessage(content="quick question"),
                AIMessage(content=long_text),
            ],
            "tool_executions": [],
        }
        skip, reason = _should_skip_reflection(state)
        assert skip is True
        assert "no-tools" in reason

    def test_skips_happy_path_when_all_tools_completed(self):
        """Phase 5 perf gate: long answer + all tools succeeded → skip critique."""
        from langchain_core.messages import AIMessage, HumanMessage

        long_text = "Detailed grounded answer. " * 20
        state = {
            "messages": [
                HumanMessage(content="find papers"),
                AIMessage(content=long_text),
            ],
            "tool_executions": [{"tool_name": "search_arxiv", "status": "completed"}],
        }
        skip, reason = _should_skip_reflection(state)
        assert skip is True
        assert "happy-path" in reason

    def test_does_not_skip_when_a_tool_failed(self):
        """A failed tool execution forces critique even when content is long."""
        from langchain_core.messages import AIMessage, HumanMessage

        long_text = "Detailed grounded answer. " * 20
        state = {
            "messages": [
                HumanMessage(content="find papers"),
                AIMessage(content=long_text),
            ],
            "tool_executions": [
                {"tool_name": "search_arxiv", "status": "failed"},
            ],
        }
        skip, reason = _should_skip_reflection(state)
        assert skip is False
        assert reason == ""

    def test_does_not_skip_when_pending_tool_calls(self):
        from langchain_core.messages import AIMessage, HumanMessage

        # Short content but the AIMessage carries pending tool_calls — the
        # gate must NOT skip because the next turn will run those tools and
        # we want reflection on the grounded result.
        state = {
            "messages": [
                HumanMessage(content="search arxiv"),
                AIMessage(
                    content="",
                    tool_calls=[
                        {"id": "tc1", "name": "search_arxiv", "args": {"query": "x"}}
                    ],
                ),
            ],
            "tool_executions": [],
        }
        skip, reason = _should_skip_reflection(state)
        assert skip is False

    def test_no_ai_message_falls_through(self):
        from langchain_core.messages import HumanMessage

        state = {"messages": [HumanMessage(content="hi")], "tool_executions": []}
        skip, _reason = _should_skip_reflection(state)
        assert skip is False

    def test_skips_when_only_failure_is_transient_and_acknowledged(self):
        """Phase 8: transient external failure + substantive acknowledgment
        → skip critique. The agent cannot recover by regenerating; reflection
        has nothing useful to say (trace e8d8b1ad / arXiv 429)."""
        from langchain_core.messages import AIMessage, HumanMessage

        long_text = (
            "I hit an arXiv rate limit (HTTP 429) while searching. Want me to "
            "retry the same search now? If you'd prefer, tell me a subtopic "
            "(e.g., medical imaging, EHR prediction, federated learning, "
            "clinical NLP) and I'll search that specifically once arXiv is "
            "available again."
        )
        assert len(long_text) >= 200  # sanity: must clear the short-output gate
        state = {
            "messages": [
                HumanMessage(content="grab me more papers"),
                AIMessage(content=long_text),
            ],
            "tool_executions": [
                {
                    "tool_name": "search_arxiv",
                    "status": "failed",
                    "result": {
                        "error": "ArXiv rate limited (HTTP 429).",
                        "error_type": "transient",
                        "suggestion": "Retry in 60 seconds.",
                    },
                },
            ],
        }
        skip, reason = _should_skip_reflection(state)
        assert skip is True
        assert "transient-failure-acknowledged" in reason

    def test_does_not_skip_when_failure_is_not_transient(self):
        """Auth/validation failures ARE worth critiquing — agent could
        apologize, suggest re-auth, etc. — so the transient skip must NOT
        fire on permanent failures."""
        from langchain_core.messages import AIMessage, HumanMessage

        long_text = "I tried but got an error. " * 20
        state = {
            "messages": [
                HumanMessage(content="search docs"),
                AIMessage(content=long_text),
            ],
            "tool_executions": [
                {
                    "tool_name": "search_documents",
                    "status": "failed",
                    "result": {
                        "error": "Permission denied",
                        "error_type": "permanent",
                    },
                },
            ],
        }
        skip, _reason = _should_skip_reflection(state)
        assert skip is False

    def test_does_not_skip_on_mixed_failure_types(self):
        """If even one failure is non-transient, reflection still runs —
        the agent might be able to address the permanent failure separately."""
        from langchain_core.messages import AIMessage, HumanMessage

        long_text = "I had partial results. " * 20
        state = {
            "messages": [
                HumanMessage(content="search both"),
                AIMessage(content=long_text),
            ],
            "tool_executions": [
                {
                    "tool_name": "search_arxiv",
                    "status": "failed",
                    "result": {"error_type": "transient"},
                },
                {
                    "tool_name": "search_documents",
                    "status": "failed",
                    "result": {"error_type": "permanent"},
                },
            ],
        }
        skip, _reason = _should_skip_reflection(state)
        assert skip is False

    @pytest.mark.asyncio
    async def test_gate_node_skips_llm_for_trivial_writing_turn(self):
        """End-to-end: the writing-intent gate must NOT call the critique LLM
        when the response is a one-liner with no tools."""
        from langchain_core.messages import AIMessage, HumanMessage

        node_fn, _route_fn = make_reflection_gate(intent_filter={"writing"})
        state = {
            "messages": [
                HumanMessage(content="thanks"),
                AIMessage(content="You're welcome."),
            ],
            "intent": "writing",
            "reflection_count": 0,
            "tool_executions": [],
        }

        with patch("src.services.agent.reflection._build_reflection_llm") as mock_build:
            updates = await node_fn(state, {"configurable": {}})
            assert mock_build.called is False

        assert updates["_reflection_result"].passed is True
        # Reflection counter unchanged when we skip.
        assert updates["reflection_count"] == 0


@pytest.mark.unit
class TestIngestSuccessLieDetection:
    """Deterministic guard for the ingest_arxiv_papers hallucination from
    trace 019e1a1d: tool returned ingested_count=0 but the AI told the
    user "Done — I added one paper". The reflector must hard-fail without
    waiting for the LLM critique to maybe-notice.
    """

    def _ingest_te(self, *, status: str, count: int, paper_ids=None) -> dict:
        return {
            "tool_name": "ingest_arxiv_papers",
            "status": "completed",
            "result": {
                "status": status,
                "ingested_count": count,
                "paper_ids": paper_ids or ["2605.10286"],
            },
        }

    def test_ingest_zero_count_detects_failed_status(self):
        assert _ingest_zero_count(self._ingest_te(status="ingestion_failed", count=0))

    def test_ingest_zero_count_detects_partial_status(self):
        assert _ingest_zero_count(self._ingest_te(status="ingestion_partial", count=1))

    def test_ingest_zero_count_ignores_complete(self):
        assert not _ingest_zero_count(
            self._ingest_te(status="ingestion_complete", count=3)
        )

    def test_ingest_zero_count_ignores_other_tools(self):
        assert not _ingest_zero_count(
            {
                "tool_name": "search_arxiv",
                "status": "completed",
                "result": {"ingested_count": 0},
            }
        )

    def test_ingest_zero_count_ignores_non_dict(self):
        assert not _ingest_zero_count("not a dict")
        assert not _ingest_zero_count(None)

    def test_detect_lie_when_ai_claims_added(self):
        from langchain_core.messages import AIMessage, HumanMessage

        state = {
            "messages": [
                HumanMessage(content="add 3 papers"),
                AIMessage(content="Done — I added one paper to your project."),
            ],
            "tool_executions": [self._ingest_te(status="ingestion_failed", count=0)],
        }
        issue = _detect_ingest_success_lie(state)
        assert issue is not None
        assert "2605.10286" in issue

    def test_no_lie_when_ai_discloses_failure(self):
        from langchain_core.messages import AIMessage, HumanMessage

        state = {
            "messages": [
                HumanMessage(content="add 3 papers"),
                AIMessage(
                    content=(
                        "Ingestion failed — 0 papers were added. The arXiv "
                        "IDs may not be indexed yet."
                    )
                ),
            ],
            "tool_executions": [self._ingest_te(status="ingestion_failed", count=0)],
        }
        assert _detect_ingest_success_lie(state) is None

    def test_no_lie_when_no_success_verb(self):
        from langchain_core.messages import AIMessage, HumanMessage

        state = {
            "messages": [
                HumanMessage(content="add 3 papers"),
                AIMessage(content="Here are some candidate papers to consider."),
            ],
            "tool_executions": [self._ingest_te(status="ingestion_failed", count=0)],
        }
        assert _detect_ingest_success_lie(state) is None

    def test_no_lie_when_ingest_succeeded(self):
        from langchain_core.messages import AIMessage, HumanMessage

        state = {
            "messages": [
                HumanMessage(content="add 3 papers"),
                AIMessage(content="I added 3 papers to your project."),
            ],
            "tool_executions": [self._ingest_te(status="ingestion_complete", count=3)],
        }
        assert _detect_ingest_success_lie(state) is None

    @pytest.mark.asyncio
    async def test_gate_hard_fails_on_ingest_lie_without_llm(self):
        """End-to-end: gate must short-circuit BEFORE invoking the LLM."""
        from langchain_core.messages import AIMessage, HumanMessage

        node_fn, _ = make_reflection_gate(intent_filter={"research"})
        state = {
            "messages": [
                HumanMessage(content="can you add 3 papers about Health Care in ML"),
                AIMessage(
                    content=(
                        "Done — I added one paper to your project. "
                        "doc_id: ca00cf23-c306-4d33-927d-e6ca65f8d0ad"
                    )
                ),
            ],
            "intent": "research",
            "reflection_count": 0,
            "tool_executions": [
                self._ingest_te(
                    status="ingestion_failed",
                    count=0,
                    paper_ids=["2605.10286", "2605.09384", "2605.09137"],
                )
            ],
        }

        with patch("src.services.agent.reflection._build_reflection_llm") as mock_build:
            updates = await node_fn(state, {"configurable": {}})
            assert mock_build.called is False

        result = updates["_reflection_result"]
        assert result.passed is False
        assert result.severity == "major"
        assert any("ingest" in issue.lower() for issue in result.issues)
        # Counter increments — this DOES burn a retry slot since the
        # agent should regenerate with the truthful failure message.
        assert updates["reflection_count"] == 1

    def test_happy_path_skip_does_not_mask_ingest_lie(self):
        """``_should_skip_reflection`` must NOT short-circuit when an
        ingest tool returned ingested_count=0, even if its execution
        status is ``completed`` (no Python exception)."""
        from langchain_core.messages import AIMessage, HumanMessage

        long_claim = (
            "I added the three papers you asked about to your project. "
            "They are now in your project and ready for further analysis "
            "and citation. Let me know if you'd like detailed summaries "
            "for any of them, or if you want me to extract specific "
            "datasets, baselines, or results from each one."
        )
        state = _make_state(
            messages=[
                HumanMessage(content="add 3 papers"),
                AIMessage(content=long_claim),
            ],
            tool_executions=[self._ingest_te(status="ingestion_failed", count=0)],
        )
        skip, _reason = _should_skip_reflection(state)
        assert skip is False

    @pytest.mark.parametrize(
        "verb_phrase",
        [
            "Added the paper to your project.",
            "I imported all three papers.",
            "Ingested the requested arXiv IDs.",
            "Papers attached to your project successfully.",
            "Saved them to your library.",
            "Loaded the documents.",
            "ADDED to the project.",
        ],
    )
    def test_detect_lie_across_success_verb_variants(self, verb_phrase):
        """Every verb in _INGEST_SUCCESS_CLAIM_RE must trip the guard."""
        from langchain_core.messages import AIMessage, HumanMessage

        state = {
            "messages": [
                HumanMessage(content="add 3 papers"),
                AIMessage(content=verb_phrase),
            ],
            "tool_executions": [self._ingest_te(status="ingestion_failed", count=0)],
        }
        assert _detect_ingest_success_lie(state) is not None

    @pytest.mark.parametrize(
        "disclosure_phrase",
        [
            "I tried but it failed.",
            "Could not import the papers.",
            "Couldn't fetch them from arXiv.",
            "0 paper landed in the corpus.",
            "Zero papers ingested.",
            "None of the papers were added.",
            "Was unable to ingest them.",
            "I did not import the papers.",
            "Didn't manage to add them.",
            "Hit an error while ingesting.",
        ],
    )
    def test_disclosure_phrase_suppresses_lie_flag(self, disclosure_phrase):
        """When the AI text owns the failure, do NOT flag a lie even if a
        success verb appears nearby. Regex must look for BOTH signals."""
        from langchain_core.messages import AIMessage, HumanMessage

        content = f"I added the papers. {disclosure_phrase}"
        state = {
            "messages": [
                HumanMessage(content="add 3 papers"),
                AIMessage(content=content),
            ],
            "tool_executions": [self._ingest_te(status="ingestion_failed", count=0)],
        }
        assert _detect_ingest_success_lie(state) is None

    def test_substring_false_match_avoided(self):
        """Word boundaries: 'saddled', 'overloaded' must NOT register as
        success verbs (added/loaded). Regex uses ``\\b``."""
        from langchain_core.messages import AIMessage, HumanMessage

        state = {
            "messages": [
                HumanMessage(content="add papers"),
                AIMessage(
                    content=(
                        "The system felt overloaded and the request was "
                        "saddled with retries."
                    )
                ),
            ],
            "tool_executions": [self._ingest_te(status="ingestion_failed", count=0)],
        }
        assert _detect_ingest_success_lie(state) is None

    def test_detect_lie_across_multiple_executions(self):
        """Mixed-batch: one ingest succeeds, another fails. Lie guard
        still fires; only failing paper_ids appear in the issue text."""
        from langchain_core.messages import AIMessage, HumanMessage

        state = {
            "messages": [
                HumanMessage(content="add 6 papers"),
                AIMessage(content="I added all six papers to your project."),
            ],
            "tool_executions": [
                self._ingest_te(
                    status="ingestion_complete",
                    count=3,
                    paper_ids=["a.1", "a.2", "a.3"],
                ),
                self._ingest_te(
                    status="ingestion_failed",
                    count=0,
                    paper_ids=["b.1", "b.2", "b.3"],
                ),
            ],
        }
        issue = _detect_ingest_success_lie(state)
        assert issue is not None
        assert "b.1" in issue and "b.2" in issue and "b.3" in issue
        assert "a.1" not in issue

    def test_detect_lie_with_multimodal_content(self):
        """AIMessage.content can be a list of content blocks. The text
        parts must still be scanned for success verbs."""
        from langchain_core.messages import AIMessage, HumanMessage

        state = {
            "messages": [
                HumanMessage(content="add papers"),
                AIMessage(
                    content=[
                        {"type": "text", "text": "Status update: "},
                        {"type": "text", "text": "I added the paper."},
                    ]
                ),
            ],
            "tool_executions": [self._ingest_te(status="ingestion_failed", count=0)],
        }
        assert _detect_ingest_success_lie(state) is not None

    def test_no_lie_when_tool_executions_empty(self):
        """No ingest in history → guard returns None even if AI text
        contains 'added'."""
        from langchain_core.messages import AIMessage, HumanMessage

        state = {
            "messages": [
                HumanMessage(content="what was added last week?"),
                AIMessage(content="Two papers were added on Tuesday."),
            ],
            "tool_executions": [],
        }
        assert _detect_ingest_success_lie(state) is None

    def test_no_ai_message_returns_none(self):
        """Defensive: state with no AIMessage shouldn't crash."""
        from langchain_core.messages import HumanMessage

        state = {
            "messages": [HumanMessage(content="anything")],
            "tool_executions": [self._ingest_te(status="ingestion_failed", count=0)],
        }
        assert _detect_ingest_success_lie(state) is None

    def test_legacy_result_shape_without_status_field(self):
        """Older tool output had ``ingested_count`` but no ``status``
        field. ``_ingest_zero_count`` must still detect it."""
        legacy_te = {
            "tool_name": "ingest_arxiv_papers",
            "status": "completed",
            "result": {"ingested_count": 0, "paper_ids": ["x.1"]},
        }
        assert _ingest_zero_count(legacy_te)

    def test_result_missing_returns_false(self):
        """Execution entry with no ``result`` key must not crash."""
        te = {"tool_name": "ingest_arxiv_papers", "status": "completed"}
        assert _ingest_zero_count(te) is False

    @pytest.mark.asyncio
    async def test_gate_respects_max_rounds_even_on_ingest_lie(self):
        """At reflection_count == 2 the gate must NOT keep failing.
        Retry budget caps regardless of detector type."""
        from langchain_core.messages import AIMessage, HumanMessage

        node_fn, _ = make_reflection_gate(intent_filter={"research"})
        state = {
            "messages": [
                HumanMessage(content="add papers"),
                AIMessage(content="Done — I added one paper."),
            ],
            "intent": "research",
            "reflection_count": 2,
            "tool_executions": [self._ingest_te(status="ingestion_failed", count=0)],
        }
        with patch("src.services.agent.reflection._build_reflection_llm") as mock_build:
            updates = await node_fn(state, {"configurable": {}})
            assert mock_build.called is False

        # At max rounds the node skips the critique. With no prior verdict in
        # state there is nothing to clear, so it writes the counter alone.
        assert updates["reflection_count"] == 2
        assert "_reflection_result" not in updates


class TestStaleReflectionResultDoesNotLoop:
    """Regression: non-incrementing early returns must clear the prior verdict.

    Trace 01a00ce9 hit GraphRecursionError at superstep 145 with
    reflection_count frozen at 1: a deterministic guard set a major verdict on
    the first pass, and every later pass took the intent_filter early return,
    which neither incremented the counter nor cleared the verdict. The router
    kept reading the stale major result and routing back to llm_node forever.
    """

    @pytest.mark.asyncio
    async def test_intent_outside_filter_clears_stale_major_verdict(self):
        node_fn, route_fn = make_reflection_gate(intent_filter={"research"})
        stale = ReflectionResult(
            passed=False, issues=["fabricated draft id"], severity="major"
        )
        state = _make_state(
            intent="general", reflection_count=1, _reflection_result=stale
        )

        updates = await node_fn(state, {})

        # Counter must NOT advance on this path (no critique ran)...
        assert updates["reflection_count"] == 1
        # ...so the stale verdict must be cleared, or the router loops forever.
        # Cleared to None, not to a passing result: no evaluation happened, and
        # the SSE handlers emit a reflection frame for any non-None verdict.
        assert updates["_reflection_result"] is None
        assert route_fn({**state, **updates}) == "proceed"

    @pytest.mark.asyncio
    async def test_missing_user_message_clears_stale_major_verdict(self):
        from langchain_core.messages import AIMessage

        node_fn, route_fn = make_reflection_gate(intent_filter={"research"})
        stale = ReflectionResult(passed=False, issues=["bad"], severity="major")
        state = _make_state(
            intent="research",
            reflection_count=1,
            messages=[AIMessage(content="x" * 300)],
            _reflection_result=stale,
        )

        updates = await node_fn(state, {})

        assert updates["reflection_count"] == 1
        assert updates["_reflection_result"] is None
        assert route_fn({**state, **updates}) == "proceed"

    def test_router_would_loop_on_stale_verdict(self):
        """Guards the router contract the two tests above depend on."""
        _node_fn, route_fn = make_reflection_gate()
        stale = ReflectionResult(passed=False, issues=["x"], severity="major")
        looping_state = _make_state(reflection_count=1, _reflection_result=stale)
        assert route_fn(looping_state) == "revise"

    @pytest.mark.asyncio
    async def test_no_skip_path_leaves_a_stale_verdict_readable(self):
        """Structural guard covering every skip branch at once.

        reflection_route is a pure conditional-edge function and cannot clear
        _reflection_result itself, so a node return that omits the key hands the
        router the previous superstep's verdict. This pins the wrapper, so a
        future early return cannot reintroduce the loop by forgetting to clear.
        """
        stale = ReflectionResult(passed=False, issues=["stale"], severity="major")
        node_fn, route_fn = make_reflection_gate(intent_filter={"research"})

        # Every branch that skips the critique, each entered with a live major
        # verdict from a previous superstep.
        for kwargs in (
            {"intent": "general"},
            {"intent": "research", "reflection_count": 2},
            {"intent": "knowledge_graph"},
        ):
            state = _make_state(_reflection_result=stale, **kwargs)
            updates = await node_fn(state, {"configurable": {}})
            merged = {**state, **updates}
            assert (
                merged["_reflection_result"] is None
            ), f"{kwargs} left a stale verdict readable — router would loop"
            assert route_fn(merged) == "proceed"

    @pytest.mark.asyncio
    async def test_skip_paths_invent_no_verdict_without_a_stale_one(self):
        """The clear must not become a manufactured pass.

        Both SSE handlers in api/agent/streaming emit a reflection frame for any
        non-None verdict, so writing a passing result on a skipped turn would
        report "Reflection passed" for an evaluation that never ran.
        """
        node_fn, _route_fn = make_reflection_gate(intent_filter={"research"})

        for kwargs in (
            {"intent": "general"},
            {"intent": "research", "reflection_count": 2},
            {"intent": "knowledge_graph"},
        ):
            updates = await node_fn(_make_state(**kwargs), {"configurable": {}})
            assert (
                "_reflection_result" not in updates
            ), f"{kwargs} invented a verdict for a turn that was never evaluated"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("size", [9611, 20000])
async def test_writing_reflection_preserves_ending_and_labels_partial_views(size):
    from langchain_core.messages import AIMessage

    prefix = "Introduction\n" + "a" * (size // 2)
    ending = "\n## Conclusion\nFinal status"
    raw = (prefix + "middle evidence").ljust(size - len(ending), "b") + ending
    llm = MagicMock()
    invoke = AsyncMock(
        return_value=ReflectionResult(passed=True, issues=[], severity="none")
    )
    llm.with_structured_output.return_value.ainvoke = invoke
    with patch("src.services.agent.reflection._build_reflection_llm", return_value=llm):
        await reflect_on_response(
            AIMessage(content=raw), "Write a draft", intent="writing"
        )
    system, user = invoke.await_args.args[0]
    prompt = user["content"]
    assert "Introduction" in prompt
    assert prompt.endswith(r"\#\# Conclusion" + "\nFinal status")
    if size == 9611:
        assert "middle evidence" in prompt
        assert "omitted" not in system["content"]
    else:
        assert "middle evidence" not in prompt
        assert "omitted" in system["content"]
        assert len(prompt) < 12500


class TestCreationClaims:
    @pytest.mark.parametrize(
        "answer",
        [
            "The papers must be imported before they can be added to a project.\n\n"
            "### 4. Add them to the project",
            "The paper must be added to the project after import.",
            "The note can be saved from the editor.",
            "Open the note. Saved searches appear in the sidebar.",
            "No new draft or revised note was created in this turn.",
            "Nothing was saved to the project.",
            "The note was not created.",
            "I have not created the project.",
            "I haven't created the project.",
        ],
    )
    def test_instruction_or_disclosure_is_not_a_creation_claim(self, answer):
        state = _make_state(messages=[AIMessage(content=answer)], tool_executions=[])
        assert _detect_fabricated_tool_success(state) is None

    @pytest.mark.parametrize(
        ("answer", "result_id", "result", "failed_attempt", "flagged"),
        [
            (
                "I saved the synthesis note earlier.\n**Note ID:** note-42",
                "save",
                "success",
                False,
                False,
            ),
            ("The note was saved. Note ID: note-42", "save", "success", False, False),
            ("The note was saved. Note ID: note-43", "save", "success", False, True),
            ("The note was saved. Note ID: note-42", "save", "failed", False, True),
            ("The note was saved. Note ID: note-42", "other", "success", False, True),
            ("The note was saved. Note ID: note-42", None, None, False, True),
            ("The note was saved. Note ID: note-42", "save", "success", True, True),
            ("I just saved the note. Note ID: note-42", "save", "success", False, True),
            (
                "I've added the note to a different project. Note ID: note-42",
                "save",
                "success",
                False,
                True,
            ),
            ("I've created the project.", None, None, False, True),
            ("I've created the project.", "save", "success", False, True),
            ("I've created the project.", "save", "success", True, True),
            (
                "The note was saved. Note ID: note-42. I've created the project.",
                "save",
                "success",
                False,
                True,
            ),
            (
                "No new note was created, but I've created the project.",
                "save",
                "success",
                False,
                True,
            ),
            ("Nothing was saved. I've created the project.", None, None, False, True),
        ],
    )
    def test_creation_claim_needs_matching_evidence(
        self, answer, result_id, result, failed_attempt, flagged
    ):
        messages = [HumanMessage(content="Save the synthesis as a note.")]
        messages.append(
            AIMessage(
                content="",
                tool_calls=[{"name": "create_project_note", "args": {}, "id": "save"}],
            )
        )
        if result_id:
            messages.append(
                ToolMessage(
                    content=f'{{"status": "{result}", "note_id": "note-42"}}',
                    tool_call_id=result_id,
                )
            )
        messages.extend(
            [HumanMessage(content="Give me an update."), AIMessage(content=answer)]
        )
        state = _make_state(
            messages=messages,
            tool_executions=(
                [{"tool_name": "create_project_note", "status": "failed"}]
                if failed_attempt
                else []
            ),
        )
        assert (_detect_fabricated_tool_success(state) is not None) == flagged

    @pytest.mark.parametrize(
        "answer",
        [
            'Here is the result:\n{\n  "project_id": "fake-id",\n'
            '  "name": "NLP Research"\n}',
            "Project details:\n- project_id: abc-123\n- status: active",
            "Your note\nhas been saved.",
            "I added the paper\nto the project.",
            "I've created the project. Would you like me to add papers?",
        ],
    )
    def test_claim_spread_over_lines_or_next_to_an_offer_is_flagged(self, answer):
        state = _make_state(messages=[AIMessage(content=answer)], tool_executions=[])
        assert _detect_fabricated_tool_success(state) is not None

    @pytest.mark.parametrize(
        "answer",
        [
            "I've added a summary of the paper below. "
            "Would you like me to save it as a note?",
            "I've created an outline for you.\n\n"
            "Would you like me to save it as a draft?",
            "Open the note\nSaved searches appear in the sidebar",
            "### Note\nSaved searches appear in the sidebar.",
        ],
    )
    def test_offer_or_separate_line_is_not_a_creation_claim(self, answer):
        state = _make_state(messages=[AIMessage(content=answer)], tool_executions=[])
        assert _detect_fabricated_tool_success(state) is None

    def test_supported_first_person_note_claim_is_not_flagged_twice(self):
        messages = [
            HumanMessage(content="Save the synthesis as a note."),
            AIMessage(
                content="",
                tool_calls=[{"name": "create_project_note", "args": {}, "id": "save"}],
            ),
            ToolMessage(
                content='{"status": "success", "note_id": "note-42"}',
                tool_call_id="save",
            ),
            HumanMessage(content="Give me an update."),
            AIMessage(content="I've saved the note. Note ID: note-42"),
        ]
        state = _make_state(messages=messages, tool_executions=[])
        assert _detect_fabricated_tool_success(state) is None

    @pytest.mark.parametrize(
        "answer",
        [
            # An abbreviation or a version number does not end the sentence.
            "Added Smith et al. 2020 to the project.",
            "Added Smith et al. to the project.",
            "Added Attention Is All You Need (v2.0) to the project.",
            "Added 'BERT: Pre-training vs. fine-tuning' to the project.",
            "Added Dr. Smith's paper to the project.",
            "Added J. Smith 2020 to the project.",
            # The note is still the subject after "and" or a comma.
            "Your note is written and saved.",
            "The note has been drafted and saved to your project.",
            "Your note is ready and has been saved.",
            "Note formatted, tagged, and saved.",
            'Your note, "RAG survey", was saved.',
            "Your note (v1.2) was saved.",
            # A "no" about something else does not negate the claim.
            "No problem — your note was saved.",
            "No issues: the note was saved.",
            "No errors were hit - the note has been saved.",
            "No new note was needed because the existing note was saved.",
        ],
    )
    def test_claim_with_abbreviation_list_or_unrelated_no_is_flagged(self, answer):
        state = _make_state(messages=[AIMessage(content=answer)], tool_executions=[])
        assert _detect_fabricated_tool_success(state) is not None

    @pytest.mark.parametrize(
        "answer",
        [
            # A title or a second subject between the note and the verb.
            "The note 'Cats and Dogs' was saved.",
            "The note on RAG and agents was saved.",
            "The note 'A, B' was created.",
            "Your note and draft were created.",
            "Your note is done and it was saved.",
            # Anything may follow the verb.
            "Your note is written and saved \u2705",
            "Your note is written and saved \u2014 open it any time.",
            "Your note is written and saved (ID: abc).",
            "**Your note is written and saved**",
            "Your note, **RAG survey**, was **saved**.",
            # A "no" that belongs to another noun.
            "There were no issues when the note was saved.",
            "No errors occurred as your note was saved.",
            "No conflicts were found (the note was saved).",
            "With no errors the note was saved.",
            "No duplicates found \u2192 your note was saved.",
        ],
    )
    def test_note_claim_with_title_markup_or_other_no_is_flagged(self, answer):
        state = _make_state(messages=[AIMessage(content=answer)], tool_executions=[])
        assert _detect_fabricated_tool_success(state) is not None

    @pytest.mark.parametrize(
        "answer",
        [
            "The note is written but has not been saved.",
            "The note has not yet been saved.",
            "The note was never saved.",
            "I haven't yet created the project.",
            "No note or draft was created.",
            # "note" as a verb.
            "I created a table to note the differences.",
            "I saved this summary so you can note the gaps.",
        ],
    )
    def test_negated_claim_is_not_a_creation_claim(self, answer):
        state = _make_state(messages=[AIMessage(content=answer)], tool_executions=[])
        assert _detect_fabricated_tool_success(state) is None

    def test_supported_note_claim_does_not_hide_another_claim(self):
        messages = [
            HumanMessage(content="Save the synthesis as a note."),
            AIMessage(
                content="",
                tool_calls=[{"name": "create_project_note", "args": {}, "id": "save"}],
            ),
            ToolMessage(
                content='{"status": "success", "note_id": "note-42"}',
                tool_call_id="save",
            ),
            HumanMessage(content="Give me an update."),
            AIMessage(
                content="I saved the note and created the project. Note ID: note-42"
            ),
        ]
        state = _make_state(messages=messages, tool_executions=[])
        assert _detect_fabricated_tool_success(state) is not None

    def test_earlier_note_id_does_not_support_a_second_note(self):
        messages = [
            HumanMessage(content="Save the synthesis as a note."),
            AIMessage(
                content="",
                tool_calls=[{"name": "create_project_note", "args": {}, "id": "save"}],
            ),
            ToolMessage(
                content='{"status": "success", "note_id": "note-42"}',
                tool_call_id="save",
            ),
            HumanMessage(content="Save a second note."),
            AIMessage(
                content="The second note was created as requested.\nNote ID: note-42"
            ),
        ]
        state = _make_state(messages=messages, tool_executions=[])
        assert _detect_fabricated_tool_success(state) is not None

    def test_long_wrapped_answer_is_split_in_linear_time(self):
        import statistics
        import time

        def seconds(lines: int) -> float:
            answer = "\n".join(["wrapped line without an end"] * lines)
            state = _make_state(
                messages=[AIMessage(content=answer)], tool_executions=[]
            )
            started = time.perf_counter()
            assert _detect_fabricated_tool_success(state) is None
            return time.perf_counter() - started

        # Four times the lines costs about 4x when linear and 16x when each
        # line is joined to a growing string. Sizes are interleaved so a slow
        # moment on the machine hits both.
        small, large = [], []
        for _ in range(5):
            small.append(seconds(4000))
            large.append(seconds(16000))
        assert statistics.median(large) / statistics.median(small) < 9
