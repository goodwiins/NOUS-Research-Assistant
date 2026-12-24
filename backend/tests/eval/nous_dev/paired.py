"""Run the same authored research questions on two dev graphs over frozen searches."""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import sys
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from deep_dev import require_dev
from evaluate import PROJECT
from grounding import build_reader, complete_answer, search_payload
from research_cases import cases


class FrozenSearch:
    """One immutable case per invocation. No new retrieval or title refetches."""

    def __init__(self, row: dict[str, Any]):
        bundle = search_payload(row["calls"])
        papers = [
            dict(
                id=p["source"],
                title=p["title"],
                published=p["date"],
                abstract=p["abstract"],
                queries=p["queries"],
                **({"passages": p["passages"]} if "passages" in p else {}),
            )
            for p in bundle["retrieved_papers"]
        ]
        self.use_passages = any("passages" in p for p in papers)
        if self.use_passages and not all(p.get("passages") for p in papers):
            raise ValueError("Missing full-paper evidence for one source")
        self.payload: dict[str, Any] = dict(
            papers=papers,
            total=len(papers),
            searches=bundle["searches"],
            scope="Fixed benchmark evidence. All requested topic searches are included. Further calls return the same records.",
        )
        self.attempts: list[dict[str, Any]] = []
        if row["question"] != cases[row["i"]][3] or len(self.payload["papers"]) != 2:
            raise ValueError("Invalid case or paper count")

    def lookup(self, args: dict[str, Any]) -> dict[str, Any]:
        attempt: dict[str, Any] = dict(args=args, cached=bool(self.attempts))
        self.attempts.append(attempt)
        if len(self.attempts) > 4:
            attempt["error"] = "Search budget exhausted"
            return {"error": attempt["error"]}
        return self.payload

    def evidence(self) -> dict[str, Any]:
        if not self.attempts:
            raise ValueError("Reader did not use search_arxiv")
        denied = [
            dict(query=a["args"]["query"], count=0, error=a["error"])
            for a in self.attempts
            if "error" in a
        ]
        return dict(self.payload, searches=self.payload["searches"] + denied)


ARMS = ("azure", "direct", "fast", "hybrid")


async def main(arm: str | None = None) -> None:
    require_dev()
    logging.disable(logging.CRITICAL)
    from langchain_core.callbacks import UsageMetadataCallbackHandler
    from langchain_core.messages import HumanMessage
    from langsmith import Client, trace, traceable

    from src.services.agent import graph
    from src.services.agent.llm_factory import build_synthesis_llm
    from src.services.agent.runtime_snapshot import turn_reset_fields
    from src.services.agent.subgraphs.research_agent import (
        _build_research_system_prompt,
    )
    from src.services.agent.tools import TOOL_REGISTRY, search_arxiv

    if arm:
        from src.core.config import get_settings

        settings = get_settings()
        expected = "configured" if arm == "azure" else "openai"
        if (
            getattr(settings, "NOUS_LLM_PROVIDER", None) != expected
            or getattr(settings, "AGENT_FAST_PATH_PROVIDER", None) != expected
            or (
                arm != "azure"
                and getattr(settings, "OPENAI_AGENT_MODEL", None) != "gpt-6-luna"
            )
        ):
            raise ValueError("Wrong benchmark provider or agent model")

    ctx: ContextVar[FrozenSearch] = ContextVar("frozen_search")

    @traceable(name="frozen_arxiv_lookup", run_type="tool")
    async def lookup(args: dict[str, Any]) -> dict[str, Any]:
        return ctx.get().lookup(args)

    async def only_search(
        tool_name: str, args: dict[str, Any], **kw: Any
    ) -> dict[str, Any]:
        if tool_name != "search_arxiv":
            raise ValueError("Read-only search benchmark")
        result: dict[str, Any] = await lookup(args)
        return result

    async def deep_search(**kwargs: Any) -> dict[str, Any]:
        result: dict[str, Any] = await lookup(kwargs)
        return result

    tool = search_arxiv.model_copy(update={"coroutine": deep_search})
    meta = TOOL_REGISTRY.metadata_snapshot()
    current = graph.build_agent_graph().compile()
    model = build_synthesis_llm(tool_calling=True, max_tokens=1800, request_timeout=60)
    readers = {}
    if arm in ("fast", "hybrid"):
        from grounding import build_fast_reader

        fast = build_fast_reader(model, tool, hybrid=arm == "hybrid")
    elif arm is None:
        readers = {
            use_passages: build_reader(
                model,
                tool,
                lambda: ctx.get().evidence(),
                search_prompt=_build_research_system_prompt(),
                use_passages=use_passages,
            )
            for use_passages in (False, True)
        }
    harness = hashlib.sha256(
        b"".join(
            Path(__file__).with_name(f).read_bytes()
            for f in ("paired.py", "grounding.py", "research_cases.py")
        )
    ).hexdigest()
    client = Client()
    batch = str(uuid4())
    sem = asyncio.Semaphore(3)

    async def run(row: dict[str, Any], which: str) -> None:
        search = FrozenSearch(row)
        ctx.set(search)
        i = row["i"]
        tid = str(uuid4())
        metadata = dict(
            thread_id=tid,
            synthetic=True,
            trace_source="research_benchmark",
            case=i + 1,
            arm=which,
            batch=batch,
            harness=harness,
        )
        cb = UsageMetadataCallbackHandler()
        cfg = {
            "callbacks": [cb],
            "configurable": {"thread_id": tid},
            "metadata": metadata,
            "recursion_limit": 42,
        }
        base: dict[str, Any] = {"messages": [HumanMessage(content=row["question"])]}
        if which in ("nous", "azure", "direct"):
            agent: Any = current
            base.update(turn_reset_fields())
            base.update(
                page_context={},
                attachment_ids=[],
                thread_id=tid,
                thread_persistence="ephemeral",
                user_id="",
                use_rag=False,
                project_memories=[],
                model=None,
                reasoning_effort=None,
                document_only=False,
                runtime_snapshot_id=tid,
                tool_registry_hash=meta["hash"],
                tool_registry_version=meta["version"],
                runtime_tool_names=["search_arxiv"],
            )
        elif which == "deep":
            agent = readers[search.use_passages]
        else:
            agent = fast
        with trace(
            "synthetic:nous-frozen-research",
            project_name=PROJECT,
            client=client,
            inputs={"question": row["question"]},
            metadata=metadata,
            tags=["frozen-research", which],
        ) as root:
            start = time.monotonic()
            result = await asyncio.wait_for(
                agent.ainvoke(base, cfg),
                timeout=115,
            )
            elapsed = round(time.monotonic() - start, 3)
            ms = result["messages"]
            if not search.attempts or not complete_answer(ms[-1]):
                raise ValueError("Missing search or answer")
            outputs = dict(answer=ms[-1].text, attempts=search.attempts)
            root.end(outputs=outputs)
            record = dict(
                row,
                arm=which,
                id=str(root.id),
                batch=batch,
                build=os.environ["GIT_SHA"],
                harness=harness,
                elapsed=elapsed,
                usage=cb.usage_metadata,
                **outputs,
            )
            print(json.dumps(record, default=str), flush=True)

    async def pair(row: dict[str, Any]) -> None:
        async with sem:
            if arm:
                try:
                    await run(row, arm)
                except Exception as exc:
                    print(
                        json.dumps(
                            dict(
                                arm=arm,
                                case=row["i"] + 1,
                                batch=batch,
                                harness=harness,
                                failure=type(exc).__name__,
                            )
                        ),
                        file=sys.stderr,
                        flush=True,
                    )
                    raise
            else:
                for name in (
                    ["nous", "deep"] if row["i"] % 2 == 0 else ["deep", "nous"]
                ):
                    await run(row, name)

    try:
        rows = [json.loads(line) for line in sys.stdin]
        if len(set(r["i"] for r in rows)) != len(rows):
            raise ValueError("Duplicate cases")
        with patch.object(graph, "execute_tool", only_search):
            statuses = await asyncio.gather(
                *(pair(row) for row in rows), return_exceptions=True
            )
        for status in statuses:
            if isinstance(status, BaseException):
                raise status
    finally:
        client.flush()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--arm", choices=ARMS)
    asyncio.run(main(parser.parse_args().arm))
