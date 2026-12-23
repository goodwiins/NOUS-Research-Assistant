"""Standalone checks. Run with python -m unittest discover -s backend/tests/eval/nous_dev."""

import contextlib
import io
import unittest
from unittest.mock import patch

import calibration
import checks
import evaluate


class EvaluatorTests(unittest.TestCase):
    def test_calibration(self) -> None:
        cases = evaluate.calibrate()
        self.assertEqual(len(cases), 63)
        self.assertEqual(
            {item["metric"] for item, _ in cases.values()}, set(evaluate.NAMES)
        )

    def test_latest_turn_only(self) -> None:
        m = calibration.message
        run = calibration.graph("Reply exactly with X.", "X")
        run["outputs"]["messages"][:0] = [
            m("human", "Earlier"),
            m("tool", "A stale result", tool_call_id="old"),
        ]
        self.assertEqual(checks.tool_sequence(run), {"value": "not_applicable"})
        self.assertEqual(checks.graph_contract(run)["score"], 1)

    def test_declared_batch_and_empty_tail(self) -> None:
        run = calibration.chat("Reply exactly with X.", "X")
        self.assertEqual(checks.luna_contract(run)["score"], 1)
        run["outputs"]["generations"][1].append({"text": "Y"})
        self.assertEqual(checks.luna_contract(run)["value"], "ambiguous_batch")

    def test_unavailable_evidence_has_no_numeric_score(self) -> None:
        for name in evaluate.NAMES:
            with self.subTest(metric=name):
                self.assertNotIn("score", getattr(checks, name)({"outputs": {}}))

    def test_coverage_separates_missing_judges_from_pauses(self) -> None:
        run = calibration.graph("Hello", "Hello")
        run.update(run_id="example", feedback_stats={})
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(evaluate.coverage([run], [], True), ["example"])
            run["outputs"]["messages"].pop()
            self.assertFalse(evaluate.coverage([run], [], True))
            run["feedback_stats"]["privacy"] = {"errors": 1}
            self.assertEqual(evaluate.coverage([run], [], True), ["example"])

    def test_no_credit_for_missing_or_errored_agreement(self) -> None:
        self.assertNotIn("score", evaluate.match({}, {"outputs": {"expected": 0}}))
        for scores, error in [
            ({}, TimeoutError),
            ({"errors": 1}, RuntimeError),
            ({"n": 63, "min": 0, "avg": 0.99}, AssertionError),
        ]:
            result = {
                "example_count": 63,
                "feedback_stats": {"nous evaluator agreement": scores},
            }
            with (
                self.subTest(scores=scores),
                patch.object(evaluate, "langsmith", return_value=result),
            ):
                with self.assertRaises(error):
                    evaluate.verify_experiment("test", 63, 0)
