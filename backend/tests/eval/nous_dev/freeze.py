"""Collect public arXiv excerpts once per topic before either agent runs."""

import asyncio
import json
import logging
import sys
from typing import Any

from deep_dev import require_dev
from research_cases import cases, queries


async def collect(index: int) -> dict[str, Any]:
    from src.services.agent.tools_impl import execute_tool

    _, count, year, question = cases[index]
    selected: set[str] = set()
    calls = []
    for query in queries(index):
        args: dict[str, Any] = dict(
            query=query, max_results=5, recency_days=0, chronological=False
        )
        if year:
            args.update(
                published_after=f"{year}-01-01", published_before=f"{year}-12-31"
            )
        data = await execute_tool("search_arxiv", args)
        if not data.get("papers") and query == "mixture of experts":
            calls.append(dict(args=args, data=data))
            query = "mixture experts"
            args = dict(args, query=query)
            data = await execute_tool("search_arxiv", args)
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


async def main() -> None:
    require_dev()
    logging.disable(logging.CRITICAL)
    from langsmith import tracing_context

    failures = []
    with tracing_context(enabled=False):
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
