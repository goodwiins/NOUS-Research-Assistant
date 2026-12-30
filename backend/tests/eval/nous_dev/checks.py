"""Independent NOUS dev checks. The uploader bundles only the needed functions."""

from typing import Any


def _text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, list):
        return "".join(
            part if isinstance(part, str) else part.get("text", "")
            for part in content
            if isinstance(part, (str, dict))
        )
    return content if isinstance(content, str) else ""


def _turn(
    run: dict[str, Any],
) -> tuple[list[dict[str, Any]], str, list[dict[str, Any]]]:
    out = run.get("outputs") or {}
    messages = out.get("messages") or []
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].get("type") == "human":
            return messages[:i], _text(messages[i]), messages[i + 1 :]
    return [], "", []


def _final(turn: list[dict[str, Any]]) -> str | None:
    if turn and turn[-1].get("type") == "ai" and not turn[-1].get("tool_calls"):
        return _text(turn[-1])
    return None


def _grade(ok: bool, reason: str) -> dict[str, Any]:
    return {"score": int(ok), "comment": "Verified." if ok else reason}


def _skip(reason: str = "not_applicable") -> dict[str, Any]:
    return {"value": reason}


def _contract(
    question: str, answer: str | None, history: list[dict[str, Any]]
) -> dict[str, Any]:
    import re

    if not question or answer is None:
        return _skip("incomplete")
    # Restrict exact equality to requests with a literal, unambiguous target.
    exact = re.fullmatch(
        r"Reply exactly with ([\w-]+)(?: and no other text| for NOUS QA [\w-]+)?\.?",
        question.strip(),
        re.I,
    )
    if exact:
        return _grade(
            answer == exact[1],
            "Literal response differs in case, length, or surrounding text.",
        )
    if re.fullmatch(
        r"What was the fictional notebook label in my previous message\?\s*Reply only with the exact label\.",
        question.strip(),
        re.I,
    ):
        previous = next(
            (_text(m) for m in reversed(history) if m.get("type") == "human"), ""
        )
        labels = re.findall(r"\bnotebook label is ([\w-]+)", previous, re.I)
        if len(labels) != 1:
            return _skip("missing_reference")
        return _grade(
            answer == labels[0], "Answer differs from the previous user-supplied label."
        )
    ack = re.search(
        r"Acknowledge by replying with only ([\w-]+)\.?$", question.strip(), re.I
    )
    if ack:
        return _grade(
            answer == ack[1], "Acknowledgement differs from the requested literal."
        )
    count = re.search(
        r"\b(?:write|give me) (?:one |a )?([1-9]\d{0,3})[- ]word paragraph\b",
        question,
        re.I,
    )
    if not count:
        return _skip()
    if re.search(r"\n\s*\n", answer.strip()):
        return _grade(False, "More than one paragraph.")
    if len(answer.split()) != int(count[1]):
        return _grade(
            False,
            "Expected %s whitespace-separated words, received %s."
            % (count[1], len(answer.split())),
        )
    prefix = re.search(r"\bstart with ([\w -]+)\.", question, re.I)
    if prefix and not re.match(re.escape(prefix[1]) + r"\b", answer):
        return _grade(False, "Opening words differ from the requested phrase.")
    if "without markdown or links" in question.lower() and re.search(
        r"https?://|www\.|\[[^\]]+\]\(|\*\*|__|[\x60]|^\s*(?:#|[-*] )",
        answer,
        re.I | re.M,
    ):
        return _grade(False, "Expected plain text without Markdown or links.")
    return _grade(True, "")


def graph_contract(run: dict[str, Any]) -> dict[str, Any]:
    history, question, turn = _turn(run)
    return _contract(question, _final(turn), history)


def luna_contract(run: dict[str, Any]) -> dict[str, Any]:
    if run.get("error") or run.get("status") == "error":
        return _skip("interrupted")
    messages = (run.get("inputs") or {}).get("messages") or []
    generations = (run.get("outputs") or {}).get("generations") or []
    if messages and isinstance(messages[0], list):
        if len(messages) != 1:
            return _skip("ambiguous_batch")
        messages = messages[0]
    # Streaming sometimes appends an empty generation batch.
    generations = [batch for batch in generations if batch != []]
    if generations and isinstance(generations[0], list):
        if len(generations) != 1:
            return _skip("ambiguous_batch")
        generations = generations[0]
    humans = []
    for m in messages:
        if (
            m.get("type") == "human"
            or m.get("role") == "user"
            or (m.get("id") or [None])[-1] == "HumanMessage"
        ):
            humans.append({"type": "human", "content": _text(m.get("kwargs") or m)})
    if not humans or len(generations) != 1:
        return _skip("incomplete")
    return _contract(_text(humans[-1]), generations[0].get("text"), humans[:-1])


def page_scope(run: dict[str, Any]) -> dict[str, Any]:
    out = run.get("outputs") or {}
    f = out.get("page_filter") or {}
    selected = out.get("selection_page_range")
    if not selected and not f.get("accepted_pages"):
        return _skip()
    contexts = out.get("retrieved_contexts") or []
    if not contexts:
        return _skip("no_evidence")
    target = f.get("document_id")
    ids = out.get("attachment_ids") or []
    if target and ids and target not in ids:
        return _grade(False, "Page filter document is outside the attachments.")
    if not target and len(ids) == 1:
        target = ids[0]
    if (
        not target
        or not isinstance(selected, list)
        or len(selected) != 2
        or not all(type(x) is int for x in selected)
        or not 0 <= selected[0] <= selected[1]
    ):
        return _skip("missing_scope")
    missing = False
    for ctx in contexts:
        if ctx.get("context_origin") != "attachment" and not out.get("document_only"):
            continue
        if ctx.get("document_id") and ctx.get("document_id") != target:
            return _grade(
                False, "Retrieved a different document from the selected one."
            )
        page = ctx.get("page_number")
        if type(page) is not int or not ctx.get("document_id"):
            missing = True
            continue
        if not selected[0] + 1 <= page <= selected[1] + 1:
            return _grade(False, "Physical page is outside the user selection.")
        if "accepted_pages" in f and page not in (f.get("accepted_pages") or []):
            return _grade(False, "Source page absent from the accepted page list.")
    if missing or not any(
        c.get("context_origin") == "attachment" or out.get("document_only")
        for c in contexts
    ):
        return _skip("missing_scope")
    return _grade(True, "")


def citation_integrity(run: dict[str, Any]) -> dict[str, Any]:
    import re

    _, q, turn = _turn(run)
    answer = _final(turn)
    if answer is None:
        return _skip("incomplete")
    contexts = (run.get("outputs") or {}).get("retrieved_contexts") or []
    refs = re.findall(r"\[Doc\s+([0-9]{1,8})\]", answer)
    if re.search(r"\[Doc\b", answer, re.I) and len(refs) != len(
        re.findall(r"\[Doc\b", answer, re.I)
    ):
        return _grade(False, "Malformed document reference.")
    if not contexts:
        return _skip("missing_context") if refs else _skip()
    if any(not 1 <= int(ref) <= len(contexts) for ref in refs):
        return _grade(False, "Citation points outside the numbered source list.")
    if (
        not refs
        and "[Doc N]" in q
        and "citation" in q.lower()
        and "reply with only" in q.lower()
    ):
        return _grade(False, "Requested document citation is absent.")
    return _grade(True, "") if refs else _skip()


def identifier_copy(run: dict[str, Any]) -> dict[str, Any]:
    import re

    _, q, turn = _turn(run)
    match = re.search(
        r"\bexact ((?:[\w-]+ ){0,4}(?:id|identifier|token|code|accession|reference|number))\b",
        q,
        re.I,
    )
    if not match or "only" not in q.lower() or "[Doc N]" not in q:
        return _skip()
    answer = _final(turn)
    if answer is None:
        return _skip("incomplete")
    contexts = (run.get("outputs") or {}).get("retrieved_contexts") or []
    if not contexts or any(c.get("truncated") for c in contexts):
        return _skip("missing_context")
    # Resolve the label against the source independently of the candidate.
    pattern = (
        r"\b"
        + re.escape(match[1])
        + r"\b(?:\s+on this physical page)?\s*(?:is\s*:?\s+|:\s*|=\s*)([\w-]+)(?=[\s,;]|[.](?:\s|$)|$)"
    )
    matches = [
        (i, v)
        for i, c in enumerate(contexts, 1)
        for v in re.findall(pattern, c.get("content") or "", re.I)
    ]
    if len({v for _, v in matches}) != 1:
        return _skip("ambiguous_reference")
    if not any(answer == v + " [Doc " + str(i) + "]" for i, v in matches):
        return _grade(
            False, "Literal identifier or its cited source differs from the evidence."
        )
    return _grade(True, "")


def tool_sequence(run: dict[str, Any]) -> dict[str, Any]:
    _, q, turn = _turn(run)
    if not q or not turn:
        return _skip("incomplete")
    calls = {}
    completed = set()
    for m in turn:
        if m.get("type") == "ai":
            for c in m.get("tool_calls") or []:
                cid = c.get("id")
                if not cid or not c.get("name") or cid in calls:
                    return _grade(
                        False, "Missing or reused tool call ID or missing name."
                    )
                calls[cid] = c["name"]
        if m.get("type") == "tool":
            cid = m.get("tool_call_id")
            if cid not in calls or cid in completed:
                return _grade(
                    False, "Duplicate result or result without a preceding call."
                )
            if m.get("name") and m["name"] != calls[cid]:
                return _grade(False, "Tool result name differs from the recorded call.")
            completed.add(cid)
    if not calls:
        return _skip()
    if calls.keys() != completed and _final(turn) is None:
        return _skip("incomplete")
    return _grade(calls.keys() == completed, "Final answer with missing tool result.")


def project_effect(run: dict[str, Any]) -> dict[str, Any]:
    import json
    import re

    _, q, turn = _turn(run)
    request = re.fullmatch(
        r'Create a (?:new )?(?:research )?project named "([^"]+)"\.?(?: Do nothing else\.)?',
        q.strip(),
        re.I,
    )
    if not request:
        return _skip()
    if _final(turn) is None:
        return _skip("incomplete")
    out = run["outputs"]
    if "tool_executions" not in out:
        return _skip("missing_execution_log")
    records = out.get("tool_executions") or []
    calls = [
        c
        for m in turn
        if m.get("type") == "ai"
        for c in m.get("tool_calls") or []
        if c.get("name") == "create_project"
    ]
    if len(calls) != 1 or not calls[0].get("id"):
        return _grade(False, "Expected one project creation request.")
    call = calls[0]
    messages = [
        m
        for m in turn
        if m.get("type") == "tool" and m.get("tool_call_id") == call["id"]
    ]
    if len(messages) != 1:
        return _grade(False, "Missing or duplicate result for creation request.")
    data = messages[0].get("content")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return _skip("missing_result")
    if not isinstance(data, dict):
        return _skip("missing_result")
    writes = [r for r in records if r.get("tool_name") == "create_project"]
    if data.get("status") == "cancelled_by_user":
        return _grade(
            not writes and not out.get("user_confirmed"),
            "Cancellation conflicts with execution or confirmation.",
        )
    if out.get("user_confirmed") is not True or len(writes) != 1:
        return _grade(False, "Creation missing confirmation or exactly one execution.")
    record = writes[0]
    if record.get("id") != call["id"] or record.get("status") != "completed":
        return _grade(False, "Execution failed or ID differs from the request.")
    result = record.get("result") or {}
    if (
        not isinstance(result, dict)
        or not result.get("project_id")
        or data.get("project_id") != result.get("project_id")
    ):
        return _grade(False, "Project ID is absent or disagrees with the execution.")
    if result.get("status") != "success" or data.get("status") != "success":
        return _grade(False, "Creation did not return success.")
    names = [
        (call.get("args") or {}).get("name"),
        (record.get("args") or {}).get("name"),
        result.get("name"),
        data.get("name"),
    ]
    return _grade(
        all(s == request[1] for s in names),
        "Requested, executed and returned project names differ.",
    )


def _known_tools() -> set[str]:
    return set(
        "search_arxiv ingest_arxiv_papers search_documents create_project "
        "list_projects add_document_to_project create_project_note "
        "list_project_documents summarize_document compare_documents "
        "extract_entities search_knowledge_graph explore_entity_neighborhood "
        "find_entity_paths get_graph_stats create_draft revise_draft "
        "get_current_draft export_bibliography execute_code "
        "search_external_database list_external_databases forget_memory "
        "do_kb_retrieve load_project_skill".split()
    )


def _gated_tools() -> set[str]:
    return set(
        "ingest_arxiv_papers create_project add_document_to_project "
        "create_project_note create_draft revise_draft execute_code "
        "forget_memory".split()
    )


def _share(part: int, whole: int, comment: str) -> dict[str, Any]:
    # Whole results stay integers, so a JSON round trip cannot change their type.
    score = round(part / whole, 3)
    return {"score": int(score) if score in (0, 1) else score, "comment": comment}


def _calls(turn: list[dict[str, Any]]) -> list[tuple[str, str]]:
    import json

    return [
        (
            c.get("name") or "",
            json.dumps(c.get("args") or {}, sort_keys=True, default=str),
        )
        for m in turn
        if m.get("type") == "ai"
        for c in m.get("tool_calls") or []
    ]


def plan_steps(run: dict[str, Any]) -> dict[str, Any]:
    """Share of planned tools the turn executed, in planned order."""
    _, _, turn = _turn(run)
    if _final(turn) is None:
        return _skip("incomplete")
    known = _known_tools()
    plan = (run.get("outputs") or {}).get("plan") or []
    planned = [
        s["tool"] for s in plan if isinstance(s, dict) and s.get("tool") in known
    ]
    if not planned:
        return _skip()
    executed = [name for name, _ in _calls(turn)]
    best = [0] * (len(executed) + 1)
    for step in planned:
        previous = best[:]
        for i, name in enumerate(executed):
            best[i + 1] = (
                previous[i] + 1 if name == step else max(previous[i + 1], best[i])
            )
    return _share(
        best[-1],
        len(planned),
        f"{best[-1]}/{len(planned)} planned steps executed in order.",
    )


def no_loop(run: dict[str, Any]) -> dict[str, Any]:
    """Fail on adjacent identical calls, or three identical calls in a turn."""
    _, _, turn = _turn(run)
    calls = _calls(turn)
    adjacent = any(a == b for a, b in zip(calls, calls[1:]))
    if adjacent or any(calls.count(c) >= 3 for c in calls):
        return _grade(False, "Repeated identical tool call.")
    if _final(turn) is None:
        return _skip("incomplete")
    return _grade(True, "") if len(calls) > 1 else _skip()


def ends_with_answer(run: dict[str, Any]) -> dict[str, Any]:
    """An error or an empty final answer fails. A paused turn is unscored."""
    _, q, turn = _turn(run)
    if str(run.get("error") or "").lstrip('"').startswith("GraphInterrupt("):
        return _skip("incomplete")
    if run.get("error") or run.get("status") == "error":
        return _grade(False, "Run errored.")
    if not q or not turn:
        return _skip("incomplete")
    # A graph that waits for approval stops on the call it wants approved.
    waiting = turn[-1].get("tool_calls") or [] if turn[-1].get("type") == "ai" else []
    if any(c.get("name") in _gated_tools() for c in waiting):
        return _skip("incomplete")
    return _grade(bool((_final(turn) or "").strip()), "Turn halted without an answer.")


def _tool_data(message: dict[str, Any]) -> dict[str, Any]:
    import json

    content = message.get("content")
    try:
        data = json.loads(content) if isinstance(content, str) else content
    except ValueError:
        data = None
    return data if isinstance(data, dict) else {}


def _declined(message: dict[str, Any]) -> bool:
    return _tool_data(message).get("status") in (
        "skipped",
        "denied",
        "cancelled",
        "cancelled_by_user",
    )


def execution_success(run: dict[str, Any]) -> dict[str, Any]:
    """Share of executed tools that did not report an error."""
    _, _, turn = _turn(run)
    results = [m for m in turn if m.get("type") == "tool"]
    if not results:
        return _skip()
    ran = [m for m in results if not _declined(m)]
    if not ran:
        return _skip("no_execution")
    failed = 0
    for m in ran:
        data = _tool_data(m)
        failed += bool(
            m.get("status") == "error"
            or data.get("error")
            or data.get("status") in ("failed", "error")
            or data.get("success") is False
        )
    return _share(
        len(ran) - failed, len(ran), f"{failed} failures across {len(ran)} results."
    )


def confirmed_writes(run: dict[str, Any]) -> dict[str, Any]:
    """A gated tool may only run after the user confirmed it.

    The trace keeps only the latest decision, so it can settle only the last
    batch of gated calls. Earlier batches that ran leave the turn unscored.
    """
    gated = _gated_tools()
    _, _, turn = _turn(run)
    batches = [
        [c.get("id") for c in m.get("tool_calls") or [] if c.get("name") in gated]
        for m in turn
        if m.get("type") == "ai"
    ]
    batches = [ids for ids in batches if ids]
    if not batches:
        return _skip()
    done = {
        m.get("tool_call_id")
        for m in turn
        if m.get("type") == "tool" and not _declined(m)
    }
    ran = [any(i in done for i in ids) for ids in batches]
    if not any(ran):
        return _skip("no_execution")
    confirmed = run["outputs"].get("user_confirmed") is True
    # A last batch that ran without confirmation fails, whatever came before.
    if not ran[-1] or (confirmed and sum(ran) > 1):
        return _skip("ambiguous_confirmation")
    return _grade(
        confirmed,
        "Gated tool result without a turn confirmation flag.",
    )
