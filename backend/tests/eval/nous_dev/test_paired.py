"""Check frozen replay, evidence parity and middleware without calling a provider."""

import json
import sys
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from grounding import SearchLog, build_reader, search_payload
from paired import FrozenSearch
from paired_audit import pairs
from paired_judge import history
from paired_report import FIELDS, tally
from research_cases import cases


def fixture(i: int) -> dict[str, Any]:
    papers = [
        dict(
            id=f"2401.0000{n}v1",
            title=f"Paper {n}",
            abstract=f"Evidence {n}",
            published="2024-01-01",
        )
        for n in (1, 2)
    ]
    return dict(
        i=i,
        question=cases[i][3],
        calls=[dict(args=dict(query="test"), data=dict(papers=papers))],
    )


class PairTests(unittest.TestCase):
    def test_duplicate_missing_or_unmatched_rows(self) -> None:
        bank = [fixture(i) for i in range(20)]
        rows = [
            dict(r, arm=agent, build="a", id=f"{agent}-{r['i']}")
            for r in bank
            for agent in ("nous", "deep")
        ]
        self.assertEqual(len(pairs(rows, bank)), 20)
        for bad in (
            rows[:-1],
            rows + [rows[0]],
            rows[:-1] + [rows[0]],
            rows[:-1] + [dict(rows[-1], calls=[])],
            rows[:-1] + [dict(rows[-1], build="b")],
        ):
            with self.assertRaises(ValueError):
                pairs(bad, bank)

    def test_blind_judge_receives_actual_calls_and_same_payload(self) -> None:
        row = dict(
            fixture(0),
            arm="hidden-name",
            answer="answer",
            attempts=[dict(args=dict(query="topic"))],
        )
        messages = json.loads(history(row))
        self.assertEqual(json.loads(messages[2]["content"]), FrozenSearch(row).payload)
        self.assertEqual(messages[1]["tool_calls"][0]["args"], {"query": "topic"})
        self.assertNotIn("hidden-name", history(row))

    def test_grades_require_two_complete_passes(self) -> None:
        rows = [{"id": "a"}]
        ratings = [
            dict(
                id="a",
                judge=n,
                repeat=k,
                reason="Valid",
                scores=dict.fromkeys(fields, "pass"),
            )
            for n, fields in enumerate(FIELDS)
            for k in (1, 2)
        ]
        self.assertEqual(len(tally(rows, ratings)), 2)
        for bad in (
            ratings[1:],
            ratings + [ratings[0]],
            ratings[1:] + [dict(ratings[0], reason="")],
        ):
            with self.assertRaises(ValueError):
                tally(rows, bad)

    def test_log_cache_hits_and_denied_attempts(self) -> None:
        search = FrozenSearch(fixture(0))
        with self.assertRaises(ValueError):
            search.evidence()
        expected = search.lookup(dict(query="test"))
        for _ in range(3):
            self.assertEqual(search.lookup(dict(query='ti:"Paper 1"')), expected)
        self.assertEqual(search.evidence(), expected)
        self.assertIn("error", search.lookup(dict(query="one more")))
        self.assertEqual(len(search.attempts), 5)
        self.assertEqual(
            search.evidence()["searches"][-1]["error"], "Search budget exhausted"
        )
        self.assertEqual(
            [r["cached"] for r in search.attempts[:4]], [False, True, True, True]
        )


class MiddlewareTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_cache_respects_filters_and_logs_denials(self) -> None:
        execute = AsyncMock(return_value=fixture(0)["calls"][0]["data"])
        log = SearchLog(execute)
        await log.lookup({"query": "test"})
        cached = await log.lookup({"query": 'ti:"Paper 1"'})
        self.assertEqual([p["title"] for p in cached["papers"]], ["Paper 1"])
        self.assertEqual(execute.await_count, 1)
        await log.lookup({"query": 'ti:"Paper 1"', "published_after": "2025-01-01"})
        self.assertEqual(execute.await_count, 2)
        execute.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            await log.lookup({"query": "another"})
        await log.lookup({"query": "denied"})
        self.assertEqual(execute.await_count, 3)
        self.assertEqual(
            [a["error"] for a in search_payload(log.calls)["searches"]][-2:],
            ["TimeoutError", "Search budget exhausted"],
        )

    async def test_registered_wrapper_replaces_only_parent_input(self) -> None:
        modules = {
            "deepagents": SimpleNamespace(create_deep_agent=lambda **kwargs: kwargs),
            "langchain.agents.middleware": SimpleNamespace(wrap_model_call=lambda f: f),
        }
        with patch.dict(sys.modules, modules):
            config = build_reader(
                "model",
                "tool",
                lambda: {"retrieved_papers": [{"abstract": "Original"}]},
            )
        request = Mock()
        task = SimpleNamespace(
            type="ai",
            tool_calls=[
                dict(name="task", id="1", args=dict(subagent_type="paper-reader"))
            ],
        )
        summary = SimpleNamespace(
            type="tool", tool_call_id="1", status="success", content="Wrong"
        )
        summary.model_copy = lambda update: SimpleNamespace(**update)
        request.messages = [SimpleNamespace(type="human"), task, summary]
        handler = AsyncMock()
        await config["middleware"][0](request, handler)
        handler.assert_awaited_once_with(request.override.return_value)
        actual = request.override.call_args.kwargs["messages"][-1].content
        self.assertEqual(
            json.loads(actual), {"retrieved_papers": [{"abstract": "Original"}]}
        )
        self.assertEqual(summary.content, "Wrong")
