"""Run opt-in live Deep Agents research probes in the NOUS dev backend."""

import argparse
import asyncio
import json
import os
from typing import Any
from uuid import UUID, uuid4

import checks
from evaluate import PROJECT, SESSION, WORKSPACE, coverage, langsmith, research_verdict

ROOT = "synthetic:nous-deep-research"
ENDPOINT = "https://aws.api.smith.langchain.com"
CASES = {
    "retrieval": (
        ("2004.04906",),
        "What does Dense Passage Retrieval use instead of a sparse retrieval system, "
        "and what top-20 accuracy improvement does its abstract report?",
    ),
    "compare": (
        ("2004.04906", "2005.11401"),
        "Compare Dense Passage Retrieval and Retrieval-Augmented Generation. "
        "What is retrieved in each and what does the generation step add?",
    ),
    "limits": (
        ("1706.03762",),
        "What does the Transformer replace, and does the abstract establish its "
        "inference latency on an iPhone? Distinguish the reported facts from missing evidence.",
    ),
}


def require_dev() -> None:
    expected = {
        "ENVIRONMENT": "dev",
        "LANGSMITH_PROJECT": PROJECT,
        "LANGSMITH_ENDPOINT": ENDPOINT,
        "LANGSMITH_WORKSPACE_ID": WORKSPACE,
        "LANGSMITH_TRACING": "true",
    }
    for key, value in expected.items():
        if os.getenv(key) != value:
            raise RuntimeError(f"Expected dev configuration for {key}")
    if os.getenv("LANGSMITH_AGENT_ID") or any(
        os.getenv(k) not in (None, "", PROJECT)
        for k in ("LANGCHAIN_PROJECT", "LANGSMITH_PROJECT_OVERRIDE")
    ):
        raise RuntimeError("Conflicting trace destination")


def document_payload(docs: list[dict[str, str]]) -> dict[str, Any]:
    return {
        "retrieved_papers": [
            dict(
                label=f"[Doc {i}]",
                source=d["source"],
                title=d["title"],
                abstract=d["abstract"],
            )
            for i, d in enumerate(docs, 1)
        ]
    }


def verify_parent(
    model: dict[str, Any], expected: dict[str, Any], task_id: str | None = None
) -> None:
    """Require the exact structured tool payload in the final LLM request."""
    batches = (model.get("inputs") or {}).get("messages") or []
    if len(batches) != 1:
        raise ValueError("Missing final model input")
    messages = [m.get("kwargs", m) for m in batches[0]]
    human = max(
        (i for i, m in enumerate(messages) if m.get("type") == "human"), default=-1
    )
    tools = [
        m
        for m in messages[human + 1 :]
        if m.get("type") == "tool"
        and (task_id is None or m.get("tool_call_id") == task_id)
    ]
    if human < 0 or not tools or (task_id is not None and len(tools) != 1):
        raise ValueError("Missing or ambiguous parent model evidence")
    for tool in tools:
        if json.loads(tool.get("content") or "null") != expected:
            raise ValueError(
                "Expected original evidence in the final parent model input"
            )


async def probe(case: str, client: Any) -> None:
    from grounding import build_reader
    from langsmith import trace

    from src.services.agent.llm_factory import build_synthesis_llm
    from src.services.arxiv.arxiv_service import ArXivIngestionService

    ids, question = CASES[case]
    contexts: list[dict[str, str]] = []

    async def read_papers() -> str:
        """Fetch the selected public arXiv abstracts, numbered for citation."""
        if not contexts:
            async with ArXivIngestionService() as arxiv:
                papers = await arxiv.get_papers_by_ids(list(ids))
            by_id = {p["id"].split("v")[0]: p for p in papers}
            if any(i not in by_id or not by_id[i]["abstract"] for i in ids):
                raise RuntimeError("Incomplete arXiv response")
            contexts[:] = [
                {
                    "source": p["id"],
                    "title": p["title"],
                    "abstract": p["abstract"],
                    "content": f"{p['title']}\n{p['abstract']}",
                }
                for p in (by_id[i] for i in ids)
            ]
        return "\n\n".join(
            f"[Doc {i}] {doc['source']} {doc['content']}"
            for i, doc in enumerate(contexts, 1)
        )

    model = build_synthesis_llm(tool_calling=True, max_tokens=1200, request_timeout=60)
    agent = build_reader(
        model,
        read_papers,
        lambda: document_payload(contexts),
    )
    thread = str(uuid4())
    metadata = dict(
        thread_id=thread,
        trace_source="graph",
        synthetic=True,
        runtime="deepagents",
        case=case,
    )
    inputs = {"messages": [{"type": "human", "content": question}]}
    with trace(
        ROOT,
        project_name=PROJECT,
        client=client,
        metadata=metadata,
        inputs=inputs,
        tags=["nous-dev", "deepagents"],
    ) as root:
        print(case, root.id, flush=True)
        result = await asyncio.wait_for(
            agent.ainvoke(
                inputs,
                config={
                    "recursion_limit": 32,
                    "metadata": metadata,
                    "configurable": {"thread_id": thread},
                },
            ),
            timeout=150,
        )
        messages = [
            m.model_dump(
                include={
                    "type",
                    "content",
                    "tool_calls",
                    "tool_call_id",
                    "name",
                    "status",
                    "id",
                }
            )
            for m in result["messages"]
        ]
        root.end(outputs={"messages": messages, "retrieved_contexts": contexts})
        print(case, "sources", len(contexts), "messages", len(messages), flush=True)


async def main(case: str) -> None:
    require_dev()
    from langsmith import Client

    client = Client(api_url=ENDPOINT, workspace_id=WORKSPACE)
    try:
        await probe(case, client)
    finally:
        client.flush()


def verify_trace(uid: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Verify delegation against the actual child runs and their returned evidence."""
    runs = {r["run_id"]: r for r in rows}
    root = runs[uid]
    meta = root["custom_metadata"]
    if (
        root["name"] != ROOT
        or meta.get("synthetic") is not True
        or meta.get("runtime") != "deepagents"
        or not meta.get("thread_id")
        or root.get("parent_run_id")
        or research_verdict(root) != "delegation_returned"
    ):
        raise ValueError("Expected completed Deep Agents delegation")
    ids, question = CASES[meta["case"]]
    _, request, turn = checks._turn(root)
    docs = root["outputs"]["retrieved_contexts"]
    if (
        request != question
        or [d["source"].split("v")[0] for d in docs] != list(ids)
        or any(
            not d.get("abstract")
            or d.get("content") != f"{d.get('title')}\n{d['abstract']}"
            for d in docs
        )
        or checks.citation_integrity(root).get("score") != 1
        or any(
            f"[Doc {n}]" not in (checks._final(turn) or "")
            for n in range(1, len(ids) + 1)
        )
    ):
        raise ValueError("Question, sources or citations differ from the case")
    for r in rows:
        if (
            r["trace_id"] != uid
            or r.get("error")
            or not r.get("end_time")
            or (r.get("custom_metadata") or {}).get("thread_id") != meta["thread_id"]
        ):
            raise ValueError("Incomplete or unrelated child run")

    def under(row: dict[str, Any], ancestor: str) -> bool:
        seen: set[str] = set()
        while parent := row.get("parent_run_id"):
            if parent in seen or parent not in runs:
                raise ValueError("Broken trace ancestry")
            if parent == ancestor:
                return True
            seen.add(parent)
            row = runs[parent]
        return False

    tasks = [r for r in rows if r["run_type"] == "tool" and r["name"] == "task"]
    if (
        len(tasks) != 1
        or tasks[0]["inputs"]["subagent_type"] != "paper-reader"
        or not under(tasks[0], uid)
    ):
        raise ValueError("Expected one paper-reader task")
    child = tasks[0]["run_id"]
    reads = [
        r
        for r in rows
        if r["run_type"] == "tool" and r["name"] == "read_papers" and under(r, child)
    ]
    if not any(
        all(
            d["content"] and d["content"] in r["outputs"]["output"]["content"]
            for d in docs
        )
        for r in reads
    ):
        raise ValueError("No nested paper read matches the supplied evidence")
    models = [
        r
        for r in rows
        if r["run_type"] == "llm" and (r.get("token_usage") or {}).get("total_tokens")
    ]
    if {under(r, child) for r in models} != {True, False}:
        raise ValueError("Require recorded model usage in both parent and child")
    parent = max(
        (r for r in models if not under(r, child)), key=lambda r: r["start_time"]
    )
    if parent["start_time"] < tasks[0]["end_time"]:
        raise ValueError("Missing post-task parent model call")
    task_ids = [
        c["id"]
        for m in root["outputs"]["messages"]
        for c in m.get("tool_calls", [])
        if c["name"] == "task"
    ]
    if len(task_ids) != 1:
        raise ValueError("Missing task identifier")
    verify_parent(parent, document_payload(docs), task_ids[0])
    return root


def score_status(name: str, stat: dict[str, Any]) -> str:
    # Runs list can supply zero min/max when the API omitted them.
    # An average represents one exact score only when n == 1.
    values = stat.get("values") or {}
    if stat.get("errors"):
        return "issue"
    if stat.get("n"):
        return (
            "pass"
            if not values and stat["n"] == 1 and stat.get("avg") == 1
            else "issue"
        )
    if values == {"pass": 1}:
        return "pass"
    if values == {"not_applicable": 1} and name in {
        "nous destructive tool confirmed",
        "nous exact identifier and source",
        "nous explicit answer constraints",
        "nous project creation consistency",
        "nous selected page scope",
    }:
        return "skip"
    return "issue"


def audit(uids: list[UUID]) -> None:
    roots = []
    for uid in uids:
        rows = langsmith(
            "runs",
            "list",
            "--project-id",
            SESSION,
            "--trace-ids",
            str(uid),
            "--limit",
            "200",
            "--full",
        )
        if not rows or len(rows) >= 200:
            raise ValueError("Missing or potentially truncated trace")
        roots.append(verify_trace(str(uid), rows))
    if coverage(roots, [], True):
        raise RuntimeError(
            "Incomplete online evaluation. Check the rule logs or retry after scoring."
        )
    failed = False
    for root in roots:
        skipped, issues = [], []
        for name, stat in root["feedback_stats"].items():
            status = score_status(name, stat)
            if status == "skip":
                skipped.append(name)
            elif status == "issue":
                issues.append(name)
        print(
            root["custom_metadata"]["case"],
            root["run_id"],
            "results",
            len(root["feedback_stats"]),
            "passed",
            len(root["feedback_stats"]) - len(skipped) - len(issues),
            "not applicable",
            len(skipped),
            "issues",
            issues,
        )
        failed |= bool(issues)
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("run").add_argument("case", choices=CASES)
    commands.add_parser("audit").add_argument("run_ids", type=UUID, nargs="+")
    args = cli.parse_args()
    if args.command == "run":
        asyncio.run(main(args.case))
    else:
        audit(args.run_ids)
