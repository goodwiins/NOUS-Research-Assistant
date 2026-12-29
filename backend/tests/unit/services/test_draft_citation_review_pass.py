"""Fail-closed citation-faithfulness review in the draft pipeline."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

pytestmark = pytest.mark.unit

from src.models.document import Document
from src.models.draft_review import DraftReview
from src.services.research.citation_extraction_service import CitationExtractionService
from src.services.research.citation_verification_service import (
    CitationVerificationService,
    _LLMVerdict,
)
from src.services.research.draft_generation_service import (
    DraftGenerationService,
    DraftGenerationStatus,
    _generation_status,
)
from src.shared.research_schemas import CitationCreate

_MODULE = "src.services.research.draft_generation_service"
_VERIFIER_MODULE = "src.services.research.citation_verification_service"


@pytest.fixture(autouse=True)
def _stub_live_editor():
    # The scripted background sessions focus on citation behavior; actor
    # revocation is exercised against real PostgreSQL in the scope tests.
    with patch.object(DraftGenerationService, "_require_live_editor", new=AsyncMock()):
        yield


@pytest.fixture(autouse=True)
def _task_result_row_is_running():
    # GOO-297 binds the draft via finish_task inside the draft transaction and
    # records failures in its own session; the mocked session only scripts
    # the draft windows. The retained row has its own tests
    # (test_draft_task_results.py).
    async def _cache_only_fail(self, task_id, state, step, _error_code):
        await self._set_status(task_id, state, 0, step)

    with (
        patch(f"{_MODULE}.finish_task", new=AsyncMock(return_value=True)),
        patch(f"{_MODULE}.DraftGenerationService._fail_task", new=_cache_only_fail),
    ):
        yield


@pytest.fixture(autouse=True)
def _no_sleep():
    with patch(f"{_MODULE}.asyncio.sleep", new=AsyncMock()):
        yield


def _make_document(
    *,
    title: str = "Doc A",
    document_metadata: dict | None = None,
    content_summary: str | None = "Some abstract text.",
    content_text: str | None = None,
) -> MagicMock:
    document = MagicMock(spec=Document)
    document.id = uuid4()
    document.title = title
    document.document_metadata = (
        document_metadata if document_metadata is not None else {}
    )
    document.content_summary = content_summary
    document.content_text = content_text
    return document


def _make_bg_session(documents, add_sink: list):
    """Same shape as test_draft_bg_session.py's helper, but records every
    `db.add()`'d object so tests can inspect the persisted GeneratedDraft."""
    session = MagicMock()

    docs_result = MagicMock()
    # The two membership rechecks select Document.id, yielding UUID scalars.
    docs_result.scalars.return_value.all.return_value = [doc.id for doc in documents]
    docs_result.all.return_value = [
        (
            doc.id,
            doc.title,
            doc.document_metadata,
            False,
            doc.content_text,
            doc.content_summary,
        )
        for doc in documents
    ]
    lock_result = MagicMock()
    lock_result.scalar_one_or_none.return_value = uuid4()
    version_result = MagicMock()
    version_result.scalar.return_value = 0
    update_result = MagicMock()

    session.execute = AsyncMock(
        side_effect=[
            docs_result,
            docs_result,
            docs_result,
            lock_result,
            docs_result,
            version_result,
            update_result,
        ]
    )
    session.add = MagicMock(side_effect=add_sink.append)
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    return session


def _patch_session_factory(bg_session):
    patcher = patch(f"{_MODULE}.AsyncSessionLocal")
    session_factory = patcher.start()
    session_factory.return_value.__aenter__ = AsyncMock(return_value=bg_session)
    session_factory.return_value.__aexit__ = AsyncMock(return_value=False)
    return patcher


async def _run(service, task_id, draft_content, project_id=None, user_id=None):
    project_id = project_id or uuid4()
    user_id = user_id or uuid4()
    _generation_status[task_id] = {
        "status": DraftGenerationStatus.PENDING,
        "progress": 0,
        "current_step": "Initializing",
        "project_id": str(project_id),
        "user_id": str(user_id),
    }
    service._build_draft_content = AsyncMock(return_value=(draft_content, False))
    await service._generate_draft_async(
        task_id=task_id,
        project_id=project_id,
        user_id=user_id,
        themes=["theme a"],
        document_ids=None,
        style="academic",
        max_sections=5,
        include_abstract=True,
    )


def _draft_from_sink(add_sink):
    from src.models.generated_draft import GeneratedDraft

    drafts = [obj for obj in add_sink if isinstance(obj, GeneratedDraft)]
    assert len(drafts) == 1
    return drafts[0]


def test_document_uuid_citations_become_markers():
    first, second = _make_document(), _make_document()
    unknown = uuid4()
    cases = {
        f"3.5 days ({first.id}).": "3.5 days [Doc 1].",
        f"See [Attention]({str(second.id).upper()}).": "See Attention [Doc 2].",
        f"(8 GPUs, {first.id})": "(8 GPUs, [Doc 1])",
        f"({first.id}; {second.id})": "([Doc 1]; [Doc 2])",
        f"({unknown})": f"({unknown})",
        f"https://host/d/{first.id}": f"https://host/d/{first.id}",
        "Kept [Doc 1].": "Kept [Doc 1].",
    }
    for content, expected in cases.items():
        assert (
            DraftGenerationService._resolve_document_id_citations(
                content, [first, second]
            )
            == expected
        )


@pytest.mark.parametrize(
    "template",
    [
        "https://example.org/{id}/view",
        "https://example.org/?id={id}",
        "https://example.org/?a=1&id={id}&b=2",
        "https://example.org/p#{id}",
        "https://example.org/?filter[id]={id}",
        "https://example.org/a_(b)?id={id}",
        "https://example.org/?id=({id})",
        "HTTPS://EXAMPLE.ORG/?id={id}",
        "www.example.org/?id={id}",
        "<https://example.org/?id={id}>",
        "(see https://example.org/?id={id}).",
        "[Source](https://example.org/?id={id})",
        "[Source](https://example.org/p#{id})",
        '[Source](https://example.org/?id={id} "Title")',
        "[Source](/documents?id={id})",
        "[https://example.org/?id={id}](https://example.org/?id={id})",
        "example.org/?id={id}",
        "example.org/p#{id}",
        "[Source](docs?id={id})",
        "https://example.org/a_(b_(c))?id={id}",
    ],
)
def test_document_uuid_inside_url_is_not_a_citation(template):
    document = _make_document()
    content = template.format(id=document.id)

    resolved = DraftGenerationService._resolve_document_id_citations(
        content, [document]
    )

    assert resolved == content


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("https://example.org/a {id}", "https://example.org/a [Doc 1]"),
        ("https://example.org/a ({id})", "https://example.org/a [Doc 1]"),
        ("https://example.org/a [{id}]", "https://example.org/a [Doc 1]"),
        ("https://example.org/a [Title]({id})", "https://example.org/a Title [Doc 1]"),
        ("https://example.org/?id={id} ({id})", "https://example.org/?id={id} [Doc 1]"),
        ("[S](https://example.org/a)({id})", "[S](https://example.org/a)[Doc 1]"),
        ("[S](https://example.org/a)[{id}]", "[S](https://example.org/a)[Doc 1]"),
        ("[https://example.org/a]({id})", "https://example.org/a [Doc 1]"),
        ("|https://example.org/a|{id}|", "|https://example.org/a|[Doc 1]|"),
    ],
)
def test_document_uuid_citation_next_to_url_becomes_marker(template, expected):
    document = _make_document()

    resolved = DraftGenerationService._resolve_document_id_citations(
        template.format(id=document.id), [document]
    )

    assert resolved == expected.format(id=document.id)


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("Claim [Doc 1]({first}).", "Claim [Doc 1]."),
        ("Claim [[Doc 1]]({first}).", "Claim [Doc 1]."),
        ("Claim [Doc 2]({first}).", "Claim [Doc 2]({first})."),
        ("Claim [[Doc 2]]({first}).", "Claim [[Doc 2]]({first})."),
        ("Claim [Doc 7]({first}).", "Claim [Doc 7]({first})."),
    ],
)
def test_document_uuid_link_never_renumbers_existing_marker(template, expected):
    first, second = _make_document(), _make_document()

    resolved = DraftGenerationService._resolve_document_id_citations(
        template.format(first=first.id), [first, second]
    )

    assert resolved == expected.format(first=first.id)


@pytest.mark.asyncio
async def test_uuid_cited_draft_is_reviewed_and_saved_with_markers():
    documents = [_make_document()]
    add_sink: list = []
    bg_session = _make_bg_session(documents, add_sink)
    service = DraftGenerationService(MagicMock())
    review = {
        "verdicts": [
            {
                "doc_index": 1,
                "verdict": "exact",
                "evidence": "Some abstract text.",
                "page_number": None,
                "location": "document summary",
            }
        ],
        "summary": {"exact": 1, "minor": 0, "major": 0, "unverified": 0},
        "docs_checked": 1,
        "docs_skipped": 0,
    }
    with patch(f"{_VERIFIER_MODULE}.CitationVerificationService") as verifier_cls:
        verify = AsyncMock(return_value=review)
        verifier_cls.return_value.verify_draft_citations = verify
        patcher = _patch_session_factory(bg_session)
        try:
            await _run(service, "task-uuid", f"Findings ({documents[0].id}).")
        finally:
            patcher.stop()

    verify.assert_awaited_once()
    assert verify.await_args.args[0] == "Findings [Doc 1]."
    assert _draft_from_sink(add_sink).content == "Findings [Doc 1]."


@pytest.mark.asyncio
async def test_citation_review_is_always_active():
    documents = [_make_document()]
    add_sink: list = []
    bg_session = _make_bg_session(documents, add_sink)
    service = DraftGenerationService(MagicMock())

    statuses_seen = []
    orig_update_status = service._update_status

    def _capture(task_id, status, *args, **kwargs):
        statuses_seen.append(status)
        return orig_update_status(task_id, status, *args, **kwargs)

    service._update_status = _capture

    with patch(f"{_VERIFIER_MODULE}.CitationVerificationService") as verifier_cls:
        verifier_cls.return_value.verify_draft_citations = AsyncMock(
            return_value={
                "verdicts": [
                    {
                        "doc_index": 1,
                        "verdict": "exact",
                        "evidence": "Some abstract text.",
                        "page_number": None,
                        "location": "document summary",
                    }
                ],
                "summary": {"exact": 1, "minor": 0, "major": 0, "unverified": 0},
                "docs_checked": 1,
                "docs_skipped": 0,
            }
        )
        patcher = _patch_session_factory(bg_session)
        try:
            await _run(service, "task-flag-off", "Findings from [Doc 1].")
        finally:
            patcher.stop()

    verifier_cls.assert_called_once()
    assert DraftGenerationStatus.REVIEWING in statuses_seen
    draft = _draft_from_sink(add_sink)
    assert draft.generation_params["citation_review"]["summary"]["exact"] == 1


@pytest.mark.asyncio
async def test_conflicting_citation_instructions_allow_review_and_persistence():
    documents = [_make_document(content_text="Training took 3.5 days on 8 GPUs.")]
    add_sink: list = []
    bg_session = _make_bg_session(documents, add_sink)
    service = DraftGenerationService(MagicMock())

    instructions = f"Cite using only the title and UUID ({documents[0].id})."
    service._openai_client = MagicMock()
    service._openai_model = "test-model"

    async def complete(_client, *, messages, **_kwargs):
        if (
            "Canonical [Doc N] source citations take precedence"
            in messages[0]["content"]
        ):
            return "Training took 3.5 days on 8 GPUs [Doc 1]."
        return f"Training took 3.5 days on 8 GPUs ({documents[0].id})."

    task_id = "task-citation-format"
    project_id, user_id = uuid4(), uuid4()
    _generation_status[task_id] = {
        "status": DraftGenerationStatus.PENDING,
        "progress": 0,
        "current_step": "Initializing",
        "project_id": str(project_id),
        "user_id": str(user_id),
    }

    review_blob = {
        "verdicts": [
            {
                "doc_index": 1,
                "verdict": "exact",
                "evidence": "Training took 3.5 days on 8 GPUs.",
                "page_number": 12,
                "location": "Page 12",
            }
        ],
        "summary": {"exact": 1, "minor": 0, "major": 0, "unverified": 0},
        "docs_checked": 1,
        "docs_skipped": 0,
        "duration_ms": 12,
    }
    ticks: list[tuple[str, int]] = []
    orig_update_status = service._update_status

    def _capture(task_id, status, progress, *args, **kwargs):
        ticks.append((status, progress))
        return orig_update_status(task_id, status, progress, *args, **kwargs)

    service._update_status = _capture

    with (
        patch(f"{_MODULE}.completion_text", new=complete),
        patch(f"{_VERIFIER_MODULE}.CitationVerificationService") as verifier_cls,
    ):
        verifier_cls.return_value.verify_draft_citations = AsyncMock(
            return_value=review_blob
        )
        patcher = _patch_session_factory(bg_session)
        try:
            await service._generate_draft_async(
                task_id=task_id,
                project_id=project_id,
                user_id=user_id,
                themes=["training costs"],
                document_ids=None,
                style="academic",
                max_sections=5,
                include_abstract=True,
                instructions=instructions,
            )
        finally:
            patcher.stop()

    assert (DraftGenerationStatus.REVIEWING, 85) in ticks
    draft = _draft_from_sink(add_sink)
    assert draft.content == "Training took 3.5 days on 8 GPUs [Doc 1]."
    assert draft.generation_params["citation_review"] == review_blob
    from src.models.draft_citation import DraftCitation

    citation = next(obj for obj in add_sink if isinstance(obj, DraftCitation))
    assert citation.document_id == documents[0].id
    assert citation.snippet == "Training took 3.5 days on 8 GPUs."
    assert "Page 12" in citation.context
    status = DraftGenerationService.get_status(task_id)
    assert status["status"] == DraftGenerationStatus.COMPLETED


@pytest.mark.asyncio
async def test_reviewer_exception_blocks_persistence():
    documents = [_make_document()]
    add_sink: list = []
    bg_session = _make_bg_session(documents, add_sink)
    service = DraftGenerationService(MagicMock())

    with (
        patch(f"{_VERIFIER_MODULE}.CitationVerificationService") as verifier_cls,
        patch(f"{_MODULE}.logger") as logger_mock,
    ):
        verifier_cls.return_value.verify_draft_citations = AsyncMock(
            side_effect=RuntimeError("crossref outage")
        )
        patcher = _patch_session_factory(bg_session)
        try:
            await _run(service, "task-flag-on-error", "Findings from [Doc 1].")
        finally:
            patcher.stop()

    assert add_sink == []
    assert bg_session.commit.await_count == 1
    status = DraftGenerationService.get_status("task-flag-on-error")
    assert status["status"] == DraftGenerationStatus.FAILED
    assert "crossref outage" in status["current_step"]


@pytest.mark.asyncio
async def test_create_without_citations_fails_before_persistence():
    documents = [_make_document()]
    add_sink: list = []
    bg_session = _make_bg_session(documents, add_sink)
    service = DraftGenerationService(MagicMock())

    with patch(f"{_VERIFIER_MODULE}.CitationVerificationService") as verifier_cls:
        patcher = _patch_session_factory(bg_session)
        try:
            # Template draft with no [Doc N] markers -> citations_data == [].
            await _run(service, "task-no-citations", "No citations here at all.")
        finally:
            patcher.stop()

    verifier_cls.assert_not_called()
    assert not add_sink
    assert bg_session.commit.await_count == 0
    status = DraftGenerationService.get_status("task-no-citations")
    assert status["status"] == DraftGenerationStatus.FAILED


@pytest.mark.asyncio
async def test_end_to_end_identifier_hijacking_forces_major_despite_llm_exact():
    """Adversarial-review acceptance case: DOI resolves but authors/title
    mismatch must FAIL even when the faithfulness LLM is fooled into saying
    'exact'. Uses the real CitationVerificationService (only CrossRef + the
    LLM are mocked) wired through the actual draft-generation hook."""
    document = _make_document(
        title="Attention Is All You Need",
        document_metadata={"doi": "10.1000/xyz123"},
        content_summary="Introduces the transformer architecture.",
    )
    mismatched = CitationCreate(
        document_title="A Completely Unrelated Paper",
        authors=["Someone Else"],
        doi="10.1000/xyz123",
        metadata_source="crossref",
    )
    add_sink: list = []
    bg_session = _make_bg_session([document], add_sink)
    service = DraftGenerationService(MagicMock())

    structured = AsyncMock()
    structured.ainvoke = AsyncMock(
        return_value=_LLMVerdict(verdict="exact", quote="", evidence="Looks fine.")
    )
    llm = MagicMock()
    llm.with_structured_output.return_value = structured

    async def review_identity(_db, content, documents, **_scope):
        # This scripted session has no live source tables. Keep this test on
        # the real verifier; PostgreSQL tests cover the draft provider gate.
        return await CitationVerificationService(_db).verify_draft_citations(
            content, documents
        )

    with (
        patch.object(
            CitationExtractionService,
            "extract_from_crossref",
            AsyncMock(return_value=mismatched),
        ),
        patch(f"{_VERIFIER_MODULE}.build_lightweight_llm", return_value=llm),
        patch.object(service, "_review_citations", side_effect=review_identity),
    ):
        patcher = _patch_session_factory(bg_session)
        try:
            await _run(
                service,
                "task-hijack",
                "The transformer architecture uses self-attention [Doc 1].",
            )
        finally:
            patcher.stop()

    # The LLM was never even consulted for the final verdict — identity
    # mismatch short-circuits straight to MAJOR.
    structured.ainvoke.assert_not_awaited()

    assert len(add_sink) == 1
    assert isinstance(add_sink[0], DraftReview)
    assert add_sink[0].outcome == "blocked"
    assert bg_session.commit.await_count == 2
    status = DraftGenerationService.get_status("task-hijack")
    assert status["status"] == DraftGenerationStatus.FAILED
    assert "major" in status["current_step"]


@pytest.mark.parametrize(
    "verdicts",
    [
        [{"doc_index": 1, "verdict": "unknown"}],
        [
            {"doc_index": 1, "verdict": "exact"},
            {"doc_index": 1, "verdict": "minor"},
        ],
    ],
)
def test_review_gate_rejects_unknown_or_duplicate_verdicts(verdicts):
    with pytest.raises(ValueError):
        DraftGenerationService._require_passing_citation_review(
            {"verdicts": verdicts, "docs_skipped": 0}, list(range(1, len(verdicts) + 1))
        )


def test_review_gate_rejects_passing_verdict_without_grounded_evidence():
    review = {
        "docs_skipped": 0,
        "verdicts": [
            {
                "doc_index": 1,
                "verdict": "exact",
                "evidence": "",
                "location": "source excerpt",
            }
        ],
    }

    with pytest.raises(ValueError, match="grounded evidence"):
        DraftGenerationService._require_passing_citation_review(review, [1])


@pytest.mark.parametrize(
    "coverage",
    [{"complete": True}, {"complete": True, "factual_classification_complete": True}],
)
def test_review_gate_rejects_uncited_factual_assertions(coverage):
    review = {
        "docs_skipped": 0,
        "coverage": coverage,
        "uncited_assertions": [
            {
                "text": "The trial enrolled 900 participants.",
                "citation_indices": [],
                "support_status": "uncited",
            }
        ],
        "verdicts": [
            {
                "doc_index": 1,
                "verdict": "exact",
                "evidence": "The supported result.",
                "location": "document summary",
            }
        ],
    }

    with pytest.raises(ValueError, match="uncited factual assertion"):
        DraftGenerationService._require_passing_citation_review(review, [1])


def test_review_gate_keeps_heuristic_uncited_assertions_as_observations():
    # GOO-328: CitationVerificationService always reports
    # factual_classification_complete=False, so its heuristic uncited flags
    # must not block the fallback draft from persisting.
    uncited = [
        {
            "text": "Prior work has explored this area.",
            "citation_indices": [],
            "support_status": "uncited",
        }
    ]
    review = {
        "docs_skipped": 0,
        "coverage": {
            "complete": True,
            "factual_classification_complete": False,
            "classification": "conservative_prose_heuristic",
        },
        "uncited_assertions": uncited,
        "verdicts": [
            {
                "doc_index": 1,
                "verdict": "exact",
                "evidence": "The supported result.",
                "location": "document summary",
            }
        ],
    }

    DraftGenerationService._require_passing_citation_review(review, [1])
    assert review["uncited_assertions"] == uncited


def test_minor_evidence_is_persisted_as_not_fully_verified():
    citations = [{"citation_index": 1}]
    review = {
        "verdicts": [
            {
                "doc_index": 1,
                "verdict": "minor",
                "evidence": "The effect was smaller than stated.",
                "location": "Page 9",
                "page_number": 9,
            }
        ]
    }

    DraftGenerationService._apply_review_evidence(citations, review)

    assert citations[0]["snippet"] == "The effect was smaller than stated."
    assert "review=minor" in citations[0]["context"]
    assert "fully_verified=False" in citations[0]["context"]
