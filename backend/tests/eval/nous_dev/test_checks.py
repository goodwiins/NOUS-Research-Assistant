"""Standalone checks. Run with python -m unittest discover -s backend/tests/eval/nous_dev."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import calibration
import checks
import evaluate


class EvaluatorTests(unittest.TestCase):
    def test_calibration(self) -> None:
        cases = evaluate.calibrate()
        self.assertEqual(len(cases), 100)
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

    def test_unfinished_turn_never_passes(self) -> None:
        run = {"outputs": {"messages": [calibration.message("human", "Hello")]}}
        for name in ("plan_steps", "no_loop", "ends_with_answer"):
            with self.subTest(metric=name):
                self.assertEqual(getattr(checks, name)(run), {"value": "incomplete"})

    def test_plan_counts_steps_after_a_skipped_one(self) -> None:
        m = calibration.message
        tools = ["do_kb_retrieve", "create_project_note"]
        run = {
            "outputs": {
                "plan": [{"tool": t} for t in ["search_arxiv", *tools]],
                "messages": [
                    m("human", "Go"),
                    m("ai", tool_calls=[dict(id=t, name=t, args={}) for t in tools]),
                    m("ai", "Done"),
                ],
            }
        }
        self.assertEqual(checks.plan_steps(run)["score"], 0.667)

    def test_no_plan_is_not_a_pass(self) -> None:
        run = calibration.graph("Hello", "Hi")
        self.assertEqual(checks.plan_steps(run), {"value": "not_applicable"})

    def test_coverage_separates_missing_judges_from_pauses(self) -> None:
        run = calibration.graph("Hello", "Hello")
        run.update(run_id="example", feedback_stats={})
        with contextlib.redirect_stdout(io.StringIO()) as log:
            self.assertEqual(evaluate.coverage([run], [], True), ["example"])
            self.assertIn("partial_completed", log.getvalue())
            run["outputs"]["messages"].pop()
            self.assertFalse(evaluate.coverage([run], [], True))
            self.assertIn("partial_incomplete", log.getvalue())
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


class ResearchTests(unittest.TestCase):
    def test_delegation_result_must_match_and_precede_final_answer(self) -> None:
        m = calibration.message
        run = calibration.graph("Compare these two sources.", "Summary.")
        messages = run["outputs"]["messages"]
        messages.insert(
            1,
            m(
                "ai",
                tool_calls=[
                    {
                        "id": "child",
                        "name": "task",
                        "args": {"description": "Read the second source."},
                    }
                ],
            ),
        )
        self.assertEqual(evaluate.research_verdict(run), "failed")
        messages.insert(2, m("tool", "Review", tool_call_id="other"))
        self.assertEqual(evaluate.research_verdict(run), "failed")
        messages[2]["tool_call_id"] = "child"
        self.assertEqual(evaluate.research_verdict(run), "delegation_returned")
        messages[2]["content"] = " "
        self.assertEqual(evaluate.research_verdict(run), "failed")
        messages[2]["content"] = "Review"
        messages[2]["status"] = "error"
        self.assertEqual(evaluate.research_verdict(run), "failed")
        messages.pop()
        self.assertEqual(evaluate.research_verdict(run), "incomplete")

    def test_interrupt_is_separate_from_transport_error(self) -> None:
        self.assertEqual(
            evaluate.research_verdict({"error": '"GraphInterrupt((Interrupt('}),
            "paused",
        )
        self.assertEqual(
            evaluate.research_verdict({"error": "network failure"}), "run_error"
        )

    def test_pauses_and_synthetic_runs_cannot_certify_completion(self) -> None:
        run = calibration.graph("Read this.", "Summary.")
        run["tags"] = ["synthetic:eval-check"]
        with patch.object(
            evaluate, "langsmith", return_value=[run, {"error": "GraphInterrupt()"}]
        ):
            with self.assertRaisesRegex(RuntimeError, "No completed research"):
                evaluate.research("1h")


class FakeWorkspace:
    """In-memory rules and evaluators. Records every write."""

    def __init__(self, stale: str) -> None:
        self.writes: list[tuple[str, str]] = []
        self.rules = []
        self.code = {}
        for metric, title in evaluate.NAMES.items():
            code = evaluate.bundle(metric)
            self.code[metric] = "def perform_eval(run):\n    return {'score': 1}"
            if metric != stale:
                self.code[metric] = code
            luna = metric == "luna_contract"
            self.rules.append(
                dict(
                    id="rule-" + metric,
                    evaluator_id=metric,
                    display_name=title,
                    is_enabled=True,
                    is_tracing_disabled=metric != stale,
                    sampling_rate=1.0,
                    session_id=evaluate.SESSION,
                    filter=evaluate.LUNA if luna else evaluate.GRAPH_UI,
                    trace_filter=evaluate.PARENT if luna else None,
                    extend_evaluator_trace_retention=False,
                )
            )

    def __call__(self, *args: str, body: Any = None, method: str = "POST") -> Any:
        path = args[1]
        if body is not None:
            self.writes.append((method, path))
            self.code[path.rsplit("/", 1)[1]] = body["code_evaluator"]["code"]
            return {}
        if path.startswith("platform/evaluators/"):
            code = self.code[path.rsplit("/", 1)[1]]
            return {"code_evaluator": {"code": code, "language": "python"}}
        return [dict(r) for r in self.rules]


class UpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.live = FakeWorkspace(stale="plan_steps")
        self.backup = Path(tempfile.mkdtemp()) / "before.json"
        self.log = io.StringIO()
        for context in (
            patch.object(evaluate, "langsmith", self.live),
            contextlib.redirect_stdout(self.log),
        ):
            context.__enter__()
            self.addCleanup(context.__exit__, None, None, None)

    def test_preview_shows_the_change_and_writes_nothing(self) -> None:
        evaluate.update_checks(evaluate.current_code())
        self.assertEqual(self.live.writes, [])
        self.assertIn("NOUS Plan Adherence", self.log.getvalue())
        self.assertNotIn("NOUS No Tool Loop", self.log.getvalue())

    def test_apply_changes_only_stale_code_and_can_be_undone(self) -> None:
        before = dict(self.live.code)
        rules = [dict(r) for r in self.live.rules]
        evaluate.update_checks(evaluate.current_code(), self.backup)
        write = ("PATCH", "platform/evaluators/plan_steps")
        self.assertEqual(self.live.writes, [write])
        self.assertEqual(self.live.rules, rules)
        evaluate.verify_checks()
        undo = json.loads(self.backup.read_text())
        evaluate.update_checks(undo, self.backup.with_name("undo.json"))
        self.assertEqual(
            evaluate.sandbox_source(self.live.code["plan_steps"]),
            evaluate.sandbox_source(before["plan_steps"]),
        )

    def test_existing_backup_stops_the_update(self) -> None:
        self.backup.write_text("{}")
        with self.assertRaises(FileExistsError):
            evaluate.update_checks(evaluate.current_code(), self.backup)
        self.assertEqual(self.live.writes, [])

    def test_missing_or_rescoped_rule_stops_before_any_write(self) -> None:
        for change in ({"filter": "eq(is_root, true)"}, {"display_name": "Renamed"}):
            with self.subTest(change=change):
                original = dict(self.live.rules[-1])
                self.live.rules[-1].update(change)
                with self.assertRaises(RuntimeError):
                    evaluate.update_checks(evaluate.current_code(), self.backup)
                self.live.rules[-1] = original
        self.assertEqual(self.live.writes, [])
        self.assertFalse(self.backup.exists())

    def test_rule_changed_during_update_is_reported(self) -> None:
        def write_and_disable(*args: str, **kwargs: Any) -> Any:
            if kwargs.get("body") is not None:
                self.live.rules[0]["is_enabled"] = False
            return self.live(*args, **kwargs)

        with patch.object(evaluate, "langsmith", write_and_disable):
            with self.assertRaisesRegex(RuntimeError, "changed"):
                evaluate.update_checks(evaluate.current_code(), self.backup)


class ReuseTests(unittest.TestCase):
    def test_new_dataset_reuses_the_same_evaluator(self) -> None:
        code = "def perform_eval(run):\n    return {'score': 1}"
        rules: list[dict[str, Any]] = []

        def api(*args: str, body: Any = None, method: str = "POST") -> Any:
            if args == ("evaluators", "list"):
                return [{"id": "shared", "name": "Agreement"}]
            if body is not None:
                rules.append(dict(body, id="new"))
                return {}
            if args[1].startswith("platform/evaluators/"):
                return {"code_evaluator": {"code": code}}
            return rules

        with (
            patch.object(evaluate, "langsmith", api),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            evaluate.upload_check("Agreement", code, dataset="v2")
            self.assertEqual(rules[0]["evaluator_id"], "shared")
            self.assertNotIn("code_evaluators", rules[0])
            rules.clear()
            other = code.replace("1", "0")
            with self.assertRaises(ValueError):
                evaluate.upload_check("Agreement", other, dataset="v2")
            with self.assertRaises(ValueError):
                evaluate.upload_check("Agreement", code)
        self.assertEqual(rules, [])
