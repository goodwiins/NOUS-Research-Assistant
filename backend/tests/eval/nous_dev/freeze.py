"""Freeze public arXiv searches and optionally expand the exact paper versions."""

import asyncio
import json
import logging
import re
import sys
from typing import Any

from deep_dev import require_dev
from grounding import SearchLog
from research_cases import cases, queries


async def collect(index: int) -> dict[str, Any]:
    from src.services.agent.tools_impl import execute_tool

    _, count, year, question = cases[index]
    selected: set[str] = set()
    log = SearchLog(execute_tool)
    calls = []
    for query in queries(index):
        args: dict[str, Any] = dict(
            query=query, max_results=5, recency_days=0, chronological=False
        )
        if year:
            args.update(
                published_after=f"{year}-01-01", published_before=f"{year}-12-31"
            )
        data = await log.lookup(args)
        simplified = " ".join(
            word for word in query.split() if word not in {"of", "the", "for"}
        )
        if not data.get("papers") and simplified and simplified != query:
            calls.append(dict(args=args, data=data))
            query = simplified
            args = dict(args, query=query)
            data = await log.lookup(args)
        if data.get("error"):
            raise RuntimeError(f"Failed search for {query}")
        papers = []
        for paper in data.get("papers", []):
            base = paper["id"].split("v")[0]
            if base in selected or not paper.get("abstract", "").strip():
                continue
            if year and paper["published"][:4] != str(year):
                continue
            papers.append(paper)
            selected.add(base)
            if len(papers) == 2 // count:
                break
        if len(papers) != 2 // count:
            raise ValueError(f"Insufficient results for {query}")
        calls.append(
            dict(args=args, data=dict(query=query, papers=papers, total=len(papers)))
        )
    return dict(i=index, question=question, calls=calls)


async def expand_abstracts(rows: list[dict[str, Any]]) -> None:
    """Replace only abstract text after validating the entire versioned batch."""
    from src.services.arxiv.arxiv_service import ArXivIngestionService

    selected = [
        p
        for row in rows
        for call in row["calls"]
        for p in call["data"].get("papers", [])
    ]
    ids = list(dict.fromkeys(p["id"] for p in selected))
    if (
        not ids
        or len(rows) > len(cases)
        or len(ids) > 2 * len(cases)
        or any(
            not re.fullmatch(r"[0-9]{4}\.[0-9]{4,5}v[1-9][0-9]*", uid) for uid in ids
        )
    ):
        raise ValueError("Expected versioned arXiv IDs from the paired benchmark")
    async with ArXivIngestionService() as service:
        papers = await service.get_papers_by_ids(ids)
    by_id = {p["id"]: p for p in papers}
    if len(papers) != len(ids) or set(by_id) != set(ids):
        raise ValueError("Missing, duplicate or unexpected arXiv version")
    for record in selected:
        full = by_id[record["id"]]
        if (
            not record["abstract"].strip()
            or not full["abstract"].startswith(record["abstract"])
            or full["title"] != record["title"]
            or full["published"] != record["published"]
        ):
            raise ValueError(f"Paper changed for {record['id']}")
    for record in selected:
        record["abstract"] = by_id[record["id"]]["abstract"]


async def main() -> None:
    require_dev()
    logging.disable(logging.CRITICAL)
    from langsmith import tracing_context

    failures = []
    with tracing_context(enabled=False):
        if sys.argv[1:] == ["--full-abstracts"]:
            rows = list(map(json.loads, sys.stdin))
            await expand_abstracts(rows)
            for row in rows:
                print(json.dumps(row, ensure_ascii=False))
            return
        for index in list(map(int, sys.argv[1:])) or range(len(cases)):
            try:
                print(json.dumps(await collect(index), ensure_ascii=False), flush=True)
            except (ValueError, RuntimeError) as exc:
                print(index, str(exc), file=sys.stderr, flush=True)
                failures.append(index)
        if failures:
            raise SystemExit(f"Missing cases {failures}")


if __name__ == "__main__":
    asyncio.run(main())
