"""Verify both final model inputs and the trace ancestry against frozen evidence."""

import json
import sys
from typing import Any

from deep_dev import verify_parent
from evaluate import SESSION, langsmith
from grounding import handoff
from paired import FrozenSearch
from research_cases import cases


def pairs(
    rows: list[dict[str, Any]], frozen: list[dict[str, Any]]
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    expected = set(range(len(cases)))
    bank = {x["i"]: x for x in frozen}
    if set(bank) != expected or len(frozen) != len(expected):
        raise ValueError("Missing or duplicate evidence sets")
    index = {(r["i"], r["arm"]): r for r in rows}
    if (
        set(index) != {(i, arm) for i in expected for arm in ("nous", "deep")}
        or len(rows) != len(index)
        or len({r["id"] for r in rows}) != len(rows)
        or len({r["build"] for r in rows}) != 1
    ):
        raise ValueError("Expected one matched pair per case on one build")
    for r in rows:
        reference = bank[r["i"]]
        if (
            r["question"] != cases[r["i"]][3]
            or r["question"] != reference["question"]
            or r["calls"] != reference["calls"]
        ):
            raise ValueError("Question or evidence changed")
    return [(index[i, "nous"], index[i, "deep"]) for i in range(len(cases))]


def verify_handoff(
    final: dict[str, Any], task: dict[str, Any], search: FrozenSearch
) -> None:
    """Reconstruct the input from the raw task summary. An identity hook must fail."""
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    (raw,) = task["outputs"]["output"]["update"]["messages"]
    h, a, t = [m["kwargs"] for m in final["inputs"]["messages"][0][-3:]]
    if (
        [h["type"], a["type"], t["type"]] != ["human", "ai", "tool"]
        or raw["status"] != "success"
        or raw["tool_call_id"] != t["tool_call_id"]
    ):
        raise ValueError("Unexpected task history")
    messages = [
        HumanMessage(content=h["content"]),
        AIMessage(content=a["content"], tool_calls=a["tool_calls"]),
        ToolMessage(content=raw["content"], tool_call_id=raw["tool_call_id"]),
    ]
    replaced = handoff(messages, search.evidence)[-1]
    if replaced.content == raw["content"] or replaced.content != t["content"]:
        raise ValueError("Summary was not replaced with matching evidence")


def audit(row: dict[str, Any]) -> dict[str, Any]:
    uid = row["id"]
    runs = langsmith(
        "runs",
        "list",
        "--project-id",
        SESSION,
        "--trace-ids",
        uid,
        "--full",
        "--limit",
        "240",
    )
    if not runs or len(runs) >= 240:
        raise ValueError("Missing or truncated trace")
    by_id = {s["run_id"]: s for s in runs}
    root = by_id[uid]
    meta = root["custom_metadata"]
    if (
        root["name"] != "synthetic:nous-frozen-research"
        or root["parent_run_id"]
        or root["inputs"]["question"] != row["question"]
        or root["outputs"]["answer"] != row["answer"]
        or root["outputs"]["attempts"] != row["attempts"]
        or meta["case"] != row["i"] + 1
        or meta["batch"] != row["batch"]
        or meta["arm"] != row["arm"]
        or meta["synthetic"] is not True
    ):
        raise ValueError("Root mismatch")

    def ancestors(run: dict[str, Any]) -> set[str]:
        found = set()
        while run.get("parent_run_id"):
            run = by_id[run["parent_run_id"]]
            if run["run_id"] in found:
                raise ValueError("Cycle")
            found.add(run["run_id"])
        if run["run_id"] != uid:
            raise ValueError("Unrelated span")
        return found

    for s in runs:
        ancestors(s)
        if (
            s["trace_id"] != uid
            or not s["end_time"]
            or s.get("error")
            or s["custom_metadata"]["thread_id"] != meta["thread_id"]
        ):
            raise ValueError("Invalid or failed trace")
    tasks = [s for s in runs if s["run_type"] == "tool" and s["name"] == "task"]
    deep = row["arm"] == "deep"
    if len(tasks) != int(deep) or (
        deep and tasks[0]["inputs"]["subagent_type"] != "paper-reader"
    ):
        raise ValueError("Wrong delegation")
    lookups = [s for s in runs if s["name"] == "frozen_arxiv_lookup"]
    if not lookups or len(lookups) != len(row["attempts"]):
        raise ValueError("Unlogged lookup")
    expected = FrozenSearch(row)
    actual = []
    for s in lookups:
        parents = ancestors(s)
        if (deep and tasks[0]["run_id"] not in parents) or not any(
            by_id[k]["name"] == "search_arxiv" for k in parents
        ):
            raise ValueError("Unexpected lookup ancestry")
        actual.append(json.dumps([s["inputs"]["args"], s["outputs"]], sort_keys=True))
    logged = [
        json.dumps([a["args"], expected.lookup(a["args"])], sort_keys=True)
        for a in row["attempts"]
    ]
    if sorted(actual) != sorted(logged) or expected.attempts != row["attempts"]:
        raise ValueError("Lookup result or attempt mismatch")
    models = [s for s in runs if s["run_type"] == "llm"]
    final = max(models, key=lambda s: s["start_time"])
    if deep and (
        final["start_time"] < tasks[0]["end_time"]
        or not any(tasks[0]["run_id"] in ancestors(s) for s in models)
    ):
        raise ValueError("Expected both reader and parent")
    if deep:
        verify_handoff(final, tasks[0], expected)
    verify_parent(final, expected.evidence() if deep else expected.payload)
    total = sum((s.get("token_usage") or {}).get("total_tokens", 0) for s in models)
    if not total or total != sum(x["total_tokens"] for x in row["usage"].values()):
        raise ValueError("Model usage mismatch")
    return dict(
        id=uid,
        spans=len(runs),
        models=len(models),
        tokens=total,
        attempts=len(lookups),
        verified=True,
        evidence=expected.payload,
    )


if __name__ == "__main__":
    with open(sys.argv[1]) as stream:
        fixtures = list(map(json.loads, stream))
    for pair in pairs(list(map(json.loads, sys.stdin)), fixtures):
        for record in pair:
            print(json.dumps(audit(record)), flush=True)
