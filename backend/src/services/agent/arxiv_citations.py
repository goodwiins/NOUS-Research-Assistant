"""Ground arXiv metadata in completed search results from the current turn."""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage

from src.services.agent.identity_ledger import _valid_identifier
from src.services.agent.tool_dedupe import _current_turn_message_boundary

# Only standalone metadata requests qualify. Extra instructions (including date
# filters, comparisons and writes) need the full planner and tool projection.
_TITLE_REQUEST = re.compile(
    r"(?:please +)?(?:search +arxiv +for|(?:find|look +up) +(?:on +|the +)?arxiv) +"
    r"(?:(?:the +)?paper +)?(?:titled|called|with +(?:the +)?title) +"
    r'(?:"([^"“”]+)"|“([^"“”]+)”)'
    r"(?:[.,]? +(?:give|return|show|list|include) +(?:me +)?(?:its |the )?"
    r"(?P<fields>[^.!?]+))?[.!?]?",
    re.IGNORECASE,
)
_FIELD = re.compile(
    r"(?:exact +)?title|(?:arxiv +)?(?:id|identifier)|"
    r"(?:original +)?(?:submission +)?date",
    re.IGNORECASE,
)
_PAPER_ID = re.compile(
    r"\b(?:arxiv\s*:\s*|arxiv\.org/(?:abs|pdf|html)/)?"
    r"(?P<id>\d{4}\.\d{4,5}(?:v\d+)?)\b",
    re.IGNORECASE,
)
VERIFY_TAG = "arxiv:verify"


def requested_title(text: object) -> str | None:
    if not isinstance(text, str) or len(text) > 512 or not text.isprintable():
        return None
    match = _TITLE_REQUEST.fullmatch(text.strip())
    if not match:
        return None
    fields = match["fields"]
    if fields and not all(
        _FIELD.fullmatch(field.strip())
        for field in re.split(r", *(?:and +)?| +and +", fields, flags=re.IGNORECASE)
    ):
        return None
    title = (match[1] or match[2]).strip()
    if not title or "\\" in title:
        return None
    return title


def _title_key(title: str) -> str:
    return " ".join(unicodedata.normalize("NFC", title).casefold().split())


def exact_title_answer(messages: list[BaseMessage]) -> AIMessage | None:
    """Answer our direct title call from one record, never a similar title."""
    if len(messages) < 3:
        return None
    human, call, result = messages[-3:]
    if (
        human.type != "human"
        or not isinstance(call, AIMessage)
        or not isinstance(result, ToolMessage)
        or len(call.tool_calls) != 1
        or call.tool_calls[0]["name"] != "search_arxiv"
        or call.tool_calls[0]["id"] != result.tool_call_id
        or result.status != "success"
        or not result.tool_call_id.startswith("direct_search_arxiv_")
    ):
        return None
    title = requested_title(human.content)
    if not title or call.tool_calls[0]["args"].get("query") != f'ti:"{title}"':
        return None
    from src.services.agent.runtime_context import iter_arxiv_papers

    matches = [
        p
        for p in iter_arxiv_papers(messages[-3:])
        if isinstance(p.get("title"), str)
        and _title_key(p["title"]) == _title_key(title)
    ]
    if len(matches) != 1:
        return AIMessage(
            content="I couldn’t verify a unique exact title in the arXiv results."
        )
    record = matches[0]
    paper_id = _valid_identifier("arxiv", record.get("id"))
    try:
        submitted = datetime.fromisoformat(str(record.get("published"))).date()
    except ValueError:
        submitted = None
    if not paper_id or not submitted:
        return AIMessage(
            content="I couldn’t verify the arXiv ID and submission date for this title."
        )
    # The provider title is untrusted. Keep it on one line and escape Markdown.
    label = re.sub(
        r"([\\`*_{}\[\]()<>!|~])", r"\\\1", " ".join(record["title"].split())
    )
    return AIMessage(
        content=f"{label}\n\narXiv ID: {paper_id}\n\nOriginal submission date: {submitted}"
    )


def search_ids(messages: list[BaseMessage]) -> set[str] | None:
    """None means this turn has no arXiv search. Empty means no usable hits."""
    turn = messages[_current_turn_message_boundary(messages) + 1 :]
    if not any(
        isinstance(m, AIMessage)
        and any(c["name"] == "search_arxiv" for c in m.tool_calls)
        for m in turn
    ):
        return None
    from src.services.agent.runtime_context import iter_arxiv_papers

    ids: set[str] = set()
    for paper in iter_arxiv_papers(turn):
        paper_id = _valid_identifier("arxiv", paper.get("id"))
        if paper_id and isinstance(paper.get("title"), str) and paper["title"].strip():
            ids.update((paper_id, paper_id.partition("v")[0]))
    return ids


def check_citations(response: AIMessage, ids: set[str]) -> AIMessage:
    """Allow a bare identifier or the specific revision returned by the tool."""
    text = str(response.content)
    for match in _PAPER_ID.finditer(text):
        paper_id = match["id"].lower()
        # A bare decimal with no possible YYMM prefix is not a citation.
        if match[0] == match["id"] and not 1 <= int(paper_id[2:4]) <= 12:
            continue
        if paper_id not in ids:
            text = (
                "I couldn’t verify all the cited arXiv IDs against the search results."
            )
            break
    return response.model_copy(
        update={
            "content": text,
            "response_metadata": {**response.response_metadata, "arxiv_checked": True},
        }
    )
