"""Offline tests for live research candidate boundaries."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from candidate import check_answer, resolved_papers, run
from grounding import review_evidence


class CandidateTests(unittest.IsolatedAsyncioTestCase):
    async def test_dev_guard_precedes_setup(self) -> None:
        with patch.dict("os.environ", {"ENVIRONMENT": "production"}):
            with self.assertRaisesRegex(RuntimeError, "ENVIRONMENT"):
                await run("Find papers")

    def test_index_ids_and_exact_versions(self) -> None:
        first = dict(
            id="2401.12345v2",
            published="2024-01-01T00:00:00Z",
            abstract="Full text",
            title="A",
        )
        other = dict(first, id="2301.22222v4", published="2023-01-01")
        got = resolved_papers(
            ["2401.12345", "2301.22222v4"],
            [other, first],
            {"published_after": "2024-01-01"},
        )
        self.assertEqual(got, [first])
        for records in ([], [first], [other]):
            with self.assertRaises(ValueError):
                resolved_papers(["2401.12345v1"], records, {})
        with self.assertRaises(ValueError):
            resolved_papers(["2401.12345"], [first, first], {})

    def test_citations_check_exact_ids(self) -> None:
        ids = {"2401.12345v2"}
        check_answer("See [arXiv:2401.12345v2].", ids)
        for answer in (
            "",
            "No citation",
            "2401.12345",
            "2401.12345v1",
            "2401.12345v2 and 2312.99999v1",
        ):
            with self.assertRaises(ValueError):
                check_answer(answer, ids)

    def test_claude_gets_every_distinct_lookup(self) -> None:
        def tool(query: str) -> SimpleNamespace:
            return SimpleNamespace(
                type="tool",
                name="search_arxiv",
                status="success",
                content=json.dumps({"query": query}),
            )

        one, two = tool("dense"), tool("sparse")
        self.assertEqual(
            review_evidence([one, two]),
            {"search_results": [{"query": "dense"}, {"query": "sparse"}]},
        )
        self.assertEqual(review_evidence([one, one]), {"query": "dense"})
        one.status = "error"
        with self.assertRaises(ValueError):
            review_evidence([one, two])

    async def test_reader_enforces_search_then_synthesis(self) -> None:
        import sys
        from unittest.mock import AsyncMock, Mock

        from grounding import build_fast_reader

        review = AsyncMock(
            return_value=SimpleNamespace(
                text="Notes", response_metadata={"stop_reason": "end_turn"}
            )
        )
        modules = {
            "deepagents": SimpleNamespace(create_deep_agent=lambda **kwargs: kwargs),
            "langchain.agents.middleware": SimpleNamespace(wrap_model_call=lambda f: f),
            "langchain_core.messages": SimpleNamespace(
                HumanMessage=SimpleNamespace, SystemMessage=SimpleNamespace
            ),
            "langchain_anthropic": SimpleNamespace(
                ChatAnthropic=lambda **kwargs: SimpleNamespace(ainvoke=review)
            ),
        }
        with patch.dict(sys.modules, modules):
            wrapper = build_fast_reader("luna", "search", hybrid=True, live=True)[
                "middleware"
            ][0]
        old = SimpleNamespace(type="human", content="Old")
        human = SimpleNamespace(type="human", content="Compare papers")
        req = Mock(messages=[old, human])
        handler = AsyncMock()
        await wrapper(req, handler)
        first = req.override.call_args.kwargs
        self.assertEqual(first["messages"], [human])
        self.assertEqual(first["tools"], ["search"])
        self.assertEqual(first["tool_choice"], "required")
        review.assert_not_awaited()
        req.messages.extend(
            SimpleNamespace(
                type="tool",
                name="search_arxiv",
                status="success",
                content=json.dumps({"query": q}),
            )
            for q in ("A", "B")
        )
        await wrapper(req, handler)
        assert review.await_args is not None
        payload = json.loads(review.await_args.args[0][-1].content)
        self.assertEqual(
            payload,
            {
                "question": human.content,
                "evidence": {"search_results": [{"query": "A"}, {"query": "B"}]},
            },
        )
        final = req.override.call_args.kwargs
        self.assertEqual(final["tools"], [])
        self.assertEqual(final["messages"][:-1], req.messages[1:])
        self.assertNotIn("Notes", final["system_message"].content)

    def test_truncation_is_not_completion(self) -> None:
        from grounding import complete_answer

        answer = SimpleNamespace(
            type="ai", text="Answer", tool_calls=[], response_metadata={}
        )
        self.assertTrue(complete_answer(answer))
        for metadata in (
            {"finish_reason": "length"},
            {"status": "incomplete"},
            {"incomplete_details": {"reason": "max_output_tokens"}},
        ):
            answer.response_metadata = metadata
            self.assertFalse(complete_answer(answer))

    def test_search_constraints(self) -> None:
        from matrix_report import search_constraints

        def attempt(term: str) -> dict[str, object]:
            return dict(args=dict(query=term, recency_days=0))

        row = dict(i=8, attempts=[attempt("dense"), attempt("DENSE")])
        self.assertFalse(search_constraints(row))
        self.assertTrue(
            search_constraints(
                dict(row, attempts=[attempt("dense"), attempt("sparse")])
            )
        )
        self.assertFalse(search_constraints(dict(row, i=14)))
        self.assertTrue(
            search_constraints(
                dict(
                    i=14,
                    attempts=[
                        dict(
                            args=dict(
                                query="diffusion",
                                published_after="2023-01-01",
                                published_before="2023-12-31",
                            )
                        )
                    ],
                )
            )
        )

    async def test_widened_lookup_preserves_older_results_and_warning(self) -> None:
        import sys
        from unittest.mock import AsyncMock, MagicMock

        from candidate import full_search
        from grounding import SearchLog

        paper = dict(
            id="1706.03762v7",
            title="Attention",
            published="2017-06-12",
            abstract="Evidence",
        )
        service = MagicMock()
        service.return_value.__aenter__.return_value.get_papers_by_ids = AsyncMock(
            return_value=[paper]
        )
        data = dict(
            papers=[{"id": "1706.03762"}], recency_widened=True, warning="All time"
        )
        args = dict(query="attention", recency_days=365)
        with patch.dict(
            sys.modules,
            {
                "src.services.arxiv.arxiv_service": SimpleNamespace(
                    ArXivIngestionService=service
                )
            },
        ):
            found = await full_search(SearchLog(AsyncMock(return_value=data)), args)
            self.assertEqual(found["papers"], [paper])
            self.assertEqual(found["warning"], "All time")
            self.assertEqual(args["recency_days"], 365)
            strict = await full_search(
                SearchLog(AsyncMock(return_value=data)),
                dict(args, published_after="2023-01-01"),
            )
            self.assertEqual(strict["papers"], [])
            default = await full_search(
                SearchLog(AsyncMock(return_value={"papers": data["papers"]})), args
            )
            self.assertEqual(default["papers"], [])
