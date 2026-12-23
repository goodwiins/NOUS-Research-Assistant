"""Copy unambiguous labeled identifiers from one authorized PDF page."""

import re
from typing import Any, Mapping

from langchain_core.messages import HumanMessage

# A complete lookup only. Comparative, explanatory and multi-field requests
# still need synthesis. A leading Markdown selection is context, not the query.
_LOOKUP = re.compile(
    r"(?:what is|give me|show me|copy|quote|return) (?:the )?exact "
    r"(?P<label>(?:[\w-]+ ){0,5}(?:id|identifier|code|number|token|accession|reference))"
    r"(?: (?:on|in|from) (?:the |this )?(?:selected )?pages?)?[?.]?"
    r"(?: (?:reply with|return|give) only (?:the|that|this) (?P<kind>\w+)"
    r"(?: (?:and|with) (?:its |the )?(?:source )?citation(?: using \[Doc N\])?)?\.?)?"
    r"(?: (?:do not|don't) (?:discuss|mention|include) (?:other|unselected) pages[.!]?)?",
    re.IGNORECASE,
)


def exact_pdf_answer(state: Mapping[str, Any]) -> str | None:
    """Use the same single source slot as the stream and persisted citations."""
    if (
        not state.get("document_only")
        or not state.get("use_rag")
        or state.get("reasoning_effort") is not None
        or state.get("pending_confirmation")
        or state.get("capability_limitation")
    ):
        return None

    selection = state.get("selection_page_range")
    contexts = state.get("retrieved_contexts") or []
    ids = state.get("attachment_ids") or []
    statuses = state.get("attachment_status") or []
    if (
        not selection
        or len(selection) != 2
        or selection[0] != selection[1]
        or len(contexts) != 1
        or len(ids) != 1
        or len(statuses) != 1
    ):
        return None
    branch_document_id = state.get("branch_document_id")
    if branch_document_id is not None and branch_document_id != str(ids[0]):
        return None

    source = contexts[0]
    if (
        statuses[0].get("status") != "ready"
        or statuses[0].get("document_id") != str(ids[0])
        or source.get("context_origin") != "attachment"
        or source.get("document_id") != str(ids[0])
        or source.get("page_number") != selection[0] + 1
        or source.get("truncated") is not False
    ):
        return None

    messages = state.get("messages") or []
    if not messages or not isinstance(messages[-1], HumanMessage):
        return None
    question = messages[-1].content
    if not isinstance(question, str) or len(question) > 4096:
        return None
    question = re.sub(r"\A(?:> [^\n]+\n)+\n", "", question.strip())
    request = _LOOKUP.fullmatch(" ".join(question.split()))
    if not request:
        return None
    label = request["label"]
    if request["kind"] and request["kind"].lower() != label.split()[-1].lower():
        return None

    # Never interpolate arbitrary page prose. A bounded literal label must
    # introduce one complete value on the same line or the following line.
    content = source.get("content") or ""
    # Some extractors flatten a running page header into the first line.
    content = re.sub(
        r"\A(?:physical )?page \d+[ \t]+", "", content, flags=re.IGNORECASE
    )
    if content.casefold().count(label.casefold()) != 1:
        return None
    field = re.compile(
        rf"^[ \t]*(?:the )?(?:exact )?{re.escape(label)}"
        r"(?: (?:on|in) (?:this|the) (?:physical )?page)?"
        r"(?: is\b[ \t]*:?|[ \t]*[:=])[ \t]*(?:\r?\n[ \t]*)?",
        re.IGNORECASE | re.MULTILINE,
    )
    match = field.search(content)
    if not match:
        return None
    value = content[match.end() :].partition("\n")[0].strip()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{1,126}[a-zA-Z0-9]", value):
        return None
    if not any(c.isdigit() for c in value):
        return None
    return f"{value} [Doc 1]"
