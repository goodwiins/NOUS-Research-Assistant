"""Evaluate NOUS routing offline, or publish a synthetic-only LangSmith experiment."""

from __future__ import annotations

import argparse
import json
import subprocess
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import pytest
from langsmith import Client, tracing_context

from src.services.agent.fast_path import classify_fast_path_turn
from tests.eval._replay_llm import install_replay
from tests.eval.golden_examples import ALL_CASES
from tests.eval.test_agent_regression import _target, intent_match, tool_subset_match
from tests.eval.upload_golden import _example_payload

DATASET = "NOUS routing and tool use v1"
Row = dict[str, Any]


def route(name: str, text: str, expected: str, **context: Any) -> Row:
    return {
        "inputs": {"case_id": name, "stage": "policy", "question": text, **context},
        "outputs": {"route": expected},
        "metadata": {"feature": "fast_path"},
    }


def examples() -> list[Row]:
    # Labels express whether tools or grounding may be needed, independently of
    # the implementation's keyword list. Paired turns probe context sensitivity.
    rows = [
        route("hello_rag", "Hello!", "luna", rag=True),
        route("hello_attachment", "Hello!", "graph", attachment=True),
        route("plain_question", "Explain softmax in one sentence.", "luna"),
        route("rag_question", "Explain softmax in one sentence.", "graph", rag=True),
        route(
            "project_scope", "Explain softmax in one sentence.", "graph", page="project"
        ),
        route(
            "document_scope",
            "Explain softmax in one sentence.",
            "graph",
            page="documents",
        ),
        route("attachment", "What is the main result?", "graph", attachment=True),
        route("ack_statement", "Thanks!", "luna", previous="All done."),
        route("ack_offer", "Yes", "graph", previous="Should I import the PDF?"),
        route("ack_declarative", "OK", "graph", previous="I can add these for you."),
        route("ack_refusal", "OK", "luna", previous="I cannot access that file."),
        route("ack_project", "OK", "graph", page="project"),
        route("general_writing", "Write a haiku about rain.", "luna"),
        route("follow_up", "Continue from earlier.", "graph"),
        route("search", "Search for causal inference.", "graph"),
        route("arxiv", "Ingest arXiv 1706.03762.", "graph"),
        route("compare", "Compare these studies.", "graph"),
        route("library_count", "How many papers are in my library?", "graph"),
        route("references", "Export my citations as BibTeX.", "graph"),
        route("personal_library", "What is in my library?", "graph"),
        route("bibliography", "Export the bibliography.", "graph"),
        route("plural_documents", "Which documents mention fungi?", "graph"),
        route("plural_sources", "Which sources support it?", "graph"),
        route("general_library", "Explain what a Python library is.", "luna"),
        route("general_paper", "Write a haiku about paperclips.", "luna"),
        route("context_budget", "Explain softmax.", "graph", budget=10),
    ]
    # The retry fixture contains conversation history and remains local-only.
    for case in ALL_CASES:
        inputs, reference, metadata = _example_payload(case)
        rows.append(
            {
                "inputs": {"case_id": case.name, "stage": "graph", **inputs},
                "outputs": reference,
                "metadata": metadata,
            }
        )
    for row in rows:
        row["id"] = str(uuid5(NAMESPACE_URL, f"{DATASET}/{row['inputs']['case_id']}"))
    return rows


def predict(inputs: Row) -> Row:
    if inputs["stage"] == "policy":
        messages = []
        if inputs.get("previous"):
            messages.append(
                SimpleNamespace(role="assistant", content=inputs["previous"])
            )
        messages.append(SimpleNamespace(role="user", content=inputs["question"]))
        decision = classify_fast_path_turn(
            messages=messages,
            page_context={"type": inputs.get("page", "chat")},
            use_rag=inputs.get("rag", False),
            has_attachments=inputs.get("attachment", False),
            max_input_chars=inputs.get("budget", 8000),
        )
        return {
            "route": "luna" if decision.eligible else "graph",
            "reason": decision.reason,
        }

    if inputs["stage"] != "graph":
        raise ValueError("Unknown benchmark stage")
    # Only the compact decision belongs in the experiment, not nested messages.
    with tracing_context(enabled=False), pytest.MonkeyPatch.context() as patch:
        from src.core.config import settings

        patch.setattr(settings, "AGENT_INTENT_PROVIDER", "azure")
        cassette = install_replay(patch, inputs["case_id"])
        prediction = _target(inputs)
        return {**prediction, "missing_schemas": cassette.missing_schemas}


def score(inputs: Row, outputs: Row, reference_outputs: Row) -> Row:
    if inputs["stage"] == "policy":
        expected = reference_outputs["route"]
        if expected not in {"luna", "graph"}:
            raise ValueError("Invalid policy label")
        checks = [
            {
                "key": "route_match",
                "score": int(outputs.get("route") == expected),
                "comment": f"Expected {expected}, got {outputs.get('route')} ({outputs.get('reason')})",
            }
        ]
    else:
        checks = [intent_match(outputs, reference_outputs)]
        if outputs.get("missing_schemas"):
            checks[0]["comment"] = "Replay used fallback after missing: " + ", ".join(
                outputs["missing_schemas"]
            )
        if reference_outputs["expected_tools"] is not None:
            checks.append(tool_subset_match(outputs, reference_outputs))
    return {"results": checks}


def dataset_examples(client: Client, rows: list[Row]) -> list[Any]:
    if not client.has_dataset(dataset_name=DATASET):
        dataset = client.create_dataset(
            DATASET,
            description="Synthetic Luna gating and NOUS LangGraph cassette replay. No live model or tool calls.",
        )
        client.create_examples(dataset_id=dataset.id, examples=rows)
    stored = list(client.list_examples(dataset_name=DATASET))
    expected = {r["inputs"]["case_id"]: r for r in rows}
    seen: set[str] = set()
    for ex in stored:
        name = (ex.inputs or {}).get("case_id")
        if (
            not isinstance(name, str)
            or name in seen
            or name not in expected
            or ex.inputs != expected[name]["inputs"]
            or ex.outputs != expected[name]["outputs"]
        ):
            raise ValueError(
                "Dataset differs from the local benchmark. Review it before running."
            )
        seen.add(name)
    if not seen or seen != set(expected) or len(seen) != len(rows):
        raise ValueError("Incomplete or duplicate benchmark cases")
    return stored


def run(rows: list[Row], client: Client | None) -> list[Row]:
    if client is None:
        return [{**row, "prediction": predict(row["inputs"])} for row in rows]
    # Cassette patches are process-wide, so concurrent examples would interfere.
    results = client.evaluate(
        predict,
        data=dataset_examples(client, rows),
        evaluators=[score],
        max_concurrency=0,
        experiment_prefix="nous-routing-replay",
        metadata={
            "mode": "offline-replay",
            "branch": subprocess.check_output(
                ["git", "branch", "--show-current"], text=True
            ).strip(),
            "revision_id": subprocess.check_output(
                ["git", "rev-parse", "HEAD"], text=True
            ).strip(),
        },
        disable_evaluator_tracing=True,
    )
    report = []
    for result in results:
        example, run = result["example"], result["run"]
        if not example.inputs or not example.outputs:
            raise ValueError("Experiment returned an unlabeled example")
        if run.error or not run.outputs:
            raise RuntimeError(
                f"Benchmark execution failed for {example.inputs['case_id']}"
            )
        actual = {s.key: s.score for s in result["evaluation_results"]["results"]}
        checks = score(example.inputs, run.outputs, example.outputs)["results"]
        if actual != {s["key"]: s["score"] for s in checks}:
            raise RuntimeError(
                f"Missing or inconsistent scores for {example.inputs['case_id']}"
            )
        report.append(
            {
                "inputs": example.inputs,
                "outputs": example.outputs,
                "prediction": run.outputs,
            }
        )
    return report


def summarize(rows: list[Row], report: list[Row]) -> Row:
    seen = {r["inputs"]["case_id"] for r in report}
    if (
        not rows
        or seen != {r["inputs"]["case_id"] for r in rows}
        or len(rows) != len(report)
        or len(seen) != len(rows)
    ):
        raise ValueError("Missing or duplicate results")
    totals: Counter[str] = Counter()
    passed: Counter[str] = Counter()
    failures = []
    for row in report:
        checks = score(row["inputs"], row["prediction"], row["outputs"])["results"]
        for check in checks:
            key = check["key"]
            totals[key] += 1
            passed[key] += check["score"]
            if not check["score"]:
                failures.append(
                    {
                        "case": row["inputs"]["case_id"],
                        "metric": key,
                        "expected": row["outputs"],
                        "actual": row["prediction"],
                    }
                )
    missing = {
        r["inputs"]["case_id"]: r["prediction"]["missing_schemas"]
        for r in report
        if r["prediction"].get("missing_schemas")
    }
    return {
        "cases": len(report),
        "missing_recordings": missing,
        "metrics": {k: {"passed": passed[k], "scored": n} for k, n in totals.items()},
        "failures": failures,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Record a new experiment in the selected LangSmith workspace.",
    )
    parser.add_argument("--report", type=Path, help="Write JSON results here.")
    args = parser.parse_args()
    rows = examples()
    client = Client() if args.publish else None
    report = run(rows, client)
    summary = summarize(rows, report)
    print(json.dumps(summary, indent=2))
    if args.report:
        args.report.write_text(
            json.dumps({**summary, "results": report}, indent=2) + "\n"
        )
    return int(bool(summary["failures"]))


if __name__ == "__main__":
    raise SystemExit(main())
