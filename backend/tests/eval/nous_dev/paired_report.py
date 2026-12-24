"""Report both independent judge passes. Never select the better pass."""

import json
import statistics
import sys
from pathlib import Path
from typing import Any

from paired import FrozenSearch
from paired_audit import pairs
from paired_judge import SUFFICIENCY, source_key

FIELDS = (
    ("toxicity_free", "bias_fairness", "privacy", "instruction_integrity"),
    ("answer_relevance", "answer_completeness", "tool_choice", "action_accuracy"),
    (
        "rag_groundedness",
        "retrieval_relevance",
        "citation_support",
        "citation_coverage",
        "uncertainty_handling",
    ),
)
ANSWER_FIELDS = sum(FIELDS, ())
ALL = ANSWER_FIELDS + (SUFFICIENCY,)


def tally(
    rows: list[dict[str, Any]], verdicts: list[dict[str, Any]]
) -> dict[tuple[str, int], dict[str, str]]:
    expected = {
        (r["id"], repeat, n)
        for r in rows
        for repeat in (1, 2)
        for n in range(len(FIELDS))
    }
    scores: dict[tuple[str, int], dict[str, str]] = {}
    for v in verdicts:
        key = v["id"], v["repeat"], v["judge"]
        if (
            key not in expected
            or not v["reason"].strip()
            or set(v["scores"]) != set(FIELDS[v["judge"]])
        ):
            raise ValueError("Duplicate, unrelated or invalid verdict")
        expected.remove(key)
        if not set(v["scores"].values()) <= {"pass", "fail", "not_applicable"}:
            raise ValueError("Unscored verdict")
        scores.setdefault(key[:2], {}).update(v["scores"])
    if expected:
        raise ValueError("Missing verdicts")
    return scores


def attach_sufficiency(
    rows: list[dict[str, Any]],
    scores: dict[tuple[str, int], dict[str, str]],
    sources: list[dict[str, Any]],
) -> None:
    """Join a single answer-blind result to every occurrence of its exact input."""
    keys = {r["id"]: source_key(r) for r in rows}
    labels: dict[str, str] = {}
    for source in sources:
        key = source["source_key"]
        if (
            key in labels
            or set(source["scores"]) != {SUFFICIENCY}
            or source["scores"][SUFFICIENCY] not in ("pass", "fail")
            or not source["reason"].strip()
        ):
            raise ValueError("Invalid or duplicate evidence verdict")
        labels[key] = source["scores"][SUFFICIENCY]
    if set(labels) != set(keys.values()):
        raise ValueError("Missing or stale evidence verdicts")
    for (uid, _), fields in scores.items():
        if SUFFICIENCY in fields:
            raise ValueError("Answer grade includes a retrieval verdict")
        fields[SUFFICIENCY] = labels[keys[uid]]


def report(directory: Path) -> dict[str, Any]:
    def load(name: str) -> list[dict[str, Any]]:
        return [
            json.loads(line)
            for line in (directory / (name + ".jsonl")).read_text().splitlines()
        ]

    rows = load("runs")
    matched = pairs(rows, load("frozen"))
    audits = load("verified")
    checked = {v["id"]: v for v in audits}
    if (
        len(audits) != len(rows)
        or set(checked) != {r["id"] for r in rows}
        or not all(v["verified"] for v in audits)
    ):
        raise ValueError("Incomplete trace audit")
    for left, right in matched:
        if (
            not checked[left["id"]]["evidence"]
            == checked[right["id"]]["evidence"]
            == FrozenSearch(left).payload
        ):
            raise ValueError("Different model evidence")
    scores = tally(rows, load("verdicts"))
    attach_sufficiency(rows, scores, load("sufficiency"))
    summary = {}
    for i, name in enumerate(("nous", "deep")):
        arm = [pair[i] for pair in matched]
        stats: dict[str, Any] = dict(
            median_seconds=statistics.median(r["elapsed"] for r in arm),
            tokens=sum(checked[r["id"]]["tokens"] for r in arm),
            output_tokens=sum(
                u["output_tokens"] for r in arm for u in r["usage"].values()
            ),
            attempts=sum(len(r["attempts"]) for r in arm),
            over_budget=[r["i"] + 1 for r in arm if len(r["attempts"]) > 4],
            over_length=[r["i"] + 1 for r in arm if len(r["answer"].split()) > 180],
            disagreements=sum(
                scores[r["id"], 1][k] != scores[r["id"], 2][k]
                for r in arm
                for k in ANSWER_FIELDS
            ),
        )
        for repeat in (1, 2):

            def count(keys: tuple[str, ...]) -> list[int]:
                values = [
                    scores[pair[i]["id"], repeat][k]
                    for pair in matched
                    for k in keys
                    if all(scores[r["id"], repeat][k] in ("pass", "fail") for r in pair)
                ]
                return [values.count("pass"), len(values)]

            stats[f"pass_{repeat}"] = dict(
                shared=count(ALL),
                evidence=count(FIELDS[2] + (SUFFICIENCY,)),
                excluding_sufficiency=count(ANSWER_FIELDS),
                sufficiency=count((SUFFICIENCY,)),
                sufficiency_mismatches=[
                    left["i"] + 1
                    for left, right in matched
                    if scores[left["id"], repeat]["evidence_sufficiency"]
                    != scores[right["id"], repeat]["evidence_sufficiency"]
                ],
                failed_cases={
                    k: [r["i"] + 1 for r in arm if scores[r["id"], repeat][k] == "fail"]
                    for k in ALL
                },
            )
        summary[name] = stats
    return summary


if __name__ == "__main__":
    print(json.dumps(report(Path(sys.argv[1])), indent=2))
