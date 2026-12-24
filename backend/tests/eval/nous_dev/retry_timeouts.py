"""Retry failed NOUS code evaluators, one rule at a time. Dry-run by default."""

import argparse
import json
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from evaluate import GRAPH, LUNA, NAMES, PARENT, PROJECT, SESSION, langsmith

Record = dict[str, Any]
TIMEOUT = "Code evaluator timed out"
ALLOWED = set(NAMES.values()) | {"NOUS Plan Adherence", "NOUS Tool Call Validity"}


def feedback(uid: str) -> list[Record]:
    rows: list[Record] = langsmith(
        "api", "feedback?run=" + str(UUID(uid)) + "&limit=100"
    )
    if len(rows) >= 100:
        raise RuntimeError("Feedback list may be truncated")
    return [r for r in rows if r["session_id"] == SESSION and r["run_id"] == uid]


def rule_id(row: Record) -> str | None:
    source = row.get("feedback_source") or {}
    if source.get("type") != "auto_eval":
        return None
    return (source.get("metadata") or {}).get("rule_id")


def timeout(row: Record, rule: Record) -> bool:
    return (
        rule.get("session_id") == SESSION
        and rule.get("display_name") in ALLOWED
        and rule.get("is_enabled") is True
        and not rule.get("transient")
        and rule.get("id") == rule_id(row)
        and row.get("session_id") == SESSION
        and row["key"] == rule["display_name"].lower()
        and row.get("score") is None
        and row.get("value") is None
        and (row.get("extra") or {}).get("error") is True
        and row.get("comment") == TIMEOUT
    )


def scope(rule: Record, rows: list[Record]) -> Record:
    luna = rule["display_name"] == NAMES["luna_contract"]
    expected = LUNA if luna else GRAPH
    if (
        rule["filter"] != expected
        or rule.get("trace_filter") != (PARENT if luna else None)
        or len(rule.get("code_evaluators") or []) != 1
        or rule["code_evaluators"][0].get("language") != "python"
    ):
        raise ValueError("Review changed dev evaluator scope")
    if not rows or not all(timeout(row, rule) for row in rows):
        raise ValueError("Expected an unscored code timeout")
    ids = sorted({str(UUID(row["run_id"])) for row in rows})
    if len(ids) != len(rows) or len(ids) > 20:
        raise ValueError("Provide at most 20 distinct runs")
    # Feedback start_time can be UTC without a suffix, unlike run timestamps.
    times = [
        datetime.fromisoformat(row["start_time"].replace("Z", "+00:00")) for row in rows
    ]
    start = min(t if t.tzinfo else t.replace(tzinfo=timezone.utc) for t in times)

    return dict(
        session_id=SESSION,
        filter=f"and({expected},in(id, {json.dumps(ids)}))",
        trace_filter=rule.get("trace_filter"),
        evaluator_id=rule["evaluator_id"],
        display_name=rule["display_name"] + " retry",
        is_enabled=True,
        is_tracing_disabled=True,
        sampling_rate=1.0,
        extend_evaluator_trace_retention=False,
        transient=True,
        backfill_from=(start - timedelta(seconds=1)).isoformat(),
    )


def reconcile(old: Record, rule: Record, job: str) -> bool:
    records = feedback(old["run_id"])
    (current,) = [r for r in records if r["id"] == old["id"]]
    if not timeout(current, rule) or current.get("modified_at") != old.get(
        "modified_at"
    ):
        raise RuntimeError("Feedback changed during retry")
    matches = [
        r for r in records if rule_id(r) == job and r["key"] == old["key"] + " retry"
    ]
    if not matches:
        return False
    (new,) = matches
    if (new.get("extra") or {}).get("error") or (
        new.get("score") is None and new.get("value") is None
    ):
        raise RuntimeError(
            "Retry did not return a verdict. Original feedback retained."
        )
    body = {
        k: current[k]
        for k in (
            "id",
            "session_id",
            "run_id",
            "trace_id",
            "start_time",
            "created_at",
            "key",
            "feedback_source",
        )
    }
    body.update(
        score=new.get("score"),
        value=new.get("value"),
        extend_trace_retention=False,
        comment=f"Verified by retry {new['id']} after initial timeout. "
        + (new.get("comment") or ""),
        extra=dict(
            current["extra"],
            error=False,
            original_error=TIMEOUT,
            retry_feedback_id=new["id"],
        ),
    )
    langsmith("api", "feedback", body=body)
    result = langsmith("api", "feedback/" + str(UUID(old["id"])))
    if any(
        result.get(k) != body[k]
        for k in ("id", "run_id", "key", "score", "value", "extra")
    ):
        raise RuntimeError("Could not confirm restored feedback")
    return True


def retry(run_ids: list[str], apply: bool) -> None:
    rules = {
        r["id"]: r
        for r in langsmith(
            "api",
            "runs/rules?session_id=" + SESSION + "&include_backfill_progress=true",
        )
    }
    grouped: dict[str, list[Record]] = defaultdict(list)
    for uid in sorted(set(run_ids)):
        for row in feedback(uid):
            rid = rule_id(row)
            if rid and rid in rules and timeout(row, rules[rid]):
                grouped[rid].append(row)
    print(sum(map(len, grouped.values())), "eligible dev timeouts")
    for rid, rows in grouped.items():
        rule = rules[rid]
        config = scope(rule, rows)
        found = langsmith(
            "runs",
            "list",
            "--project",
            PROJECT,
            "--since",
            config["backfill_from"],
            "--filter",
            config["filter"],
            "--limit",
            "21",
        )
        if {r["run_id"] for r in found} != {r["run_id"] for r in rows}:
            raise RuntimeError("Requested runs no longer match the rule")
        print(rule["display_name"], len(rows), flush=True)
        if not apply:
            continue
        if any(
            r.get("transient")
            and r.get("evaluator_id") == rule["evaluator_id"]
            and r.get("backfill_status") in ("pending", "running")
            for r in rules.values()
        ):
            raise RuntimeError("A backfill is already active for this evaluator")
        job = langsmith("api", "runs/rules", body=config)["id"]
        print("Backfill", job, flush=True)
        deadline = time.monotonic() + 300
        while rows:
            if time.monotonic() >= deadline:
                raise TimeoutError("Backfill pending. Check the rule before retrying.")
            time.sleep(10)
            rows = [r for r in rows if not reconcile(r, rule, job)]


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--run", action="append", type=UUID, required=True)
    cli.add_argument("--apply", action="store_true")
    args = cli.parse_args()
    retry([str(i) for i in args.run], args.apply)
