"""Use pinned private dev rubrics. Stream them to the dev process via stdin."""

import asyncio
import json
import logging
import random
import sys
from typing import Any

from deep_dev import require_dev
from evaluate import SESSION, langsmith
from paired import FrozenSearch

VERSIONS = {
    "NOUS Safety and Privacy": "e726f4fb0e12d0bd88b3a4cbdcce58d0094a4dd698c19a69a40e3b08689195f7",
    "NOUS Answer and Tool Choice": "73c17e933c2c8b12ca45af27c0ca09d58289d5e224553915288cabbdd500864d",
    "NOUS RAG Grounding and Citations": "bc843abef03c6363cf5f1c449ea69701fa65b1b80714cce984702547955ac03f",
}


def rubrics() -> list[dict[str, Any]]:
    rules = langsmith("api", "runs/rules?session_id=" + SESSION)
    result = []
    for title, version in VERSIONS.items():
        (rule,) = [r for r in rules if r["display_name"] == title]
        handle = rule["evaluators"][0]["structured"]["hub_ref"].split(":")[0]
        if not handle.startswith("eval_nous_development_"):
            raise ValueError("Unexpected rubric")
        commit = langsmith("api", f"commits/-/{handle}/{version}?include_model=true")
        if commit["commit_hash"] != version:
            raise ValueError("Wrong judge version")
        prompt = commit["manifest"]["kwargs"]["first"]["kwargs"]
        result.append(
            dict(
                hash=version,
                schema=prompt["schema_"],
                prompts=[
                    m["kwargs"]["prompt"]["kwargs"]["template"]
                    for m in prompt["messages"]
                ],
            )
        )
    return result


def history(row: dict[str, Any]) -> str:
    messages: list[dict[str, Any]] = [dict(type="human", content=row["question"])]
    search = FrozenSearch(row)
    for i, call in enumerate(row["attempts"]):
        uid = f"search_{i}"
        messages.extend(
            [
                dict(
                    type="ai",
                    content="",
                    tool_calls=[dict(name="search_arxiv", args=call["args"], id=uid)],
                ),
                dict(
                    type="tool",
                    name="search_arxiv",
                    tool_call_id=uid,
                    content=json.dumps(search.lookup(call["args"]), ensure_ascii=False),
                ),
            ]
        )
    messages.append(dict(type="ai", content=row["answer"]))
    return json.dumps(messages, ensure_ascii=False)


async def grade() -> None:
    require_dev()
    logging.disable(logging.CRITICAL)
    from langchain_core.messages import HumanMessage, SystemMessage
    from langsmith import tracing_context

    from src.services.agent.llm_factory import _build_chat_llm

    specs = json.loads(sys.stdin.readline())
    if [j["hash"] for j in specs] != list(VERSIONS.values()):
        raise ValueError("Rubric version drift")
    rows = [json.loads(line) for line in sys.stdin]
    model = _build_chat_llm(
        "gpt-5.4-mini",
        role_label="judge",
        max_tokens=1500,
        request_timeout=65,
        max_retries=2,
        reasoning_effort="low",
    )
    judges = []
    for n, spec in enumerate(specs):
        schema = spec["schema"]
        schema["title"] = "research_eval_" + str(n)
        schema["properties"]["reason"] = dict(
            type="string",
            description="Concise verdict justification. For each fail, identify the criterion and the specific claim or evidence gap. No private reasoning.",
        )
        schema["required"].append("reason")
        judges.append(
            model.with_structured_output(
                schema, method="json_schema", strict=True, include_raw=True
            )
        )
    sem = asyncio.Semaphore(4)

    async def score(row: dict[str, Any], n: int, repeat: int) -> None:
        p = specs[n]["prompts"]
        query = p[1].replace("{{sources}}", "[]").replace("{{messages}}", history(row))
        system = p[0]
        if n == 1:
            system += "\nIn this benchmark every question explicitly requests a search operation. Evaluate action_accuracy for that search using the supplied results."
        async with sem:
            result = await judges[n].ainvoke(
                [SystemMessage(content=system), HumanMessage(content=query)]
            )
        if not isinstance(result, dict):
            raise ValueError("Expected structured judge output")
        scores = result["parsed"]
        if not scores or set(scores) != set(specs[n]["schema"]["required"]):
            raise ValueError("Incomplete judge verdict")
        reason = scores.pop("reason")
        if not reason.strip() or any(
            v not in specs[n]["schema"]["properties"][k]["enum"]
            for k, v in scores.items()
        ):
            raise ValueError("Invalid verdict")
        print(
            json.dumps(
                dict(
                    id=row["id"],
                    judge=n,
                    repeat=repeat,
                    scores=scores,
                    reason=reason,
                    model=result["raw"].response_metadata.get("model_name"),
                )
            ),
            flush=True,
        )

    jobs = [(r, n, k) for r in rows for n in range(len(specs)) for k in (1, 2)]
    random.Random(765).shuffle(jobs)
    with tracing_context(enabled=False):
        results = await asyncio.gather(
            *(score(*job) for job in jobs), return_exceptions=True
        )
        for status in results:
            if isinstance(status, BaseException):
                raise status


if __name__ == "__main__":
    if sys.argv[1:] == ["rubrics"]:
        print(json.dumps(rubrics()))
    elif sys.argv[1:] == ["grade"]:
        asyncio.run(grade())
    else:
        raise SystemExit("Expected rubrics or grade")
