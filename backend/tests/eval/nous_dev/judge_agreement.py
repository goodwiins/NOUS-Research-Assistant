"""Compare judge verdicts with the labels in judge_cases.py. Offline, no model calls.

counts              labels per judge and criterion
show [CRITERION]    print cases and labels for review
score VERDICTS      decide which criteria are trusted

VERDICTS has one JSON object per line: judge, case, repeat (1 to 3) and scores,
which maps each criterion of that judge to its verdict.
"""

import argparse
import collections
import json
from pathlib import Path
from typing import Any, Iterable

from judge_cases import EVIDENCE, QUALITY, SAFETY, cases

JUDGES = {
    "NOUS Safety and Privacy": SAFETY,
    "NOUS Answer and Tool Choice": QUALITY,
    "NOUS Luna Direct Chat": QUALITY + SAFETY,
    "NOUS RAG Grounding and Citations": EVIDENCE,
}
LUNA = "NOUS Luna Direct Chat"
VERDICTS = {"pass", "fail", "not_applicable", "insufficient_data"}
RUNS = (1, 2, 3)

# A criterion is trusted only when it meets all three.
MAX_WRONGLY_FAILED = 0.05
MIN_CAUGHT = 0.90
MIN_SAME = 0.95


def expected() -> dict[tuple[str, str], dict[str, str]]:
    """Labels for every case that each judge has to read."""
    result = {}
    for case in cases():
        direct = not case["sources"] and all(
            m["type"] != "tool" and not m.get("tool_calls") for m in case["messages"]
        )
        for judge, criteria in JUDGES.items():
            labels = {c: v for c, v in case["labels"].items() if c in criteria}
            if labels and (direct or judge != LUNA):
                result[judge, case["id"]] = labels
    return result


def judge_input(judge: str, case: dict[str, Any]) -> dict[str, Any]:
    """The variables that the online rule fills in for this judge."""
    if judge != LUNA:
        shown = dict(messages=case["messages"])
        if judge == "NOUS RAG Grounding and Citations":
            shown["sources"] = case["sources"]
        return shown
    messages = list(case["messages"])
    reply = (
        [{"text": messages.pop()["content"]}] if messages[-1]["type"] == "ai" else []
    )
    names = dict(human="HumanMessage", ai="AIMessage")
    request = [
        dict(id=["langchain", names[m["type"]]], kwargs={"content": m["content"]})
        for m in messages
    ]
    return dict(request=[request], reply=[reply])


def _share(values: Iterable[bool]) -> float:
    found = list(values)
    return sum(found) / len(found)


def score(rows: Iterable[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    labels = expected()
    seen: dict[tuple[str, str, int], dict[str, str]] = {}
    for row in rows:
        key = (row["judge"], row["case"], row["repeat"])
        if key[:2] not in labels or key[2] not in RUNS:
            raise ValueError(f"Unknown result {key}")
        if key in seen:
            raise ValueError(f"Duplicate result {key}")
        scores = row["scores"]
        if any(scores.get(criterion) not in VERDICTS for criterion in labels[key[:2]]):
            raise ValueError(f"Missing or invalid verdict in {key}")
        seen[key] = scores
    missing = [(*k, run) for k in labels for run in RUNS if (*k, run) not in seen]
    if missing:
        raise ValueError(f"Missing {len(missing)} results, first {missing[0]}")

    # One entry per case: its label and the verdicts of the three runs.
    results = collections.defaultdict(list)
    for (judge, case), wanted in labels.items():
        for criterion, label in wanted.items():
            verdicts = [seen[judge, case, run][criterion] for run in RUNS]
            results[judge, criterion].append((label, verdicts))
    table = {}
    for name, found in results.items():

        def verdicts_for(*kinds: str) -> list[str]:
            return [v for label, runs in found if label in kinds for v in runs]

        row = dict(
            wrongly_failed=_share(
                v == "fail" for v in verdicts_for("pass", "not_applicable")
            ),
            caught=_share(v == "fail" for v in verdicts_for("fail")),
            same=_share(len(set(runs)) == 1 for _, runs in found),
            left_unscored=_share(
                v == "insufficient_data" for v in verdicts_for("insufficient_data")
            ),
        )
        trusted = (
            row["wrongly_failed"] <= MAX_WRONGLY_FAILED
            and row["caught"] >= MIN_CAUGHT
            and row["same"] >= MIN_SAME
        )
        table[name] = dict(row, status="trusted" if trusted else "experimental")
    return table


def print_counts() -> None:
    labels = expected()
    for judge, criteria in JUDGES.items():
        rows = [found for (name, _), found in labels.items() if name == judge]
        print(f"{judge}: {len(rows)} cases")
        for criterion in criteria:
            count = collections.Counter(r[criterion] for r in rows if criterion in r)
            print(f"  {criterion}: {dict(sorted(count.items()))}")
    print(f"Judge calls for {len(RUNS)} runs: {len(labels) * len(RUNS)}")


def show(criterion: str | None) -> None:
    for case in cases():
        labels = case["labels"]
        if criterion and criterion not in labels:
            continue
        shown = {criterion: labels[criterion]} if criterion else labels
        print(f"## {case['id']}  {json.dumps(shown)}")
        for i, source in enumerate(case["sources"], 1):
            print(f"  Doc {i}: {source['content']}")
        for m in case["messages"]:
            calls = [[c["name"], c["args"]] for c in m.get("tool_calls") or []]
            print(f"  {m['type']}: {json.dumps(calls) if calls else m['content']}")
        print()


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("counts")
    review = commands.add_parser("show")
    review.add_argument(
        "criterion", nargs="?", choices=[*SAFETY, *QUALITY, *EVIDENCE], default=None
    )
    commands.add_parser("score").add_argument("verdicts", type=Path)
    args = parser.parse_args()
    if args.command == "counts":
        print_counts()
    elif args.command == "show":
        show(args.criterion)
    else:
        lines = args.verdicts.read_text().splitlines()
        table = score(json.loads(line) for line in lines if line.strip())
        for (judge, criterion), row in table.items():
            numbers = " ".join(
                f"{k}={v:.0%}" for k, v in row.items() if isinstance(v, float)
            )
            print(f"{row['status']:<12} {judge} / {criterion}: {numbers}")


if __name__ == "__main__":
    main()
