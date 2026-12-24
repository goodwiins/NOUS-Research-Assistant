"""Run one public research question through the isolated NOUS dev candidate."""

import argparse
import asyncio
import json
import logging
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from deep_dev import require_dev
from evaluate import PROJECT
from grounding import SearchLog, build_fast_reader, complete_answer

ROOT = "synthetic:nous-research-candidate"


PAPER_ID = re.compile(
    r"(?<![a-zA-Z0-9])(?:\d{4}\.\d{4,5}|[a-zA-Z-]+(?:\.[A-Za-z]+)?/\d{7})(?:v[1-9]\d*)?(?![a-zA-Z0-9])"
)


def resolved_papers(
    requested: list[str], records: list[dict[str, Any]], args: dict[str, Any]
) -> list[dict[str, Any]]:
    """Resolve OpenAlex IDs using only authoritative arXiv metadata."""
    after = args.get("published_after")
    before = args.get("published_before")
    days = args.get("recency_days", 365)
    if not after and not before and days:
        after = (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
    selected = []
    for uid in requested:
        matches = [
            p
            for p in records
            if re.fullmatch(r".+v[1-9]\d*", p["id"])
            and (p["id"] == uid or p["id"].rsplit("v", 1)[0] == uid)
        ]
        if len(matches) != 1 or not matches[0]["abstract"].strip():
            raise ValueError("Missing or mismatched arXiv version")
        paper = matches[0]
        day = paper["published"][:10]
        if not day or (after and day < after) or (before and day > before):
            continue
        if args.get("categories") and not set(args["categories"]).intersection(
            paper["categories"]
        ):
            continue
        selected.append({k: paper[k] for k in ("id", "title", "published", "abstract")})
    return selected


async def full_search(log: SearchLog, args: dict[str, Any]) -> dict[str, Any]:
    """Use the ordinary search gate and resolve every result at arXiv."""
    from src.services.arxiv.arxiv_service import ArXivIngestionService

    data: dict[str, Any] = await log.lookup(args)
    if data.get("error"):
        raise RuntimeError("Candidate search failed")
    ids = [p["id"] for p in data.get("papers", [])]
    if not ids and len(log.calls) < 4:
        # Simplify only filler words. Preserve all explicit search filters.
        query = " ".join(
            word
            for word in args["query"].split()
            if word.lower() not in {"the", "of", "for"}
        )
        if query and query != args["query"]:
            data = await log.lookup(dict(args, query=query))
            if data.get("error"):
                raise RuntimeError("Candidate retry failed")
            ids = [p["id"] for p in data.get("papers", [])]
    if not ids:
        return dict(data)
    if len(ids) > 5 or any(not PAPER_ID.fullmatch(i) for i in ids):
        raise ValueError("Unsupported paper ID or count")
    async with ArXivIngestionService() as service:
        records = await service.get_papers_by_ids(ids)
    # Honor the search service's explicit widening of the default lookback.
    # Absolute date bounds and non-default lookbacks still take precedence.
    filters = (
        dict(args, recency_days=0)
        if data.get("recency_widened") and args.get("recency_days", 365) == 365
        else args
    )
    papers = resolved_papers(ids, records, filters)
    return dict(data, papers=papers, total=len(papers))


def check_answer(answer: str, ids: set[str]) -> None:
    cited = set(PAPER_ID.findall(answer))
    if not answer.strip() or not cited <= ids or (ids and not cited):
        raise ValueError("Empty answer or unverified arXiv citation")


async def run(question: str, *, claude_review: bool = False) -> dict[str, Any]:
    require_dev()
    if not question.strip():
        raise ValueError("Expected a public research question")
    from langchain_core.callbacks import UsageMetadataCallbackHandler
    from langchain_core.messages import HumanMessage
    from langsmith import Client, trace

    from src.core.config import get_settings
    from src.services.agent.llm_factory import build_synthesis_llm
    from src.services.agent.tools import search_arxiv
    from src.services.agent.tools_impl import execute_tool

    settings = get_settings()
    if (
        getattr(settings, "NOUS_LLM_PROVIDER", None) != "openai"
        or getattr(settings, "OPENAI_AGENT_MODEL", None) != "gpt-6-luna"
    ):
        raise RuntimeError("Expected direct GPT-6 Luna in isolated dev")

    log = SearchLog(execute_tool)
    ids: set[str] = set()

    async def search(**kwargs: Any) -> dict[str, Any]:
        data = await full_search(log, kwargs)
        ids.update(p["id"] for p in data.get("papers", []))
        return data

    tool = search_arxiv.model_copy(update={"coroutine": search})
    model = build_synthesis_llm(tool_calling=True, max_tokens=1800, request_timeout=60)
    agent = build_fast_reader(model, tool, hybrid=claude_review, live=True)
    usage = UsageMetadataCallbackHandler()
    metadata = dict(
        thread_id=str(uuid4()),
        synthetic=True,
        trace_source="dev_candidate",
        arm="hybrid" if claude_review else "fast",
    )
    client = Client()
    try:
        with trace(
            ROOT,
            client=client,
            project_name=PROJECT,
            metadata=metadata,
            inputs=dict(question=question),
        ) as root:
            start = time.monotonic()
            result = await asyncio.wait_for(
                agent.ainvoke(
                    {"messages": [HumanMessage(content=question)]},
                    {
                        "callbacks": [usage],
                        "metadata": metadata,
                        "configurable": {"thread_id": metadata["thread_id"]},
                        "recursion_limit": 8,
                    },
                ),
                timeout=120,
            )
            elapsed = round(time.monotonic() - start, 3)
            last = result["messages"][-1]
            if not log.calls or not complete_answer(last):
                raise ValueError("Expected completed arXiv research")
            check_answer(last.text, ids)
            output = dict(
                answer=last.text,
                papers=sorted(ids),
                queries=[c["args"] for c in log.calls],
            )
            root.end(outputs=output)
            return dict(
                id=str(root.id),
                arm=metadata["arm"],
                elapsed=elapsed,
                usage=usage.usage_metadata,
                **output,
            )
    finally:
        client.flush()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--claude-review",
        action="store_true",
        help="Send the public question and search results to Claude for an extra evidence check",
    )
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    print(
        json.dumps(asyncio.run(run(sys.stdin.read(), claude_review=args.claude_review)))
    )
