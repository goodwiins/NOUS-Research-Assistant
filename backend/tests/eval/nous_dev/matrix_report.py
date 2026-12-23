"""Offline four-way comparison over audited evidence and common grading criteria."""

import json
import math
import statistics
import sys
from pathlib import Path
from typing import Any

from paired import ARMS, FrozenSearch
from paired_audit import matched_cases
from paired_judge import SUFFICIENCY
from paired_report import ANSWER_FIELDS, attach_sufficiency, tally

# Standard short-context USD per million tokens, 2026-12-23. See README.
# Uncached input, cache read, cache write, output (including reasoning).
RATES = {
    "gpt-5.6-luna-2026-07-09": (0.20, 0.02, 0.25, 1.20),
    "gpt-6-luna": (0.10, 0.01, 0.125, 0.50),
    "claude-sonnet-5-6": (2.0, 0.10, 2.50, 10.0),
}


def estimate(usage: dict[str, Any]) -> float:
    cost = 0.0
    for model, u in usage.items():
        details = u["input_token_details"]
        read = details["cache_read"]
        written = details["cache_creation"]
        counts = (u["input_tokens"] - read - written, read, written, u["output_tokens"])
        if (
            min(counts) < 0
            or sum(counts) != u["total_tokens"]
            or details.get("ephemeral_1h_input_tokens")
        ):
            raise ValueError("Unsupported token breakdown")
        cost += sum(n * p for n, p in zip(counts, RATES[model], strict=True))
    return cost / 1_000_000


def report(directory: Path) -> dict[str, Any]:
    def load(name: str) -> list[dict[str, Any]]:
        return [
            json.loads(line)
            for line in (directory / (name + ".jsonl")).read_text().splitlines()
        ]

    rows = load("runs")
    groups = matched_cases(rows, load("frozen"), ARMS)
    checks = load("verified")
    audited = {x["id"]: x for x in checks}
    if len(checks) != len(rows) or set(audited) != {r["id"] for r in rows}:
        raise ValueError("Incomplete trace audit")
    for r in rows:
        entry = audited[r["id"]]
        if (
            not entry["verified"]
            or entry["evidence"] != FrozenSearch(r).payload
            or entry["tokens"] != sum(v["total_tokens"] for v in r["usage"].values())
        ):
            raise ValueError("Unverified model evidence or usage")
    verdicts = load("verdicts")
    labels = load("sufficiency")
    if {v["model"] for v in verdicts + labels} != {"gpt-5.4-mini-2026-03-17"}:
        raise ValueError("Unmatched judge snapshots")
    scores = tally(rows, verdicts)
    attach_sufficiency(rows, scores, labels)
    result = {}
    for i, arm in enumerate(ARMS):
        runs = [g[i] for g in groups]
        latency = sorted(r["elapsed"] for r in runs)
        fields = {}
        for k in ANSWER_FIELDS:
            values = [
                scores[g[i]["id"], n][k]
                for g in groups
                for n in (1, 2)
                if all(scores[r["id"], n][k] in ("pass", "fail") for r in g)
            ]
            fields[k] = [values.count("pass"), len(values)]
        result[arm] = dict(
            median_seconds=statistics.median(latency),
            p95_seconds=latency[math.ceil(0.95 * len(latency)) - 1],
            estimated_usd=sum(estimate(r["usage"]) for r in runs),
            calls=sum(audited[r["id"]]["models"] for r in runs),
            tokens=sum(audited[r["id"]]["tokens"] for r in runs),
            answer_checks=[sum(v) for v in zip(*fields.values())],
            by_criterion=fields,
            sufficient=sum(scores[r["id"], 1][SUFFICIENCY] == "pass" for r in runs),
            within_word_limit=sum(len(r["answer"].split()) <= 180 for r in runs),
            within_lookup_budget=sum(len(r["attempts"]) <= 4 for r in runs),
        )
    return result


if __name__ == "__main__":
    print(json.dumps(report(Path(sys.argv[1])), indent=2))
