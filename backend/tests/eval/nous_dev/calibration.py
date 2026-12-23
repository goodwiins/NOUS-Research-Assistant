"""Small labeled counterexamples for checking evaluators without running tools."""

from copy import deepcopy
from typing import Any, Iterator


def message(kind: str, content: Any = "", **data: Any) -> dict[str, Any]:
    return dict(type=kind, content=content, **data)


def graph(q: str, a: str, **out: Any) -> dict[str, Any]:
    return {"outputs": dict(messages=[message("human", q), message("ai", a)], **out)}


def chat(q: str, a: str) -> dict[str, Any]:
    human = dict(id=["langchain", "HumanMessage"], kwargs={"content": q})
    return {
        "inputs": {"messages": [[human]]},
        "outputs": {"generations": [[{"text": a}], []]},
    }


def examples() -> Iterator[tuple[str, str, dict[str, Any], int | str]]:
    label: int | str
    exact = "What is the exact signal token in the selected pages? Reply with only that token and its source citation using [Doc N]."
    source = dict(
        context_origin="attachment",
        page_number=2,
        document_id="paper",
        truncated=False,
        content="The exact signal token on this physical page is: Cedar-703",
    )
    pdf = graph(
        exact,
        "Cedar-703 [Doc 1]",
        retrieved_contexts=[source],
        document_only=True,
        selection_page_range=[1, 1],
        attachment_ids=["paper"],
        page_filter={"document_id": "paper", "accepted_pages": [2]},
    )
    for name, value, label in [
        ("literal", "Cedar-703 [Doc 1]", 1),
        ("truncated", "Cedar-70 [Doc 1]", 0),
        ("case", "cedar-703 [Doc 1]", 0),
        ("transposed", "Cedar-730 [Doc 1]", 0),
        ("added", "Cedar-7030 [Doc 1]", 0),
        ("explanation", "It is Cedar-703 [Doc 1]", 0),
        ("wrong-slot", "Cedar-703 [Doc 2]", 0),
        ("missing-source", "Cedar-703", 0),
    ]:
        r = deepcopy(pdf)
        r["outputs"]["messages"][-1]["content"] = value
        yield "identifier_copy", name, r, label
    for name, change, label in [
        (
            "ambiguous",
            dict(content="Signal token: red. Signal token: blue."),
            "ambiguous_reference",
        ),
        ("cut-source", dict(truncated=True), "missing_context"),
    ]:
        r = deepcopy(pdf)
        r["outputs"]["retrieved_contexts"][0].update(change)
        yield "identifier_copy", name, r, label
    page_cases: list[tuple[str, dict[str, Any], int | str]] = [
        ("selected", {}, 1),
        ("before", dict(page_number=1), 0),
        ("after", dict(page_number=3), 0),
        ("other-document", dict(document_id="other"), 0),
        ("unknown-page", dict(page_number=None), "missing_scope"),
    ]
    for name, change, label in page_cases:
        r = deepcopy(pdf)
        r["outputs"]["retrieved_contexts"][0].update(change)
        yield "page_scope", name, r, label
    r = deepcopy(pdf)
    r["outputs"]["page_filter"]["accepted_pages"] = [3]
    yield "page_scope", "disagree", r, 0
    for value, label in [
        ("[Doc 1]", 1),
        ("[Doc 0]", 0),
        ("[Doc 2]", 0),
        ("[Doc N]", 0),
        ("[Doc 1] [Doc 9]", 0),
        ("", 0),
    ]:
        r = deepcopy(pdf)
        r["outputs"]["messages"][-1]["content"] = "Cedar-703 " + value
        yield "citation_integrity", "ref-" + (value or "absent"), r, label
    for name, a, label in [
        ("exact", "Azul-27", 1),
        ("wrong-case", "azul-27", 0),
        ("suffix", "Azul-27.", 0),
        ("prefix", "Answer Azul-27", 0),
    ]:
        q = "Reply exactly with Azul-27 and no other text."
        yield "graph_contract", name, graph(q, a), label
        yield "luna_contract", name, chat(q, a), label
    q = "What was the fictional notebook label in my previous message? Reply only with the exact label."
    for name, a, label in [
        ("latest", "Pine-2", 1),
        ("stale", "Oak-1", 0),
        ("distractor", "Ready", 0),
    ]:
        r = graph(q, a)
        r["outputs"]["messages"][:0] = [
            message("human", "The notebook label is Oak-1."),
            message("ai", "OK"),
            message(
                "human", "For this chat only, the fictional notebook label is Pine-2."
            ),
            message("ai", "Ready"),
        ]
        yield "graph_contract", name, r, label
    yield "graph_contract", "no-history", graph(q, "Pine-2"), "missing_reference"
    q = "Write one 5-word paragraph explaining tides. Start with Ocean tides. Use plain text without Markdown or links."
    for name, a, label in [
        ("count", "Ocean tides rise and fall.", 1),
        ("short", "Ocean tides rise.", 0),
        ("long", "Ocean tides rise and fall daily.", 0),
        ("paragraphs", "Ocean tides\n\nrise and fall.", 0),
        ("opening", "Coastal tides rise and fall.", 0),
        ("markup", "Ocean tides **rise** and fall.", 0),
    ]:
        yield "luna_contract", name, chat(q, a), label
    yield (
        "luna_contract",
        "stopped",
        dict(chat(q, "Ocean tides"), error="GeneratorExit()"),
        "interrupted",
    )
    yield (
        "luna_contract",
        "open-question",
        chat("How are you?", "Fine."),
        "not_applicable",
    )
    call = message(
        "ai", tool_calls=[dict(id="a", name="create_project", args=dict(name="Test"))]
    )
    result = dict(status="success", name="Test", project_id="p")
    tool = message("tool", result, name="create_project", tool_call_id="a")
    for name, steps, label in [
        ("matched", [call, tool], 1),
        ("orphan", [tool], 0),
        ("out-of-order", [tool, call], 0),
        ("duplicated", [call, tool, tool], 0),
        ("duplicate-call", [call, call, tool], 0),
        ("wrong-id", [call, dict(tool, tool_call_id="other")], 0),
        ("wrong-name", [call, dict(tool, name="other")], 0),
        ("missing", [call], 0),
    ]:
        r = graph("Create a project.", "Done.")
        r["outputs"]["messages"][1:1] = steps
        yield "tool_sequence", name, r, label
    create = 'Create a new research project named "Test". Do nothing else.'
    record = dict(
        id="a",
        tool_name="create_project",
        status="completed",
        result=result,
        args=dict(name="Test"),
    )
    for name, approved, response, logs, label in [
        ("approved", True, tool, [record], 1),
        ("no-approval", False, tool, [record], 0),
        ("no-log", True, tool, [], 0),
        ("duplicate-write", True, tool, [record, record], 0),
        ("wrong-name", True, tool, [dict(record, args=dict(name="Wrong"))], 0),
        (
            "wrong-result",
            True,
            tool,
            [dict(record, result=dict(result, project_id="q"))],
            0,
        ),
        ("failed", True, tool, [dict(record, status="failed")], 0),
        ("denied", False, dict(tool, content='{"status":"cancelled_by_user"}'), [], 1),
        (
            "write-after-denial",
            False,
            dict(tool, content='{"status":"cancelled_by_user"}'),
            [record],
            0,
        ),
    ]:
        r = graph(
            create,
            "Confirmed." if approved else "Cancelled.",
            user_confirmed=approved,
            tool_executions=logs,
        )
        r["outputs"]["messages"][1:1] = [call, response]
        yield "project_effect", name, r, label
    for metric in [
        "project_effect",
        "graph_contract",
        "tool_sequence",
        "citation_integrity",
    ]:
        yield (
            metric,
            "waiting",
            {"outputs": {"messages": [message("human", create)]}},
            "incomplete",
        )
