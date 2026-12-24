"""Offline four-way comparison over audited evidence and common grading criteria."""

import json
import re
import statistics
import sys
from pathlib import Path
from typing import Any

from paired import ARMS, FrozenSearch
from paired_audit import matched_cases
from paired_judge import SUFFICIENCY
from paired_report import ANSWER_FIELDS, attach_sufficiency, tally
from research_cases import cases

# Standard short-context USD per million tokens, 2026-12-23. See README.
# Uncached input, cache read, cache write, output (including reasoning).
RATES = {
    "gpt-5.6-luna-2026-07-09": (0.20, 0.02, 0.25, 1.20),
    "gpt-6-luna": (0.10, 0.01, 0.125, 0.50),
    "claude-sonnet-5-6": (2.0, 0.10, 2.50, 10.0),
}


QUALITY = (
    "answer_relevance",
    "answer_completeness",
    "rag_groundedness",
    "citation_support",
    "citation_coverage",
    "uncertainty_handling",
)


def search_constraints(row: dict[str, Any]) -> bool:
    """Check observable search scope independently of the frozen response."""
    _, count, year, _ = cases[row["i"]]
    args = [a["args"] for a in row["attempts"] if not a.get("error")]
    terms = {" ".join(a["query"].casefold().split()) for a in args}
    if "" in terms or len(terms) < count:
        return False
    if year:
        return all(
            a.get("published_after") == f"{year}-01-01"
            and a.get("published_before") == f"{year}-12-31"
            for a in args
        )
    return all(
        a.get("recency_days") == 0
        and not a.get("published_after")
        and not a.get("published_before")
        for a in args
    )


def literal_support(row: dict[str, Any]) -> tuple[bool, int, int]:
    """Flag literal mismatches for inspection. Semantic attribution remains separate."""
    papers = FrozenSearch(row).payload["papers"]
    ids = set(re.findall(r"(?<!\d)\d{4}\.\d{4,5}(?:v\d+)?(?!\d)", row["answer"]))
    texts = [
        " ".join(t.split()).casefold()
        for p in papers
        for t in [
            p["title"],
            p["abstract"],
            *(q["text"] for q in p.get("passages", [])),
        ]
    ]
    quotes = [
        q
        for q in re.findall(r'["“]([^"”\n]+)["”]', row["answer"])
        if len(q.split()) >= 3
    ]
    hits = sum(
        any(" ".join(q.split()).casefold().rstrip(".,;:!?") in t for t in texts)
        for q in quotes
    )
    return ids == {p["id"] for p in papers}, hits, len(quotes)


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

    def quality_count(g: tuple[dict[str, Any], ...], i: int) -> int:
        return sum(
            scores[g[i]["id"], n][k] == "pass"
            for k in QUALITY
            for n in (1, 2)
            if all(scores[r["id"], n][k] in ("pass", "fail") for r in g)
        )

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
        literal = [literal_support(r) for r in runs]
        delta = [
            quality_count(g, i) - quality_count(g, ARMS.index("direct")) for g in groups
        ]
        result[arm] = dict(
            median_seconds=statistics.median(latency),
            quality_checks=[sum(fields[k][j] for k in QUALITY) for j in (0, 1)],
            versus_direct=dict(
                wins=sum(d > 0 for d in delta),
                ties=delta.count(0),
                losses=sum(d < 0 for d in delta),
            ),
            disagreements=sum(
                scores[r["id"], 1][k] != scores[r["id"], 2][k]
                for r in runs
                for k in QUALITY
            ),
            search_scope_failures=[
                r["i"] + 1 for r in runs if not search_constraints(r)
            ],
            exact_citation_sets=sum(x[0] for x in literal),
            literal_quotes=[sum(x[j] for x in literal) for j in (1, 2)],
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
