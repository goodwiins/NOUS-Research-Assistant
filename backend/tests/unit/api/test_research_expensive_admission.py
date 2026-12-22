"""Security regression tests for shared expensive-work admission."""

from types import SimpleNamespace
from typing import Any, Awaitable, cast
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID, uuid4

import pytest
from fastapi import BackgroundTasks, HTTPException

from src.api.arxiv.core import (
    ArXivIngestRequest,
    EvaluationDatasetRequest,
    create_evaluation_dataset,
    ingest_arxiv_papers,
)
from src.api.research_engine.runs import stream_run
from src.models.research_run import ResearchRun
from src.models.user import User
from src.services.expensive_work_admission import admit_expensive_work


def _user() -> User:
    return cast(User, SimpleNamespace(id=uuid4(), organization_id=uuid4()))


def test_ingest_caps_ids_and_rejects_untrusted_id_values() -> None:
    with pytest.raises(ValueError):
        ArXivIngestRequest(paper_ids=["2401.00001"] * 51)
    with pytest.raises(ValueError):
        ArXivIngestRequest(paper_ids=["not-an-arxiv-id"])


def test_dataset_caps_aggregate_question_work() -> None:
    with pytest.raises(ValueError):
        EvaluationDatasetRequest(num_papers=200, questions_per_paper=10)


@pytest.mark.asyncio
async def test_missing_verified_organization_is_rejected_before_enqueue() -> None:
    user = cast(
        User, SimpleNamespace(id=uuid4(), organization_id=None, organization=None)
    )
    background_tasks = BackgroundTasks()

    with pytest.raises(HTTPException) as exc_info:
        await ingest_arxiv_papers(
            ArXivIngestRequest(paper_ids=["2401.00001"]), background_tasks, user
        )

    assert exc_info.value.status_code == 403
    assert not background_tasks.tasks


@pytest.mark.asyncio
async def test_ingest_and_dataset_use_same_shared_admission_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = _user()
    background_tasks = BackgroundTasks()
    calls = []

    async def fake_admission(*, user_id: UUID, organization_id: UUID) -> bool:
        calls.append((user_id, organization_id))
        return True

    monkeypatch.setattr("src.api.arxiv.core.admit_expensive_work", fake_admission)
    monkeypatch.setattr(
        "src.api.arxiv.core.acquire_dataset_lease", AsyncMock(return_value="lease")
    )

    await ingest_arxiv_papers(
        ArXivIngestRequest(paper_ids=["2401.00001"]), background_tasks, user
    )
    await create_evaluation_dataset(EvaluationDatasetRequest(), background_tasks, user)

    assert calls == [(user.id, user.organization_id), (user.id, user.organization_id)]
    assert len(background_tasks.tasks) == 2
    assert background_tasks.tasks[0].kwargs["organization_id"] == user.organization_id
    assert background_tasks.tasks[1].kwargs["organization_id"] == user.organization_id


@pytest.mark.asyncio
async def test_repeated_ingest_is_rejected_before_enqueue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = _user()
    background_tasks = BackgroundTasks()
    limiter = AsyncMock(side_effect=[True, False])
    monkeypatch.setattr("src.api.arxiv.core.admit_expensive_work", limiter)

    await ingest_arxiv_papers(
        ArXivIngestRequest(paper_ids=["2401.00001"]), background_tasks, user
    )
    with pytest.raises(HTTPException) as exc_info:
        await ingest_arxiv_papers(
            ArXivIngestRequest(paper_ids=["2401.00002"]), background_tasks, user
        )

    assert exc_info.value.status_code == 429
    assert len(background_tasks.tasks) == 1


@pytest.mark.asyncio
async def test_stream_claims_before_shared_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = cast(
        ResearchRun,
        SimpleNamespace(
            id=uuid4(),
            blueprint_id=uuid4(),
            status="pending",
            total_tokens=0,
            started_at=None,
            reproducibility_manifest=None,
            protocol_version_id=uuid4(),
            effective_plan_hash="a" * 64,
            conformance_status="plan_verified",
        ),
    )
    blueprint = SimpleNamespace(
        steps=[],
        parameters={},
        version=1,
        project_id=uuid4(),
        template_source="custom",
    )
    blueprint_result = Mock()
    blueprint_result.scalars.return_value.first.return_value = blueprint
    last_step_result = Mock()
    last_step_result.scalars.return_value.first.return_value = None
    history_result = Mock()
    history_result.scalars.return_value.all.return_value = []
    db = AsyncMock()
    db_calls = 0
    events = []

    async def execute(_statement: Any) -> Any:
        nonlocal db_calls
        events.append("db")
        result = [blueprint_result, last_step_result, history_result][db_calls]
        db_calls += 1
        return result

    db.execute = AsyncMock(side_effect=execute)
    user = _user()

    async def admit(*, user_id: UUID, organization_id: UUID) -> bool:
        events.append("admission")
        return True

    monkeypatch.setattr("src.api.research_engine.runs.admit_expensive_work", admit)
    project_context = SimpleNamespace(collection=SimpleNamespace(id=uuid4()))
    monkeypatch.setattr(
        "src.api.research_engine.runs.resolve_engine_project_context",
        AsyncMock(return_value=project_context),
    )
    monkeypatch.setattr(
        "src.api.research_engine.runs._require_run_conformance",
        AsyncMock(
            return_value={
                "blueprint_id": str(run.blueprint_id),
                "blueprint_version": blueprint.version,
                "steps": blueprint.steps,
                "parameters": blueprint.parameters,
            }
        ),
    )
    with patch(
        "src.api.research_engine.runs._get_owned_run", AsyncMock(return_value=run)
    ):
        response = await stream_run(run.id, user, db)

    assert response.status_code == 200
    assert db.execute.await_count == 3
    assert events == ["db", "db", "db", "admission"]


@pytest.mark.asyncio
async def test_stream_denied_admission_releases_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = cast(
        ResearchRun,
        SimpleNamespace(
            id=uuid4(),
            blueprint_id=uuid4(),
            status="pending",
            total_tokens=0,
            started_at=None,
            reproducibility_manifest=None,
            protocol_version_id=uuid4(),
            effective_plan_hash="a" * 64,
            conformance_status="plan_verified",
        ),
    )
    blueprint = SimpleNamespace(
        steps=[],
        parameters={},
        version=1,
        project_id=uuid4(),
        template_source="custom",
    )
    blueprint_result = Mock()
    blueprint_result.scalars.return_value.first.return_value = blueprint
    last_step_result = Mock()
    last_step_result.scalars.return_value.first.return_value = None
    history_result = Mock()
    history_result.scalars.return_value.all.return_value = []
    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[blueprint_result, last_step_result, history_result]
    )
    user = _user()

    monkeypatch.setattr(
        "src.api.research_engine.runs.admit_expensive_work",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        "src.api.research_engine.runs.resolve_engine_project_context",
        AsyncMock(return_value=SimpleNamespace(collection=SimpleNamespace(id=uuid4()))),
    )
    monkeypatch.setattr(
        "src.api.research_engine.runs._require_run_conformance",
        AsyncMock(
            return_value={
                "blueprint_id": str(run.blueprint_id),
                "blueprint_version": blueprint.version,
                "steps": blueprint.steps,
                "parameters": blueprint.parameters,
            }
        ),
    )
    with patch(
        "src.api.research_engine.runs._get_owned_run", AsyncMock(return_value=run)
    ):
        with pytest.raises(HTTPException) as exc_info:
            await stream_run(run.id, user, db)

    assert exc_info.value.status_code == 429
    assert db.execute.await_count == 3


@pytest.mark.asyncio
async def test_expired_background_ingest_does_not_start_external_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.api.arxiv import core

    work = AsyncMock()
    monkeypatch.setattr(core, "_process_arxiv_ingestion_work", work)
    await core._process_arxiv_ingestion(
        paper_ids=["2401.00001"],
        user_id="user-1",
        organization_id="org-1",
        download_pdfs=True,
        extract_content=True,
        batch_size=1,
        deadline=0,
    )

    work.assert_not_awaited()


@pytest.mark.asyncio
async def test_background_ingest_rechecks_actor_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.api.arxiv import core

    work = AsyncMock()
    monkeypatch.setattr(core, "_process_arxiv_ingestion_work", work)
    await core._process_arxiv_ingestion(
        paper_ids=["2401.00001"],
        user_id="user-1",
        organization_id=cast(str, None),
        download_pdfs=True,
        extract_content=True,
        batch_size=1,
    )

    work.assert_not_awaited()


@pytest.mark.asyncio
async def test_background_ingest_rechecks_paper_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.api.arxiv import core

    work = AsyncMock()
    monkeypatch.setattr(core, "_process_arxiv_ingestion_work", work)
    await core._process_arxiv_ingestion(
        paper_ids=["not-an-arxiv-id"],
        user_id="user-1",
        organization_id="org-1",
        download_pdfs=True,
        extract_content=True,
        batch_size=1,
    )

    work.assert_not_awaited()


@pytest.mark.asyncio
async def test_background_ingest_applies_default_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.api.arxiv import core

    work = AsyncMock()
    recorded_timeouts = []

    async def wait_for(awaitable: Awaitable[Any], *, timeout: float) -> Any:
        recorded_timeouts.append(timeout)
        return await awaitable

    monkeypatch.setattr(core, "_process_arxiv_ingestion_work", work)
    monkeypatch.setattr(core.asyncio, "wait_for", wait_for)

    await core._process_arxiv_ingestion(
        paper_ids=["2401.00001"],
        user_id="user-1",
        organization_id="org-1",
        download_pdfs=True,
        extract_content=True,
        batch_size=1,
    )

    assert len(recorded_timeouts) == 1
    assert 0 < recorded_timeouts[0] <= core.ARXIV_BACKGROUND_DEADLINE_SECONDS


@pytest.mark.asyncio
async def test_shared_admission_key_is_organization_aggregate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limiter = AsyncMock()
    limiter.reserve_units.return_value = True
    monkeypatch.setattr("src.services.expensive_work_admission._limiter", limiter)
    monkeypatch.setattr("src.services.expensive_work_admission._local_buckets", {})

    assert await admit_expensive_work(user_id="user-1", organization_id="org-1")

    assert limiter.reserve_units.await_args.args[3] == 1
    assert limiter.reserve_units.await_args.kwargs["identifier"] == "org:org-1"
    limiter.is_allowed.assert_not_awaited()
