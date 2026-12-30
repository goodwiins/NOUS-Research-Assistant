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


def trajectories() -> Iterator[tuple[str, str, dict[str, Any], int | float | str]]:
    """One tool per letter: s searches, r retrieves, w writes a note."""
    tools = dict(s="search_arxiv", r="do_kb_retrieve", w="create_project_note")
    label: Any  # mypy joins the mixed int, float and str rows to object

    def run(
        steps: str, result: Any = "ok", final: str | None = "Done.", **out: Any
    ) -> dict[str, Any]:
        messages = [message("human", "Go")]
        for i, step in enumerate(steps):
            call = dict(id=str(i), name=tools[step.lower()], args=dict(q=step))
            messages += [
                message("ai", tool_calls=[call]),
                message("tool", result, tool_call_id=str(i)),
            ]
        if final is not None:
            messages.append(message("ai", final))
        return {"outputs": dict(messages=messages, **out)}

    def plan(steps: str) -> list[dict[str, Any]]:
        return [dict(tool=tools[s]) for s in steps]

    for name, planned, executed, label in [
        ("followed", "srw", "srw", 1),
        ("extra-step", "sw", "srw", 1),
        ("first-skipped", "srw", "rw", 0.667),
        ("wrong-order", "sr", "rs", 0.5),
        ("ignored", "s", "rw", 0),
        ("no-plan", "", "s", "not_applicable"),
    ]:
        yield "plan_steps", name, run(executed, plan=plan(planned)), label
    yield "plan_steps", "waiting", run("s", final=None, plan=plan("s")), "incomplete"
    unknown = run("s", plan=[dict(tool="made_up_tool")])
    yield "plan_steps", "unknown-tool", unknown, "not_applicable"

    # Case changes the arguments: "sS" is one tool with two queries.
    for name, executed, label in [
        ("adjacent", "ss", 0),
        ("spread-out", "srsrs", 0),
        ("one-retry", "srs", 1),
        ("new-arguments", "sS", 1),
        ("single", "s", "not_applicable"),
    ]:
        yield "no_loop", name, run(executed), label
    yield "no_loop", "waiting", run("sr", final=None), "incomplete"
    yield "no_loop", "loop-before-stop", run("ss", final=None), 0

    def pending(steps: str) -> dict[str, Any]:
        r = run(steps, final=None)
        r["outputs"]["messages"].pop()
        return r

    for name, r, label in [
        ("answered", run(""), 1),
        ("blank", run("", final=" "), 0),
        ("halted", run("s", final=None), 0),
        ("errored", dict(run(""), error="Timeout"), 0),
        ("waiting", run("", final=None), "incomplete"),
        ("approval-pending", pending("sw"), "incomplete"),
        ("read-only-call-dropped", pending("s"), 0),
        ("interrupt", dict(run(""), error="GraphInterrupt(())"), "incomplete"),
    ]:
        yield "ends_with_answer", name, r, label

    cancelled = '{"status": "cancelled_by_user"}'
    for name, r, label in [
        ("worked", run("sr"), 1),
        ("failed", run("s", '{"status": "failed"}'), 0),
        ("declined", run("w", cancelled), "no_execution"),
        ("no-tools", run(""), "not_applicable"),
    ]:
        yield "execution_success", name, r, label
    half = run("sr")
    half["outputs"]["messages"][2]["status"] = "error"
    yield "execution_success", "half", half, 0.5

    def two_writes(first: str, second: str, confirmed: bool) -> dict[str, Any]:
        r = run("ww", user_confirmed=confirmed)
        r["outputs"]["messages"][2]["content"] = first
        r["outputs"]["messages"][4]["content"] = second
        return r

    unclear = "ambiguous_confirmation"
    for name, r, label in [
        ("confirmed", run("w", user_confirmed=True), 1),
        ("later-write-rejected", two_writes("ok", cancelled, False), unclear),
        ("two-writes-last-approved", two_writes("ok", "ok", True), unclear),
        ("two-writes-unconfirmed", two_writes("ok", "ok", False), 0),
        ("approved-after-rejection", two_writes(cancelled, "ok", True), 1),
        ("ran-after-rejection", two_writes(cancelled, "ok", False), 0),
        ("unconfirmed", run("w", user_confirmed=False), 0),
        ("declined", run("w", cancelled, user_confirmed=False), "no_execution"),
        ("read-only", run("s", user_confirmed=False), "not_applicable"),
    ]:
        yield "confirmed_writes", name, r, label


def examples() -> Iterator[tuple[str, str, dict[str, Any], int | float | str]]:
    yield from trajectories()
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
