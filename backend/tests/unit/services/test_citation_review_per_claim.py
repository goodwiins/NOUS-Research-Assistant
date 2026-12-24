"""Per-claim citation review.

A three-paper draft was blocked because the verifier judged 14-15 claims at
once against one 8,000-character excerpt chosen with all of them pooled into a
single query. Claims the papers do support were missing from that excerpt, and
one missing claim made the whole paper ``major``.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Callable
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.models.document import Document
from src.services.research.citation_verification_service import (
    CitationVerificationService,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_MODULE = "src.services.research.citation_verification_service"
_CLAIMS_HEADING = "\n\n## Claims attributed to this source\n"
Decide = Callable[[str, str], "tuple[str, str] | None"]


class _Judge:
    """A verifier model whose answer depends only on what it is shown.

    ``decide(claim, source)`` returns ``(verdict, quote)``, or ``None`` to
    leave that claim out of the response.
    """

    def __init__(self, decide: Decide) -> None:
        self.decide = decide
        self.calls: list[tuple[str, list[str]]] = []

    def build(self, **_kwargs: Any) -> MagicMock:
        llm = MagicMock()
        llm.with_structured_output.side_effect = lambda schema, **_kw: MagicMock(
            ainvoke=AsyncMock(
                side_effect=lambda messages: self._answer(schema, messages)
            )
        )
        return llm

    def _answer(self, schema: Any, messages: list[dict[str, str]]) -> Any:
        source, listing = messages[1]["content"].split(_CLAIMS_HEADING)
        claims = [re.sub(r"^\d+\. ", "", line) for line in listing.split("\n")]
        self.calls.append((source, claims))
        judged = []
        for number, claim in enumerate(claims, 1):
            answer = self.decide(claim, source)
            if answer is not None:
                verdict, quote = answer
                judged.append(
                    {
                        "claim": number,
                        "verdict": verdict,
                        "quote": quote,
                        "evidence": "Reasoning.",
                    }
                )
        return schema.model_validate({"claims": judged})


def _document(text: str | None, summary: str | None = None) -> MagicMock:
    document = MagicMock(spec=Document)
    document.id = uuid4()
    document.title = ""  # no title: the identity check makes no network call
    document.document_metadata = {}
    document.content_summary = summary
    document.content_text = text
    return document


async def _review(
    judge: _Judge, draft: str, document: MagicMock, **kwargs: Any
) -> dict[str, Any]:
    with patch(f"{_MODULE}.build_lightweight_llm", side_effect=judge.build):
        return await CitationVerificationService(
            AsyncMock(), **kwargs
        ).verify_draft_citations(draft, [document])


# Thirty dense paragraphs sharing the vocabulary of every claim but one.
_TOPICS = [f"topic{index}" for index in range(14)]
_DECOYS = "\n\n".join(
    f"Paragraph {index} surveys permutation clustering consistency "
    + " ".join(_TOPICS)
    + " across retrieval orders. "
    + "Filler prose about unrelated background material. " * 13
    for index in range(30)
)
_FACT = "We report Substring Exact Match following prior work."
_FACT_CLAIM = "Answers are scored with Substring Exact Match [Doc 1]."
# As in a real paper, the fact sits inside a full paragraph, so it cannot slip
# into whatever budget the higher-ranked passages leave over.
_LONG_TEXT = (
    f"[Page 1]\n{_DECOYS}\n[Page 9]\n{_FACT} "
    + "Ordinary evaluation prose with nothing relevant. " * 16
)
_POOLED_DRAFT = "\n".join(
    [
        f"Permutation clustering consistency covers {topic} retrieval orders [Doc 1]."
        for topic in _TOPICS
    ]
    + [_FACT_CLAIM]
)


def _supported_by(phrases: dict[str, str]) -> Decide:
    """``exact`` only when the sentence backing the claim is really shown."""

    def decide(claim: str, source: str) -> tuple[str, str]:
        for key, sentence in phrases.items():
            if key in claim:
                return ("exact", sentence) if sentence in source else ("not_found", "")
        return "exact", "surveys permutation clustering consistency topic0"

    return decide


async def test_supported_claim_is_not_blocked_by_its_neighbours_passages() -> None:
    judge = _Judge(_supported_by({"Substring Exact Match": _FACT}))

    result = await _review(judge, _POOLED_DRAFT, _document(_LONG_TEXT))

    assert result["verdicts"][0]["verdict"] == "exact"
    # Its own passages carried it: the first prompt listing the claim has them.
    source = next(source for source, claims in judge.calls if _FACT_CLAIM in claims)
    assert _FACT in source


async def test_passages_are_judged_in_small_bounded_groups() -> None:
    judge = _Judge(_supported_by({"Substring Exact Match": _FACT}))

    await _review(judge, _POOLED_DRAFT, _document(_LONG_TEXT))

    assert [len(claims) for _source, claims in judge.calls] == [4, 4, 4, 3]
    assert all(len(source) < 8_400 for source, _claims in judge.calls)


async def test_not_found_claim_is_searched_in_the_whole_text_before_blocking() -> None:
    # No shared words, so lexical selection cannot pick this passage.
    fact = "Shuffling inputs barely moves scores."
    claim = "Permutation clustering consistency makes outcomes robust [Doc 1]."
    text = f"[Page 1]\n{_DECOYS}\n[Page 9]\n{fact}"
    judge = _Judge(_supported_by({"outcomes robust": fact}))

    result = await _review(
        judge,
        f"Permutation clustering consistency covers topic1 [Doc 1].\n{claim}",
        _document(text),
    )

    entry = result["verdicts"][0]
    assert entry["verdict"] == "exact"
    assert [claims for _source, claims in judge.calls][1:] == [[claim]]
    assert entry["claims"][1]["evidence"] == fact
    assert entry["claims"][1]["page_number"] == 9


async def test_review_separates_not_found_from_contradicted_claims() -> None:
    wrong = "Permutation clustering consistency fails on topic1 [Doc 1]."
    absent = "Permutation clustering consistency won an award [Doc 1]."
    fine = "Permutation clustering consistency covers topic2 [Doc 1]."
    quote = "surveys permutation clustering consistency topic0"

    def decide(claim: str, _source: str) -> tuple[str, str]:
        if claim == wrong:
            return "contradicted", quote
        return ("not_found", "") if claim == absent else ("exact", quote)

    judge = _Judge(decide)
    result = await _review(
        judge, "\n".join([wrong, absent, fine]), _document(_LONG_TEXT)
    )

    entry = result["verdicts"][0]
    assert entry["verdict"] == "major"
    assert [(c["text"], c["verdict"]) for c in entry["claims"]] == [
        (wrong, "contradicted"),
        (absent, "not_found"),
        (fine, "exact"),
    ]
    # Only the claim that was not found is worth a second search.
    assert [claims for _source, claims in judge.calls][1:] == [[absent]]
    # A supported sentence is not reported as unsupported because of the others.
    assert [c["support_status"] for c in result["claims"]] == [
        "major",
        "major",
        "exact",
    ]


async def test_claim_the_model_skips_is_unverified_not_passed() -> None:
    skipped = "Permutation clustering consistency covers topic1 [Doc 1]."
    judge = _Judge(
        lambda claim, _source: (
            None
            if claim == skipped
            else ("exact", "surveys permutation clustering consistency topic0")
        )
    )

    result = await _review(
        judge,
        f"{skipped}\nPermutation clustering consistency covers topic2 [Doc 1].",
        _document(_LONG_TEXT),
    )

    entry = result["verdicts"][0]
    assert entry["verdict"] == "unverified"
    assert [c["verdict"] for c in entry["claims"]] == ["unverified", "exact"]
    assert len(judge.calls) == 2  # asked again against the whole text


async def test_outage_stops_the_document_and_is_never_reported_as_major() -> None:
    def decide(_claim: str, _source: str) -> tuple[str, str]:
        raise RuntimeError("provider down")

    judge = _Judge(decide)
    result = await _review(judge, _FACT_CLAIM, _document(_LONG_TEXT))

    assert result["verdicts"][0]["verdict"] == "unverified"
    assert len(judge.calls) == 1


async def test_failed_full_text_search_keeps_a_grounded_minor_verdict() -> None:
    summary = "The method clusters hidden states across retrieval orders."

    def decide(_claim: str, source: str) -> tuple[str, str]:
        if summary in source:
            return "minor", summary
        raise RuntimeError("provider down")

    result = await _review(
        _Judge(decide), _FACT_CLAIM, _document(_LONG_TEXT, summary=summary)
    )

    entry = result["verdicts"][0]
    assert (entry["verdict"], entry["location"]) == ("minor", "document summary")


async def test_revoked_access_cancels_the_groups_still_running() -> None:
    started = 0
    finished = 0

    class _SlowJudge(_Judge):
        def build(self, **_kwargs: Any) -> MagicMock:
            async def ainvoke(_messages: Any) -> None:
                nonlocal finished
                await asyncio.sleep(0.05)
                finished += 1

            llm = MagicMock()
            llm.with_structured_output.return_value = MagicMock(ainvoke=ainvoke)
            return llm

    async def recheck() -> None:
        nonlocal started
        started += 1
        if started == 2:
            raise ValueError("Draft actor is unavailable")

    with pytest.raises(ValueError, match="Draft actor is unavailable"):
        await _review(
            _SlowJudge(lambda _claim, _source: None),
            _POOLED_DRAFT,
            _document(_LONG_TEXT),
            before_provider_call=recheck,
        )
    await asyncio.sleep(0.1)
    assert finished == 0


async def test_document_evidence_comes_from_a_grounded_claim() -> None:
    quote = "surveys permutation clustering consistency topic0"
    judge = _Judge(
        lambda claim, _source: ("exact", "" if "topic1 " in claim else quote)
    )

    result = await _review(
        judge,
        "Permutation clustering consistency covers topic1 orders [Doc 1].\n"
        "Permutation clustering consistency covers topic2 orders [Doc 1].",
        _document(_LONG_TEXT),
    )

    entry = result["verdicts"][0]
    assert (entry["evidence"], entry["location"]) == (quote, "Page 1")


async def test_claim_skipped_by_the_full_search_is_unverified_not_failed() -> None:
    searches = 0

    def decide(_claim: str, _source: str) -> tuple[str, str] | None:
        nonlocal searches
        searches += 1
        return ("not_found", "") if searches == 1 else None

    result = await _review(_Judge(decide), _FACT_CLAIM, _document(_LONG_TEXT))

    assert searches == 2
    assert result["verdicts"][0]["verdict"] == "unverified"


async def test_missing_text_does_not_undo_support_found_in_the_abstract() -> None:
    summary = "Shuffling inputs changes scores."

    def decide(_claim: str, source: str) -> tuple[str, str]:
        return ("minor", summary) if summary in source else ("not_found", "")

    result = await _review(
        _Judge(decide), _FACT_CLAIM, _document(_LONG_TEXT, summary=summary)
    )

    assert result["verdicts"][0]["verdict"] == "minor"


async def test_conflicting_answers_for_one_claim_keep_the_most_severe() -> None:
    class _Conflicted(_Judge):
        def _answer(self, schema: Any, messages: list[dict[str, str]]) -> Any:
            return schema.model_validate(
                {
                    "claims": [
                        {"claim": 1, "verdict": verdict, "evidence": "Reasoning."}
                        for verdict in ("contradicted", "exact")
                    ]
                }
            )

    judge = _Conflicted(lambda _claim, _source: None)
    result = await _review(judge, _FACT_CLAIM, _document(_LONG_TEXT))

    assert result["verdicts"][0]["claims"][0]["verdict"] == "contradicted"


async def test_outage_after_the_abstract_leaves_no_claim_marked_not_found() -> None:
    calls = 0

    def decide(_claim: str, _source: str) -> tuple[str, str]:
        nonlocal calls
        calls += 1
        if calls > 15:  # the second abstract group
            raise RuntimeError("provider down")
        return "not_found", ""

    draft = "\n".join(f"Finding number {index} holds [Doc 1]." for index in range(16))
    result = await _review(
        _Judge(decide), draft, _document(_LONG_TEXT, summary="An abstract.")
    )

    entry = result["verdicts"][0]
    assert {claim["verdict"] for claim in entry["claims"]} == {"unverified"}
