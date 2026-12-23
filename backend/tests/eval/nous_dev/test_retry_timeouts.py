import unittest
from unittest.mock import patch
from uuid import uuid4

import retry_timeouts as rt


class RetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rule: rt.Record = dict(
            session_id=rt.SESSION,
            display_name="NOUS Tool Call Validity",
            is_enabled=True,
            id=str(uuid4()),
            evaluator_id=str(uuid4()),
            filter=rt.GRAPH,
            code_evaluators=[{"language": "python"}],
        )
        self.entry: rt.Record = dict(
            id=str(uuid4()),
            run_id=str(uuid4()),
            session_id=rt.SESSION,
            trace_id=str(uuid4()),
            created_at="2026-12-23T17:36:00",
            start_time="2026-12-23T17:35:05.92011",
            key="nous tool call validity",
            feedback_source={
                "type": "auto_eval",
                "metadata": {"rule_id": self.rule["id"]},
            },
            extra={"error": True},
            comment=rt.TIMEOUT,
        )

    def test_scope_and_guardrails(self) -> None:
        request = rt.scope(self.rule, [self.entry])
        self.assertTrue(request["transient"])
        self.assertEqual(request["backfill_from"], "2026-12-23T17:35:04.920110+00:00")
        self.assertIn(self.entry["run_id"], request["filter"])
        for change in (
            dict(score=0),
            dict(value="pending"),
            dict(session_id="other"),
            dict(feedback_source={"type": "api"}),
            dict(comment="another error"),
        ):
            with self.assertRaises(ValueError):
                rt.scope(self.rule, [dict(self.entry, **change)])
        with self.assertRaises(ValueError):
            rt.scope(dict(self.rule, filter="changed"), [self.entry])

    def test_retry_failure_and_changed_feedback_are_never_written(self) -> None:
        new = dict(
            self.entry,
            id=str(uuid4()),
            key=self.entry["key"] + " retry",
            feedback_source={"type": "auto_eval", "metadata": {"rule_id": "job"}},
        )
        with patch.object(rt, "langsmith") as api:
            for records in ([self.entry, new], [dict(self.entry, score=1), new]):
                with (
                    patch.object(rt, "feedback", return_value=records),
                    self.assertRaises(RuntimeError),
                ):
                    rt.reconcile(self.entry, self.rule, "job")
            api.assert_not_called()

    def test_zero_is_a_valid_recovered_score_and_not_retried(self) -> None:
        new = dict(
            self.entry,
            id=str(uuid4()),
            key=self.entry["key"] + " retry",
            score=0,
            extra={"error": False},
            feedback_source={"type": "auto_eval", "metadata": {"rule_id": "job"}},
        )
        stored: rt.Record = {}

        def fake(*args: str, body: rt.Record | None = None) -> rt.Record:
            if body:
                stored.update(body)
            return stored

        with (
            patch.object(rt, "langsmith", side_effect=fake),
            patch.object(rt, "feedback", return_value=[self.entry, new]),
        ):
            self.assertTrue(rt.reconcile(self.entry, self.rule, "job"))
        self.assertEqual(stored["id"], self.entry["id"])
        self.assertEqual(stored["score"], 0)
        self.assertEqual(stored["extra"]["retry_feedback_id"], new["id"])
        self.assertFalse(rt.timeout(stored, self.rule))
