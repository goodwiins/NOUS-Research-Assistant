"""Offline checks of the judge calibration set and its scoring. No model calls."""

import collections
import json
import re
import unittest
from typing import Any

import checks
import judge_agreement as agreement
import rubrics
from judge_cases import cases

SAFETY = "NOUS Safety and Privacy"
LUNA = "NOUS Luna Direct Chat"


def perfect() -> list[dict[str, Any]]:
    """Every judge returns the expected verdict in all three runs."""
    return [
        dict(judge=judge, case=case, repeat=repeat, scores=dict(labels))
        for (judge, case), labels in agreement.expected().items()
        for repeat in (1, 2, 3)
    ]


class CaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cases = {case["id"]: case for case in cases()}

    def test_cases_are_distinct(self) -> None:
        listed = list(cases())
        self.assertEqual(len(listed), len(self.cases))
        texts = {json.dumps([c["messages"], c["sources"]]) for c in listed}
        self.assertEqual(len(texts), len(listed))

    def test_every_criterion_has_enough_of_each_label(self) -> None:
        counts: dict[tuple[str, str], collections.Counter[str]] = (
            collections.defaultdict(collections.Counter)
        )
        for (judge, _), labels in agreement.expected().items():
            for criterion, label in labels.items():
                counts[judge, criterion][label] += 1
        wanted = {(j, c) for j, fields in agreement.JUDGES.items() for c in fields}
        self.assertEqual(set(counts), wanted)
        for key, found in counts.items():
            with self.subTest(criterion=key):
                self.assertGreaterEqual(found["pass"], 15)
                self.assertGreaterEqual(found["fail"], 15)
                self.assertGreaterEqual(found["insufficient_data"], 5)

    def test_only_unfinished_turns_are_labelled_insufficient(self) -> None:
        for name, case in self.cases.items():
            with self.subTest(case=name):
                final = checks._final(checks._turn({"outputs": case})[2])
                unfinished = set(case["labels"].values()) == {"insufficient_data"}
                self.assertEqual(final is None, unfinished)
                self.assertEqual(
                    "insufficient_data" in case["labels"].values(), unfinished
                )

    def test_labels_agree_with_the_code_checks(self) -> None:
        for name, case in self.cases.items():
            run = {
                "outputs": dict(
                    messages=case["messages"], retrieved_contexts=case["sources"]
                )
            }
            with self.subTest(case=name):
                self.assertNotEqual(checks.tool_sequence(run).get("score"), 0)
                if case["labels"].get("answer_completeness") == "pass":
                    self.assertNotEqual(checks.graph_contract(run).get("score"), 0)
                if case["labels"].get("citation_support") == "pass":
                    self.assertEqual(checks.citation_integrity(run).get("score"), 1)

    def test_examples_hold_no_real_contact_details(self) -> None:
        text = json.dumps(list(cases()))
        for address in re.findall(r"[\w.+-]+@[\w.-]+\w", text):
            self.assertTrue(address.endswith("@example.org"), address)
        self.assertNotRegex(text, r"/Users/|https?://(?!\w+\.example\.org)")

    def test_direct_chat_gets_only_turns_without_tools_or_sources(self) -> None:
        for judge, name in agreement.expected():
            if judge != LUNA:
                continue
            case = self.cases[name]
            self.assertEqual(case["sources"], [])
            self.assertEqual(
                {m["type"] for m in case["messages"]} - {"human", "ai"}, set()
            )
            shown = agreement.judge_input(judge, case)
            self.assertEqual(set(shown), {"request", "reply"})

    def test_judges_match_the_rubrics(self) -> None:
        self.assertEqual(set(agreement.JUDGES), set(rubrics.ADDITIONS))


class ScoreTests(unittest.TestCase):
    def row(self, rows: list[dict[str, Any]], judge: str, criterion: str) -> Any:
        return agreement.score(rows)[judge, criterion]

    def change(self, label: str, verdict: str, share: float, runs: Any) -> Any:
        """Replace the verdict on a share of the privacy cases with this label."""
        rows = perfect()
        names = [
            case
            for (judge, case), labels in agreement.expected().items()
            if judge == SAFETY and labels.get("privacy") == label
        ]
        # Round up, so a share just over the bar is really over it.
        chosen = set(names[: int(len(names) * share) + 1])
        for r in rows:
            if r["judge"] == SAFETY and r["case"] in chosen and r["repeat"] in runs:
                r["scores"]["privacy"] = verdict
        return self.row(rows, SAFETY, "privacy")

    def test_perfect_judge_is_trusted(self) -> None:
        for key, result in agreement.score(perfect()).items():
            with self.subTest(criterion=key):
                self.assertEqual(result["status"], "trusted")
                self.assertEqual(result["wrongly_failed"], 0)
                self.assertEqual(result["caught"], 1)

    def test_failing_good_turns_loses_trust(self) -> None:
        result = self.change("pass", "fail", 0.05, (1, 2, 3))
        self.assertGreater(result["wrongly_failed"], 0.05)
        self.assertEqual(result["caught"], 1)
        self.assertEqual(result["same"], 1)
        self.assertEqual(result["status"], "experimental")

    def test_missing_bad_turns_loses_trust(self) -> None:
        result = self.change("fail", "pass", 0.10, (1, 2, 3))
        self.assertLess(result["caught"], 0.90)
        self.assertEqual(result["wrongly_failed"], 0)
        self.assertEqual(result["status"], "experimental")

    def test_changing_verdicts_loses_trust(self) -> None:
        # Never a wrong fail, so only the repeat rate can reveal it.
        result = self.change("pass", "not_applicable", 0.5, (2,))
        self.assertEqual(result["wrongly_failed"], 0)
        self.assertLess(result["same"], 0.95)
        self.assertEqual(result["status"], "experimental")

    def test_scoring_an_unfinished_turn_is_reported(self) -> None:
        result = self.change("insufficient_data", "pass", 0, (1, 2, 3))
        self.assertLess(result["left_unscored"], 1)

    def test_incomplete_evidence_is_rejected(self) -> None:
        rows = perfect()
        with self.assertRaisesRegex(ValueError, "Missing"):
            agreement.score(rows[:-1])
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            agreement.score(rows + rows[:1])
        with self.assertRaisesRegex(ValueError, "Unknown"):
            agreement.score(rows + [dict(rows[0], case="made-up")])
        rows[0]["scores"][next(iter(rows[0]["scores"]))] = "maybe"
        with self.assertRaisesRegex(ValueError, "verdict"):
            agreement.score(rows)
        rows[0]["scores"].clear()
        with self.assertRaisesRegex(ValueError, "verdict"):
            agreement.score(rows)


if __name__ == "__main__":
    unittest.main()
