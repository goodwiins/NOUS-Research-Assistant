"""`_generate_draft_async` must own its own session, not the caller's.

`generate_draft` fire-and-forgets `_generate_draft_async` in the background and
returns immediately; the caller (`_tool_create_draft` / the REST 202 path) then
exits its own session scope before the background task's first DB call runs.
Using `self.db` inside the background task therefore raced a session the
caller had already closed. `_generate_draft_async` now opens its own
`AsyncSessionLocal()` and never touches `self.db` (the ctor-injected,
request-scoped session used only by the request-scoped methods).
"""

from __future__ import annotations

import re
from typing import List
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

pytestmark = pytest.mark.unit

from src.models.draft_citation import DraftCitation
from src.models.draft_review import DraftReview
from src.models.generated_draft import GeneratedDraft
from src.services.research.draft_generation_service import (
    DraftGenerationService,
    DraftGenerationStatus,
    _generation_status,
)


@pytest.fixture(autouse=True)
def _no_sleep():
    with patch(
        "src.services.research.draft_generation_service.asyncio.sleep",
        new=AsyncMock(),
    ):
        yield


@pytest.fixture(autouse=True)
def _stub_live_editor():
    # These scripted sessions prove transaction boundaries; PostgreSQL tests
    # exercise the canonical actor authorization query.
    with patch.object(DraftGenerationService, "_require_live_editor", new=AsyncMock()):
        yield


@pytest.fixture(autouse=True)
def _task_result_row_is_running():
    # GOO-297 binds the draft via finish_task inside the draft transaction and
    # records failures in its own session; these mocked sessions only script
    # the draft windows. The retained row has its own tests
    # (test_draft_task_results.py).
    async def _cache_only_fail(self, task_id, state, step, _error_code):
        await self._set_status(task_id, state, 0, step)

    with (
        patch(
            "src.services.research.draft_generation_service.finish_task",
            new=AsyncMock(return_value=True),
        ),
        patch.object(DraftGenerationService, "_fail_task", new=_cache_only_fail),
    ):
        yield


@pytest.fixture(autouse=True)
def _passing_citation_review():
    async def _review(_db, content, documents, **_scope):
        cited_indices = sorted(
            {int(match) for match in re.findall(r"\[Doc\s+(\d+)\]", content)}
        )
        verdicts = []
        for doc_index in cited_indices:
            document = documents[doc_index - 1]
            verdicts.append(
                {
                    "doc_index": doc_index,
                    "verdict": "exact",
                    "evidence": document.content_summary,
                    "page_number": None,
                    "location": "document summary",
                }
            )
        return {
            "verdicts": verdicts,
            "summary": {
                "exact": len(verdicts),
                "minor": 0,
                "major": 0,
                "unverified": 0,
            },
            "docs_checked": len(verdicts),
            "docs_skipped": 0,
        }

    with patch.object(
        DraftGenerationService,
        "_review_citations",
        new=AsyncMock(side_effect=_review),
    ):
        yield


def _make_document(title: str) -> MagicMock:
    return MagicMock(
        id=uuid4(),
        title=title,
        document_metadata={},
        content_summary=f"{title} source-grounded evidence.",
        content_text=f"[Page 1]\n{title} source-grounded evidence.",
    )


def _make_bg_session(documents, *, repair=False, rejected=False):
    """A MagicMock session with just the async methods the background task
    calls actually mocked as AsyncMock (add() is sync on AsyncSession)."""
    session = MagicMock()

    docs_result = MagicMock()
    # Membership rechecks project only Document.id, so SQLAlchemy returns
    # UUID scalars here rather than Document ORM instances.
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
    review_lock_result = MagicMock()
    review_lock_result.scalar_one_or_none.return_value = uuid4()
    version_result = MagicMock()
    version_result.scalar.return_value = 0
    update_result = MagicMock()

    session.execute = AsyncMock(
        side_effect=[
            docs_result,
            docs_result,
            docs_result,
            review_lock_result,
            docs_result,
            *(
                [docs_result, docs_result, review_lock_result, docs_result]
                if repair
                else []
            ),
            # A rejected repair is retained after one more locked scope check.
            *([docs_result, review_lock_result, docs_result] if rejected else []),
            version_result,
            update_result,
        ]
    )
    session.flush = AsyncMock()
    session.attach_mock(AsyncMock(), "commit")
    return session


def _assert_review_and_draft_commit_together(session: MagicMock) -> None:
    """A passing review and its promoted draft share one commit."""
    review_add = next(
        index
        for index, call in enumerate(session.mock_calls)
        if call[0] == "add" and isinstance(call.args[0], DraftReview)
    )
    draft_add = next(
        index
        for index, call in enumerate(session.mock_calls)
        if call[0] == "add" and isinstance(call.args[0], GeneratedDraft)
    )
    citation_add = next(
        index
        for index, call in enumerate(session.mock_calls)
        if call[0] == "add" and isinstance(call.args[0], DraftCitation)
    )
    commits = [
        index for index, call in enumerate(session.mock_calls) if call[0] == "commit"
    ]

    assert len(commits) == 2
    assert session.commit.await_count == 2
    assert commits[0] < review_add < draft_add < citation_add < commits[1]


def _patch_session_factory(bg_session):
    patcher = patch("src.services.research.draft_generation_service.AsyncSessionLocal")
    session_factory = patcher.start()
    session_factory.return_value.__aenter__ = AsyncMock(return_value=bg_session)
    session_factory.return_value.__aexit__ = AsyncMock(return_value=False)
    return patcher


async def _run(service, task_id, project_id=None, user_id=None):
    project_id = project_id or uuid4()
    user_id = user_id or uuid4()
    _generation_status[task_id] = {
        "status": DraftGenerationStatus.PENDING,
        "progress": 0,
        "current_step": "Initializing",
        "project_id": str(project_id),
        "user_id": str(user_id),
    }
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


@pytest.mark.asyncio
async def test_revoked_editor_during_generation_model_never_reaches_verifier():
    documents = [_make_document("Doc A")]
    bg_session = _make_bg_session(documents)
    service = DraftGenerationService(MagicMock())
    revoked = False

    async def require_editor(_db, _project, _actor):
        if revoked:
            raise ValueError("Draft actor is unavailable")

    async def model_then_revoke(**_kwargs):
        nonlocal revoked
        revoked = True
        return "Finding [Doc 1].", False

    gate = AsyncMock(side_effect=require_editor)
    reviewer = AsyncMock()
    service._require_live_editor = gate
    service._build_draft_content = AsyncMock(side_effect=model_then_revoke)
    service._review_citations = reviewer
    patcher = _patch_session_factory(bg_session)
    try:
        await _run(service, "task-editor-revoked")
    finally:
        patcher.stop()

    assert gate.await_count == 2  # pre-model, then pre-verifier
    reviewer.assert_not_awaited()
    assert not any(
        isinstance(call.args[0], GeneratedDraft)
        for call in bg_session.add.call_args_list
    )


@pytest.mark.asyncio
async def test_background_task_never_touches_ctor_session():
    ctor_session = MagicMock()  # the caller's (already-closed) session
    documents = [_make_document("Doc A")]
    bg_session = _make_bg_session(documents)

    service = DraftGenerationService(ctor_session)
    service._build_draft_content = AsyncMock(
        return_value=("Some draft body [Doc 1].", False)
    )

    patcher = _patch_session_factory(bg_session)
    try:
        await _run(service, "task-own-session")
    finally:
        patcher.stop()

    ctor_session.execute.assert_not_called()
    bg_session.execute.assert_awaited()
    _assert_review_and_draft_commit_together(bg_session)


@pytest.mark.asyncio
async def test_happy_path_completes_through_patched_session():
    documents = [_make_document("Doc A")]
    bg_session = _make_bg_session(documents)

    service = DraftGenerationService(MagicMock())
    service._build_draft_content = AsyncMock(
        return_value=("Findings from [Doc 1].", False)
    )

    patcher = _patch_session_factory(bg_session)
    try:
        await _run(service, "task-happy")
    finally:
        patcher.stop()

    status = DraftGenerationService.get_status("task-happy")
    assert status["status"] == DraftGenerationStatus.COMPLETED
    _assert_review_and_draft_commit_together(bg_session)


@pytest.mark.asyncio
async def test_create_persists_visible_doc_two_index():
    documents = [
        _make_document("Doc A"),
        _make_document("Doc B"),
    ]
    bg_session = _make_bg_session(documents)
    service = DraftGenerationService(MagicMock())
    service._build_draft_content = AsyncMock(
        return_value=("Findings from [Doc 2].", False)
    )

    patcher = _patch_session_factory(bg_session)
    try:
        await _run(service, "task-doc-two")
    finally:
        patcher.stop()

    citation = next(
        call.args[0]
        for call in bg_session.add.call_args_list
        if isinstance(call.args[0], DraftCitation)
    )
    assert citation.citation_index == 2
    assert citation.document_id == documents[1].id


@pytest.mark.asyncio
async def test_two_session_windows_first_closed_before_build_draft_content():
    """Source reads finish before model work; persistence opens after it."""
    documents = [_make_document("Doc A")]
    call_order: List[str] = []

    docs_result = MagicMock()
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
    window1_session = MagicMock()
    window1_session.execute = AsyncMock(return_value=docs_result)
    predispatch_session = MagicMock()
    predispatch_session.execute = AsyncMock(return_value=docs_result)

    version_result = MagicMock()
    version_result.scalar.return_value = 0
    review_lock_result = MagicMock()
    review_lock_result.scalar_one_or_none.return_value = uuid4()
    update_result = MagicMock()
    window2_session = MagicMock()
    window2_session.execute = AsyncMock(
        side_effect=[
            docs_result,
            review_lock_result,
            docs_result,
            version_result,
            update_result,
        ]
    )
    window2_session.flush = AsyncMock()
    window2_session.attach_mock(AsyncMock(), "commit")

    class _RecordingSessionCtx:
        def __init__(self, session: MagicMock, label: str) -> None:
            self._session = session
            self._label = label

        async def __aenter__(self) -> MagicMock:
            call_order.append(f"enter:{self._label}")
            return self._session

        async def __aexit__(self, *exc_info: object) -> bool:
            call_order.append(f"exit:{self._label}")
            return False

    session_factory = MagicMock(
        side_effect=[
            _RecordingSessionCtx(window1_session, "w1"),
            _RecordingSessionCtx(predispatch_session, "predispatch"),
            _RecordingSessionCtx(window2_session, "w2"),
        ]
    )

    service = DraftGenerationService(MagicMock())

    async def _fake_build_draft_content(*args: object, **kwargs: object):
        call_order.append("build_draft_content")
        return "Findings from [Doc 1].", False

    service._build_draft_content = AsyncMock(side_effect=_fake_build_draft_content)

    with patch(
        "src.services.research.draft_generation_service.AsyncSessionLocal",
        session_factory,
    ):
        await _run(service, "task-two-windows")

    assert call_order == [
        "enter:w1",
        "exit:w1",
        "enter:predispatch",
        "exit:predispatch",
        "build_draft_content",
        "enter:w2",
        "exit:w2",
    ]
    _assert_review_and_draft_commit_together(window2_session)


@pytest.mark.asyncio
async def test_create_locks_project_row_before_version_allocation():
    documents = [_make_document("Doc A")]
    bg_session = _make_bg_session(documents)
    service = DraftGenerationService(MagicMock())
    service._build_draft_content = AsyncMock(return_value=("Body [Doc 1].", False))

    patcher = _patch_session_factory(bg_session)
    try:
        await _run(service, "task-project-lock")
    finally:
        patcher.stop()

    statements = [str(call.args[0]) for call in bg_session.execute.await_args_list]
    lock_index = next(
        index
        for index, sql in enumerate(statements)
        if "FROM collections" in sql and "FOR UPDATE" in sql
    )
    version_index = next(
        index
        for index, sql in enumerate(statements)
        if "max(generated_drafts.version)" in sql
    )
    assert lock_index < version_index


@pytest.mark.asyncio
async def test_empty_documents_fails_without_committing():
    bg_session = _make_bg_session([])

    service = DraftGenerationService(MagicMock())

    patcher = _patch_session_factory(bg_session)
    try:
        await _run(service, "task-empty")
    finally:
        patcher.stop()

    status = DraftGenerationService.get_status("task-empty")
    assert status["status"] == DraftGenerationStatus.FAILED
    bg_session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_long_themes_do_not_overflow_title_column():
    """GeneratedDraft.title is String(255). Themes are LLM-authored and can be
    full sentences, so the `Literature Review - <themes>` join must be clamped
    or the insert dies at the FINALIZING phase and the draft never appears.
    """
    documents = [_make_document("Doc A")]
    bg_session = _make_bg_session(documents)

    service = DraftGenerationService(MagicMock())
    service._build_draft_content = AsyncMock(return_value=("Body [Doc 1].", False))

    long_themes = [
        "Synthesize the six imported papers explicitly: Attention Is All You "
        "Need (arXiv:1706.03762; document_id 74c232ea-e007-4a73-b8ed-df0f88bae654)"
        + " and related work" * 10,
        "Second theme " * 30,
        "Third theme " * 30,
    ]

    patcher = _patch_session_factory(bg_session)
    try:
        _generation_status["task-long-title"] = {
            "status": DraftGenerationStatus.PENDING,
            "progress": 0,
            "current_step": "Initializing",
            "project_id": str(uuid4()),
            "user_id": str(uuid4()),
        }
        await service._generate_draft_async(
            task_id="task-long-title",
            project_id=uuid4(),
            user_id=uuid4(),
            themes=long_themes,
            document_ids=None,
            style="academic",
            max_sections=5,
            include_abstract=True,
        )
    finally:
        patcher.stop()

    drafts = [
        call.args[0]
        for call in bg_session.add.call_args_list
        if isinstance(call.args[0], GeneratedDraft)
    ]
    assert drafts, "no draft was persisted"
    assert len(drafts[0].title) <= 255
    assert drafts[0].title.startswith("Literature Review - ")
    # Themes themselves are untouched — only the display title is clamped.
    assert drafts[0].themes == long_themes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["pass", "blocked", "revoked", "dropped_source", "uncited", "identity"]
)
async def test_one_grounded_repair_only_promotes_rechecked_content(outcome):
    documents = [_make_document("Doc A"), _make_document("Doc B")]
    rejected = outcome in ("dropped_source", "uncited")
    session = _make_bg_session(documents, repair=not rejected, rejected=rejected)
    service = DraftGenerationService(MagicMock())
    service._openai_client = MagicMock()
    original = "Unsupported [Doc 1]. Observed [Doc 2]."
    repaired = "Corrected [Doc 1]. Observed [Doc 2]."
    service._build_draft_content = AsyncMock(return_value=(original, False))
    service._build_revision_with_llm = AsyncMock(
        return_value={
            "dropped_source": "Corrected [Doc 1].",
            "uncited": "Unsupported. " + repaired,
        }.get(outcome, repaired)
    )

    def review(first):
        return {
            "coverage": {"complete": True},
            "verdicts": [
                {
                    "doc_index": index,
                    "verdict": verdict,
                    "identity": "mismatch" if outcome == "identity" else "match",
                    "checks": {"support": {"status": verdict}},
                    "evidence": "Source evidence",
                    "location": "document summary",
                }
                for index, verdict in enumerate([first, "exact"], 1)
            ],
        }

    service._review_citations = AsyncMock(
        side_effect=[
            review("major"),
            review("major" if outcome == "blocked" else "exact"),
        ]
    )
    if outcome == "revoked":
        service._require_live_editor = AsyncMock(
            side_effect=[None, None, None, ValueError("Draft actor is unavailable")]
        )
    task_id = "repair-" + outcome
    patcher = _patch_session_factory(session)
    try:
        await _run(service, task_id)
    finally:
        patcher.stop()

    writes = [call.args[0] for call in session.add.call_args_list]
    reviews = [row for row in writes if isinstance(row, DraftReview)]
    drafts = [row for row in writes if isinstance(row, GeneratedDraft)]
    assert reviews[0].candidate_content == original and reviews[0].outcome == "blocked"
    if outcome in ("revoked", "identity"):
        service._build_revision_with_llm.assert_not_awaited()
    else:
        service._build_revision_with_llm.assert_awaited_once()
        assert (
            service._build_revision_with_llm.await_args.kwargs["base_content"]
            == original
        )
    if outcome in ("pass", "blocked"):
        assert service._review_citations.await_count == 2
        assert service._review_citations.await_args.args[1] == repaired
        assert reviews[1].candidate_content == repaired
    else:
        service._review_citations.assert_awaited_once()
    if outcome == "pass":
        assert reviews[1].outcome == "passed"
        assert [row.content for row in drafts] == [repaired]
        assert service.get_status(task_id)["status"] == DraftGenerationStatus.COMPLETED
    else:
        assert not drafts
        assert service.get_status(task_id)["status"] == DraftGenerationStatus.FAILED


_REPAIR_ORIGINAL = "Unsupported [Doc 1]. Observed [Doc 2]."


def _failed_claims_review(*claims):
    """A complete review of ``_REPAIR_ORIGINAL`` that blocks on Doc 1."""
    return {
        "coverage": {"complete": True},
        "verdicts": [
            {
                "doc_index": 1,
                "verdict": "major",
                "identity": "match",
                "checks": {"support": {"status": "major"}},
                "evidence": "REVIEWER PROSE",
                "location": "source excerpt",
                "claims": [
                    {"text": text, "verdict": verdict, "evidence": "REVIEWER PROSE"}
                    for text, verdict in claims
                ],
            },
            {
                "doc_index": 2,
                "verdict": "exact",
                "identity": "match",
                "checks": {"support": {"status": "exact"}},
                "evidence": "Source evidence",
                "location": "document summary",
            },
        ],
    }


async def _run_rejected_repair(corrected, *, require_editor=None):
    documents = [_make_document("Doc A"), _make_document("Doc B")]
    session = _make_bg_session(documents, rejected=True)
    service = DraftGenerationService(MagicMock())
    service._openai_client = MagicMock()
    service._build_draft_content = AsyncMock(return_value=(_REPAIR_ORIGINAL, False))
    service._build_revision_with_llm = AsyncMock(return_value=corrected)
    service._review_citations = AsyncMock(
        return_value=_failed_claims_review(("Unsupported [Doc 1].", "not_found"))
    )
    if require_editor is not None:
        service._require_live_editor = require_editor
    task_id = f"repair-rejected-{uuid4()}"
    patcher = _patch_session_factory(session)
    try:
        await _run(service, task_id)
    finally:
        patcher.stop()
    writes = [call.args[0] for call in session.add.call_args_list]
    assert not any(isinstance(row, GeneratedDraft) for row in writes)
    (review,) = [row for row in writes if isinstance(row, DraftReview)]
    return review, service.get_status(task_id), session


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("corrected", "reason", "message"),
    [
        (_REPAIR_ORIGINAL, "unchanged", "did not change the text"),
        ("Corrected [Doc 1].", "sources_changed", "changed which sources are cited"),
        (
            "Moved out. Also moved. Corrected [Doc 1]. Observed [Doc 2].",
            "uncited_added",
            "added 2 sentences without a citation",
        ),
        ("I can't help with [Doc 1].", "invalid_revision", "refusal"),
    ],
)
async def test_rejected_repair_records_why_and_keeps_the_rejected_text(
    corrected, reason, message
):
    review, status, session = await _run_rejected_repair(corrected)

    assert status["status"] == DraftGenerationStatus.FAILED
    assert status["current_step"].startswith(
        "Error: Citation review blocked persistence: the automatic correction"
    )
    assert message in status["current_step"]
    assert review.outcome == "blocked"
    assert review.candidate_content == _REPAIR_ORIGINAL
    assert review.review["verdicts"], "the original findings must survive"
    assert review.review["repair"]["outcome"] == "rejected"
    assert review.review["repair"]["reason"] == reason
    assert review.review["repair"]["candidate_content"] == corrected
    assert session.mock_calls[-1][0] == "commit"


@pytest.mark.asyncio
async def test_rejected_repair_is_not_retained_after_access_is_revoked():
    revoked = ValueError("Draft actor is unavailable")
    review, status, _session = await _run_rejected_repair(
        "Corrected [Doc 1].",
        require_editor=AsyncMock(side_effect=[None, None, None, None, revoked]),
    )

    assert "repair" not in review.review
    assert "Draft actor is unavailable" in status["current_step"]


@pytest.mark.asyncio
async def test_repair_receives_failed_claims_with_their_own_passages():
    deep = "Aggregation by intersection lowers attack success on both benchmarks."
    claim = "Intersection aggregation lowers attack success [Doc 1]."
    wrong = "Benchmarks show no change [Doc 1]."
    first = _make_document("Doc A")
    first.content_text = (
        "[Page 1]\n"
        + "\n\n".join(f"theme a background {i}. " + "Prose. " * 120 for i in range(30))
        + f"\n[Page 9]\n{deep}"
    )
    documents = [first, _make_document("Doc B")]
    session = _make_bg_session(documents, repair=True)
    service = DraftGenerationService(MagicMock())
    service._openai_client = MagicMock()
    service._build_draft_content = AsyncMock(
        return_value=(f"{claim} {wrong} Kept [Doc 1]. Observed [Doc 2].", False)
    )
    service._build_revision_with_llm = AsyncMock(
        return_value="Fixed [Doc 1]. Kept [Doc 1]. Observed [Doc 2]."
    )
    blocked = _failed_claims_review(
        (claim, "not_found"), (wrong, "contradicted"), ("Kept [Doc 1].", "exact")
    )
    passing = _failed_claims_review()
    passing["verdicts"][0].update(verdict="exact", location="Page 9")
    service._review_citations = AsyncMock(side_effect=[blocked, passing])
    patcher = _patch_session_factory(session)
    try:
        await _run(service, "repair-evidence")
    finally:
        patcher.stop()

    assert (
        service.get_status("repair-evidence")["status"]
        == DraftGenerationStatus.COMPLETED
    )
    sent = service._build_revision_with_llm.await_args.kwargs
    evidence = sent["document_context"]
    assert claim in evidence and wrong in evidence
    assert "not found in the source" in evidence
    assert "contradicted by the source" in evidence
    assert deep in evidence
    assert "Kept [Doc 1]." not in evidence
    # Draft and reviewer text is untrusted: it never becomes an instruction.
    assert "[Doc 1]" in sent["instructions"]
    assert claim not in sent["instructions"]
    assert "REVIEWER PROSE" not in sent["instructions"] + evidence
