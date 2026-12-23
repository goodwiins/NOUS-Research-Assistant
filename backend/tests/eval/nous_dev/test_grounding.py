"""Offline checks for the paper-reader handoff. No model dependencies."""

import json
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

from grounding import handoff, search_payload, search_sources


class GroundingTests(unittest.TestCase):
    def test_keep_original_excerpt_versions_and_search_provenance(self) -> None:
        paper = {
            "id": "2210.12345v1",
            "title": "A proposed method",
            "abstract": "A well-known limitation is the",
            "published": "2022-10-01T03:00:00Z",
        }
        later = dict(paper, id="2210.12345v2", abstract="A later finding.")
        calls = [
            dict(
                args={"query": "first"},
                data={"papers": [paper, dict(paper, id="other", abstract=" ")]},
            ),
            dict(args={"query": "second"}, data={"papers": [paper, later, paper]}),
            dict(
                args={"query": "failed"}, data={"error": "timeout", "papers": [paper]}
            ),
            dict(args={"query": "unfinished"}),
        ]
        calls.append(dict(args={"query": "empty"}, data={"papers": []}))
        attempts = search_payload(calls)["searches"]
        self.assertEqual(
            [a["error"] for a in attempts],
            [None, None, "timeout", "No search response", None],
        )
        self.assertEqual(attempts[-1], dict(query="empty", count=0, error=None))
        records = search_sources(calls)
        self.assertEqual([r["source"] for r in records], [paper["id"], later["id"]])
        self.assertEqual(records[0]["title"], paper["title"])
        self.assertEqual(records[0]["queries"], ["first", "second"])
        self.assertEqual(records[0]["date"], "2022-10-01")
        self.assertEqual(records[0]["abstract"], paper["abstract"])
        self.assertEqual(records[1]["abstract"], later["abstract"])

    def test_parent_uses_record_instead_of_unverified_summary(self) -> None:
        request = SimpleNamespace(
            tool_calls=[
                dict(name="task", id="read", args={"subagent_type": "paper-reader"})
            ]
        )
        record = {
            "source": "2210.12345v1",
            "abstract": "The experiment was designed to",
        }
        original = SimpleNamespace(
            tool_call_id="read", status="success", content="Accuracy improved 90%."
        )

        def copy_result(*, update: dict[str, str]) -> Any:
            return SimpleNamespace(**{**vars(original), **update})

        original.model_copy = copy_result
        human = SimpleNamespace(type="human")
        previous = SimpleNamespace(type="ai", content="Previous response")
        turn = [human, request, original]
        history = [*turn, previous, *turn]
        payload = {"retrieved_papers": [record]}
        result = handoff(history, lambda: payload)
        self.assertIs(result[2], original)
        self.assertNotEqual(result[-1].content, original.content)
        for extra in ([human], [request], [original]):
            with self.assertRaises(ValueError):
                handoff([*turn, *extra], lambda: payload)
        self.assertEqual(json.loads(result[-1].content), {"retrieved_papers": [record]})
        self.assertEqual(result[-1].tool_call_id, "read")
        self.assertEqual(original.content, "Accuracy improved 90%.")
        self.assertEqual(
            json.loads(handoff(turn, lambda: {"retrieved_papers": []})[-1].content),
            {"retrieved_papers": []},
        )

    def test_do_not_mask_errors_or_edit_unrelated_results(self) -> None:
        request = SimpleNamespace(
            tool_calls=[
                dict(name="task", id="read", args={"subagent_type": "paper-reader"})
            ]
        )
        failed = SimpleNamespace(tool_call_id="read", status="error")
        other = SimpleNamespace(tool_call_id="other", status="success")
        source = Mock()
        messages = [request, failed, other]
        self.assertEqual(handoff(messages, source), messages)
        stale = SimpleNamespace(tool_call_id="read", status="success")
        unrelated = SimpleNamespace(
            tool_calls=[
                dict(name="task", id="other", args={"subagent_type": "other-reader"})
            ]
        )
        history = [
            request,
            stale,
            SimpleNamespace(type="ai", content="Answered"),
            SimpleNamespace(type="human"),
            unrelated,
            other,
        ]
        self.assertEqual(handoff(history, source), history)
        source.assert_not_called()
