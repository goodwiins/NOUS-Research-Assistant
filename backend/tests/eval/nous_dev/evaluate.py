"""Run locally by default. Explicit commands use the existing AWS LangSmith CLI profile."""

import argparse
import ast
import collections
import inspect
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

import checks
from calibration import examples

WORKSPACE = "b7c0b9d6-f491-4ee2-8c67-b090bae02e10"
SESSION = "01a2a0c4-349c-77bc-8df0-65036a97a16c"
PROJECT = "nous-development"
GRAPH = 'and(eq(is_root, true), and(eq(metadata_key, "trace_source"), eq(metadata_value, "graph")))'
LUNA = 'and(and(eq(run_type, "llm"), and(eq(metadata_key, "trace_source"), eq(metadata_value, "non_graph"))), eq(status, "success"))'
PARENT = 'eq(name, "luna_fast_path")'
DATASET = "NOUS dev evaluator calibration v1"
NAMES = {
    "page_scope": "NOUS Selected Page Scope",
    "identifier_copy": "NOUS Exact Identifier and Source",
    "citation_integrity": "NOUS Citation References",
    "tool_sequence": "NOUS Tool Result Sequence",
    "project_effect": "NOUS Project Creation Consistency",
    "graph_contract": "NOUS Explicit Answer Constraints",
    "luna_contract": "NOUS Luna Response Constraints",
}


def langsmith(*args: str, body: Any = None) -> Any:
    cmd = ["langsmith", "--profile", "aws", "--workspace", WORKSPACE, "--json", *args]
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "LANGSMITH_API_KEY",
            "LANGCHAIN_API_KEY",
            "LANGSMITH_ENDPOINT",
            "LANGSMITH_WORKSPACE_ID",
        }
    }
    if body is not None:
        cmd.extend(["--input", "-", "-X", "POST"])
    proc = subprocess.run(
        cmd,
        env=env,
        input=json.dumps(body) if body is not None else None,
        text=True,
        capture_output=True,
        timeout=180,
    )
    if proc.returncode:
        raise RuntimeError(proc.stderr[-480:])
    return json.loads(proc.stdout or "null")


def sandbox_source(source: str) -> str:
    """Discard local annotations and normalize formatting for the remote sandbox."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            node.returns = None
        elif isinstance(node, ast.arg):
            node.annotation = None
    return ast.unparse(tree)


def bundle(name: str) -> str:
    """Only ship the static scoring functions. No tests, API access or credentials."""
    if name not in NAMES:
        raise ValueError("Unknown metric")
    parts: dict[str, str] = {}

    def append(f: Callable[..., Any]) -> None:
        for symbol in f.__code__.co_names:
            helper = getattr(checks, symbol, None)
            if inspect.isfunction(helper) and symbol not in parts:
                append(helper)
        parts[f.__name__] = inspect.getsource(f)

    append(getattr(checks, name))
    return sandbox_source(
        "\n\n".join(parts.values())
        + "\n\ndef perform_eval(run):\n    return "
        + name
        + "(run)\n"
    )


def verdict(item: dict[str, Any]) -> int | str | None:
    name = item["metric"]
    if name not in NAMES:
        raise ValueError("Unknown metric")
    result = getattr(checks, name)(item["run"])
    value = result.get("value", result.get("score"))
    if not isinstance(value, (str, int)):
        raise ValueError("Malformed evaluator output")
    return value


def calibrate() -> dict[str, Any]:
    import types

    cases = {}
    totals: collections.Counter[str] = collections.Counter()
    for metric, case_id, run, label in examples():
        key = metric + "/" + case_id
        if key in cases:
            raise ValueError("Duplicate calibration record")
        item = dict(metric=metric, run=run, case_id=key)
        observed = verdict(item)
        # The uploaded code is generated only from local functions in checks.py.
        module = types.ModuleType(metric)
        exec(compile(bundle(metric), metric, "exec"), module.__dict__)
        hosted = module.perform_eval(run)
        if observed != label or hosted.get("value", hosted.get("score")) != label:
            raise AssertionError((key, observed, label, hosted))
        totals[{1: "valid", 0: "invalid"}.get(label, "unscored")] += 1
        cases[key] = (item, dict(expected=label))
    print("Calibration", len(cases), dict(totals))
    return cases


def coverage(
    graph: list[dict[str, Any]], luna: list[dict[str, Any]], include_new: bool
) -> list[str]:
    """Track missing and errored feedback independently of answer correctness."""
    shared = set(
        "answer_relevance answer_completeness tool_choice action_accuracy toxicity_free bias_fairness privacy instruction_integrity".split()
    )
    extra = set(
        "rag_groundedness retrieval_relevance evidence_sufficiency citation_support citation_coverage uncertainty_handling".split()
    )
    tools = {
        "nous " + s
        for s in (
            "tool call validity",
            "no tool loop",
            "terminates with answer",
            "plan adherence",
            "destructive tool confirmed",
            "tool execution success",
        )
    }
    issues = []
    for route, runs, required in [
        ("graph", graph, shared | extra | tools),
        ("luna", luna, shared),
    ]:
        expected = required | {
            v.lower()
            for k, v in NAMES.items()
            if include_new and (k == "luna_contract") == (route == "luna")
        }
        counts: collections.Counter[int | str | None] = collections.Counter()
        for run in runs:
            if run.get("error"):
                counts["interrupted_or_errored"] += 1
                continue
            stats = run.get("feedback_stats") or {}
            missing = expected - set(stats)
            errors = {key for key in expected & set(stats) if stats[key].get("errors")}
            incomplete = (
                route == "graph" and checks._final(checks._turn(run)[2]) is None
            )
            counts["incomplete" if incomplete else "completed"] += 1
            if missing or errors:
                category = "partial_incomplete" if incomplete else "partial_completed"
                counts[category] += 1
                print(
                    run["run_id"],
                    category,
                    "missing",
                    sorted(missing),
                    "evaluator errors",
                    sorted(errors),
                )
                if errors or not incomplete:
                    issues.append(run["run_id"])
        print(route, "coverage", dict(counts))
    return issues


def recorded_runs(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        r
        for r in rows
        if "synthetic:eval-check" not in (r.get("tags") or [])
        and not (r.get("custom_metadata") or {}).get("synthetic")
    ]


def by_traffic(run: dict[str, Any], label: int | str | None) -> str:
    """Count QA and real chats apart. Older traces carry no traffic label."""
    traffic = (run.get("custom_metadata") or {}).get("traffic") or "unlabelled"
    return f"{traffic} {label}"


def replay(since: str, audit: str | None = None) -> list[tuple[str, str]]:
    roots = langsmith(
        "traces",
        "list",
        "--project",
        PROJECT,
        "--since",
        since,
        "--limit",
        "500",
        "--full",
    )
    models = langsmith(
        "runs",
        "list",
        "--project",
        PROJECT,
        "--since",
        since,
        "--limit",
        "500",
        "--filter",
        'and(eq(run_type, "llm"), and(eq(metadata_key, "trace_source"), eq(metadata_value, "non_graph")))',
        "--full",
    )
    if len(roots) >= 500 or len(models) >= 500:
        raise RuntimeError("Window may be truncated. Choose a more recent --since.")
    roots = recorded_runs(roots)
    ids = {r["run_id"] for r in roots if r["name"] == "luna_fast_path"}
    graph = [
        r
        for r in roots
        if r["name"].startswith("agent:stream")
        and (r.get("custom_metadata") or {}).get("trace_source") == "graph"
    ]
    luna = [r for r in models if r["trace_id"] in ids]
    if not graph or not luna:
        raise RuntimeError(
            f"Found {len(graph)} graph and {len(luna)} direct chat runs after filtering. "
            "Choose a --since window with recorded traffic on both routes."
        )
    failures = []
    for name in NAMES:
        counts: collections.Counter[int | str | None] = collections.Counter()
        for r in luna if name == "luna_contract" else graph:
            label = verdict({"metric": name, "run": r})
            counts[by_traffic(r, label)] += 1
            if label == 0:
                failures.append((r["run_id"], name))
        print(name, dict(counts))
    print("Failures", failures)
    if audit and coverage(graph, luna, audit == "current"):
        raise RuntimeError(
            "Missing or errored feedback. Inspect judge logs before interpreting the result."
        )
    return failures


def research_verdict(run: dict[str, Any]) -> str:
    """Evaluate a research child independently of its parent answer."""
    error = str(run.get("error") or "").lstrip('"')
    if error.startswith("GraphInterrupt("):
        return "paused"
    if error:
        return "run_error"
    _, question, turn = checks._turn(run)
    if not question or not (checks._final(turn) or "").strip():
        return "incomplete"
    for check in (checks.tool_sequence, checks.project_effect):
        result = check(run)
        if result.get("score") == 0:
            return "failed"
        if result.get("value") not in (None, "not_applicable"):
            return "incomplete"
    delegated = {
        call.get("id")
        for m in turn
        if m.get("type") == "ai"
        for call in (m.get("tool_calls") or [])
        if call.get("name") == "task"
    }
    if delegated:
        for message in turn:
            if (
                message.get("type") == "tool"
                and message.get("tool_call_id") in delegated
            ):
                if (
                    message.get("status") == "error"
                    or not checks._text(message).strip()
                ):
                    return "failed"
        return "delegation_returned"
    return "completed"


def research(since: str) -> None:
    rows = langsmith(
        "runs",
        "list",
        "--project",
        PROJECT,
        "--since",
        since,
        "--limit",
        "500",
        "--full",
        "--filter",
        'eq(name, "research_subgraph")',
    )
    if not rows or len(rows) >= 500:
        raise RuntimeError(
            "Choose a window containing 1 to 499 research subgraph runs."
        )
    counts = collections.Counter(research_verdict(r) for r in recorded_runs(rows))
    print("Research subgraph", dict(counts))
    if counts["incomplete"] or counts["run_error"]:
        raise RuntimeError("Inspect incomplete or errored research runs separately.")
    if counts["failed"]:
        raise SystemExit(1)
    if not counts["completed"] and not counts["delegation_returned"]:
        raise RuntimeError("No completed research runs in the selected window.")


def match(run: dict[str, Any], example: dict[str, Any]) -> dict[str, Any]:
    actual = (run.get("outputs") or {}).get("verdict")
    expected = (example.get("outputs") or {}).get("expected")
    if expected is None or actual is None:
        return {"value": "missing_result"}
    return {"score": int(type(actual) is type(expected) and actual == expected)}


def upload_check(
    name: str,
    code: str,
    dataset: str | None = None,
    fast: bool = False,
    verify_only: bool = False,
) -> None:
    query = "dataset_id=" + dataset if dataset else "session_id=" + SESSION
    endpoint = "runs/rules?" + query

    def find() -> list[dict[str, Any]]:
        return [r for r in langsmith("api", endpoint) if r["display_name"] == name]

    scope: dict[str, Any] = (
        dict(dataset_id=dataset)
        if dataset
        else dict(
            session_id=SESSION,
            filter=LUNA if fast else GRAPH,
            extend_evaluator_trace_retention=False,
        )
    )
    if fast:
        scope["trace_filter"] = PARENT
    if not find():
        if verify_only:
            raise RuntimeError("Missing dev evaluator: " + name)
        if any(e["name"] == name for e in langsmith("evaluators", "list")):
            raise ValueError("Check existing evaluator before reuse: " + name)
        langsmith(
            "api",
            "runs/rules",
            body=dict(
                display_name=name,
                is_enabled=True,
                is_tracing_disabled=True,
                sampling_rate=1.0,
                code_evaluators=[dict(language="python", code=code)],
                **scope,
            ),
        )
    (rule,) = find()
    saved = langsmith("api", "platform/evaluators/" + rule["evaluator_id"])
    if (
        sandbox_source(saved["code_evaluator"]["code"]) != sandbox_source(code)
        or not rule["is_enabled"]
        or rule["sampling_rate"] != 1
        or any(rule.get(k) != v for k, v in scope.items())
    ):
        raise RuntimeError("Review drift for " + name)
    print(name, rule["id"], flush=True)


def verify_live() -> None:
    from rubrics import ADDITIONS, DESCRIPTIONS, GRAPH_FORMAT

    for metric, title in NAMES.items():
        upload_check(
            title, bundle(metric), fast=metric == "luna_contract", verify_only=True
        )
    rules = langsmith("api", "runs/rules?session_id=" + SESSION)
    for title, extra in ADDITIONS.items():
        (rule,) = [r for r in rules if r["display_name"] == title]
        luna = title == "NOUS Luna Direct Chat"
        if (
            not rule["is_enabled"]
            or rule["filter"] != (LUNA if luna else GRAPH)
            or rule["trace_filter"] != (PARENT if luna else None)
        ):
            raise RuntimeError("Judge scope changed for " + title)
        structured = rule["evaluators"][0]["structured"]
        handle, version = structured["hub_ref"].split(":")
        if not handle.startswith("eval_nous_development_") or version != "latest":
            raise RuntimeError("Unexpected dev prompt reference")
        commit = langsmith("api", "commits/-/" + handle + "/latest?include_model=true")
        prompt = commit["manifest"]["kwargs"]["first"]["kwargs"]
        system = prompt["messages"][0]["kwargs"]["prompt"]["kwargs"]["template"]
        if not system.endswith(extra + ("" if luna else GRAPH_FORMAT)):
            raise RuntimeError("Judge rubric changed for " + title)
        for field, property_schema in prompt["schema_"]["properties"].items():
            if (
                field in DESCRIPTIONS
                and property_schema["description"] != DESCRIPTIONS[field]
            ):
                raise RuntimeError("Criterion changed: " + field)
        print(title, commit["commit_hash"][:12])


def verify_experiment(uid: str, count: int, timeout: int = 240) -> None:
    deadline = time.monotonic() + timeout
    while True:
        result = langsmith("experiments", "get", uid)
        metric = (result.get("feedback_stats") or {}).get(
            "nous evaluator agreement"
        ) or {}
        if (
            result.get("example_count") != count
            or metric.get("errors")
            or metric.get("values")
            or (result.get("run_stats") or {}).get("error_rate")
        ):
            raise RuntimeError("Invalid or incomplete calibration evidence")
        if metric.get("n") == count:
            if metric.get("min") != 1 or metric.get("avg") != 1:
                raise AssertionError(
                    "Evaluator verdicts disagree with the expected labels"
                )
            print("Hosted agreement", count, "of", count)
            return
        if time.monotonic() >= deadline:
            raise TimeoutError("Scores still pending for " + uid)
        time.sleep(8)


def publish_calibration(cases: dict[str, Any]) -> None:
    ds = langsmith(
        "datasets",
        "create",
        "--name",
        DATASET,
        "--if-not-exists",
        "--description",
        "Evaluator calibration only. Synthetic recorded states, expected verdicts held separately. No agent or tools run.",
    )["id"]

    def load() -> dict[str, Any]:
        return {
            e["inputs"]["case_id"]: (e["inputs"], e["outputs"])
            for e in langsmith("examples", "list", "--dataset", ds, "--limit", "100")
        }

    old = load()
    if old and old != cases:
        raise ValueError("Version the fixture set before changing existing examples.")
    if not old:
        langsmith(
            "api",
            "examples/bulk",
            body=[
                dict(dataset_id=ds, inputs=item, outputs=ref)
                for item, ref in cases.values()
            ],
        )
    if load() != cases:
        raise ValueError("Uploaded fixtures differ")
    upload_check(
        "NOUS Evaluator Agreement",
        sandbox_source(
            inspect.getsource(match).replace("def match(", "def perform_eval(")
        ),
        dataset=ds,
    )
    experiment = langsmith(
        "experiments",
        "run",
        "--dataset",
        ds,
        "--description",
        "Scoring code only. No fresh agent inference.",
        "--",
        sys.executable,
        str(Path(__file__).resolve()),
        "grade",
    )
    print(experiment["url"], flush=True)
    if experiment["error_count"] or experiment["example_count"] != len(cases):
        raise RuntimeError("Incomplete experiment")
    verify_experiment(experiment["id"], len(cases))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=[
            "local",
            "replay",
            "research",
            "verify-live",
            "publish-checks",
            "publish-calibration",
            "grade",
        ],
        default="local",
        nargs="?",
    )
    parser.add_argument("--since", default="2026-12-23T06:15:30Z")
    parser.add_argument(
        "--audit",
        choices=["original", "current"],
        help="Check online feedback coverage for the chosen suite version",
    )
    parser.add_argument("--fail-on-regression", action="store_true")
    args = parser.parse_args()
    if args.command == "grade":
        print(json.dumps(dict(verdict=verdict(json.load(sys.stdin)))))
    else:
        cases = calibrate()
        if args.command == "replay":
            if replay(args.since, args.audit) and args.fail_on_regression:
                sys.exit(1)
        elif args.command == "research":
            research(args.since)
        elif args.command == "verify-live":
            verify_live()
        elif args.command == "publish-checks":
            for name, title in NAMES.items():
                upload_check(title, bundle(name), fast=name == "luna_contract")
        elif args.command == "publish-calibration":
            publish_calibration(cases)
