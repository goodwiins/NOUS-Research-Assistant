"""Ground arXiv metadata in completed search results from the current turn."""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from typing import Any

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
# Archive-style IDs are valid for reading and citing older papers. Keep
# write-tool and identity-ledger validation separate.
_ARCHIVE_ID = (
    r"(?:[a-z]{2,12}|[a-z]{1,12}-[a-z]{1,10})(?:\.[a-z]{2})?"
    r"/[0-9]{2}(?:0[1-9]|1[0-2])[0-9]{3}"
)
_PAPER_ID = re.compile(
    r"\b(?:arxiv\s*:\s*|arxiv\.org/(?:abs|pdf|html)/)?"
    rf"(?P<id>(?:\d{{4}}\.\d{{4,5}}|{_ARCHIVE_ID})(?:v\d+)?)\b",
    re.IGNORECASE,
)
VERIFY_TAG = "arxiv:verify"


def _paper_id(value: object) -> str | None:
    if (
        isinstance(value, str)
        and len(value) <= 128
        and re.fullmatch(rf"{_ARCHIVE_ID}(?:v[0-9]+)?", value, re.IGNORECASE | re.ASCII)
    ):
        return value
    return _valid_identifier("arxiv", value)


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
    paper_id = _paper_id(record.get("id"))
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
    # OpenAlex's date can be the journal's, not the day of submission to arXiv.
    date_label = (
        "Publication date (from OpenAlex)"
        if record.get("source") == "openalex"
        else "Original submission date"
    )
    content = f"{label}\n\narXiv ID: {paper_id}\n\n{date_label}: {submitted}"
    if record.get("source") == "openalex":
        # This answer skips the synthesis step that would relay the tool's
        # warning, so it says itself that arXiv did not confirm the record.
        content += (
            "\n\nThis record comes from OpenAlex's index of arXiv; "
            "arXiv's own search did not return it."
        )
    return AIMessage(content=content)


def _record_ids(papers: list[dict[str, Any]]) -> list[str]:
    return [
        identifier
        for paper in papers
        if isinstance(paper.get("title"), str)
        and paper["title"].strip()
        and (identifier := _paper_id(paper.get("id")))
    ]


def retain_search_evidence(
    messages: list[BaseMessage], replacements: list[ToolMessage]
) -> None:
    """Keep only validated IDs on the matched replacement, outside model text."""
    from src.services.agent.runtime_context import iter_arxiv_batches

    turn = messages[_current_turn_message_boundary(messages) + 1 :]
    by_id = {(m.id, m.tool_call_id): m for m in replacements if m.id}
    for original, papers in iter_arxiv_batches(turn):
        if not original.id:
            continue
        target = by_id.get((original.id, original.tool_call_id))
        if target is not None and (ids := _record_ids(papers)):
            target.artifact = {"verified_arxiv_ids": ids}


def search_ids(messages: list[BaseMessage]) -> set[str] | None:
    """None means this turn has no arXiv search. Empty means no usable hits."""
    turn = messages[_current_turn_message_boundary(messages) + 1 :]
    if not any(
        isinstance(m, AIMessage)
        and any(c["name"] == "search_arxiv" for c in m.tool_calls)
        for m in turn
    ):
        return None
    from src.services.agent.runtime_context import iter_arxiv_batches

    ids: set[str] = set()
    for result, papers in iter_arxiv_batches(turn):
        records = _record_ids(papers)
        if result.additional_kwargs.get("compacted") and isinstance(
            result.artifact, dict
        ):
            stored = result.artifact.get("verified_arxiv_ids")
            if isinstance(stored, list):
                records = [valid for item in stored[:20] if (valid := _paper_id(item))]
        for record in records:
            identifier = record.lower()
            ids.update((identifier, re.sub(r"v\d+$", "", identifier)))
    return ids


def check_citations(response: AIMessage, ids: set[str]) -> AIMessage:
    """Allow a bare identifier or the specific revision returned by the tool."""
    text = str(response.content)
    for match in _PAPER_ID.finditer(text):
        paper_id = match["id"].lower()
        # A bare decimal with no possible YYMM prefix is not a citation.
        if (
            "/" not in paper_id
            and match[0] == match["id"]
            and not 1 <= int(paper_id[2:4]) <= 12
        ):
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


_DOUBLE_QUOTE = re.compile(r'"([^"“”]+)"|“([^"“”]+)”')


def _verbatim_line(line: str, abstracts: dict[str, str]) -> bool:
    """One cited paper per line. Never borrow a quote from another hit."""
    identifiers = {m["id"].lower() for m in _PAPER_ID.finditer(line)}
    if not identifiers:
        return not any(mark in line for mark in '"“”')
    if len(identifiers) != 1:
        return False
    abstract = abstracts.get(identifiers.pop(), "")
    quotes = list(_DOUBLE_QUOTE.finditer(line))
    unmatched = _DOUBLE_QUOTE.sub("", line)
    if not quotes or any(mark in unmatched for mark in '"“”'):
        return False
    for match in quotes:
        quote = " ".join((match[1] or match[2]).split())
        if not quote or quote not in abstract:
            return False
    return True


def check_reader_quotes(response: AIMessage, messages: list[BaseMessage]) -> AIMessage:
    """Check the reader's evidence against its paired, successful search."""
    from src.services.agent.runtime_context import iter_arxiv_papers

    text = response.text
    if not _PAPER_ID.search(text) and not any(mark in text for mark in '"“”'):
        # A no-evidence answer (or the existing ID rejection) verifies no quotes.
        return response

    abstracts: dict[str, str] = {}
    for paper in iter_arxiv_papers(messages):
        identifier = _paper_id(paper.get("id"))
        abstract = paper.get("abstract")
        if not identifier or not isinstance(abstract, str):
            continue
        key = identifier.lower()
        body = " ".join(abstract.split())
        for alias in {key, re.sub(r"v\d+$", "", key)}:
            # Conflicting revisions cannot support an ambiguous bare ID.
            abstracts[alias] = body if abstracts.get(alias, body) == body else ""

    verified = all(_verbatim_line(line, abstracts) for line in text.splitlines())
    if not verified:
        text = "I couldn’t verify the quotations against the cited arXiv abstracts."
    return response.model_copy(
        update={
            "content": text,
            "response_metadata": {
                **response.response_metadata,
                "arxiv_quotes_verified": verified,
            },
        }
    )
