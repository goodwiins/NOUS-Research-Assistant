"""A sequence of small pipeline updates must not grow one JSONB row forever."""

import json
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from src.api.research import pipeline as pipeline_api
from src.models.user import User
from src.models.workspace import WorkspaceRole
from src.services.research.pipeline_service import (
    MAX_PIPELINE_PREFETCH_BYTES,
    MAX_PIPELINE_STATE_BYTES,
    PipelineService,
    PipelineStateLimitError,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _pipeline_db() -> tuple[SimpleNamespace, AsyncMock]:
    pipeline = SimpleNamespace(
        id=uuid4(),
        project_id=uuid4(),
        current_step=0,
        completed_steps=[],
        skipped_steps=[],
        invalidated_steps=[],
        step_data={},
        created_at=None,
        updated_at=None,
    )
    result = MagicMock()
    result.one_or_none.return_value = None
    result.scalar_one_or_none.return_value = pipeline
    db = AsyncMock()
    db.execute.return_value = result
    db.scalar.return_value = 0
    return pipeline, db


async def test_repeated_small_updates_cannot_grow_persisted_state_without_bound() -> (
    None
):
    pipeline, db = _pipeline_db()
    for step in range(4):
        await PipelineService.update_pipeline(
            db, pipeline.project_id, step_data={str(step): {"text": "a" * 60_000}}
        )

    before = dict(pipeline.step_data)
    with pytest.raises(ValueError):
        await PipelineService.update_pipeline(
            db, pipeline.project_id, step_data={"4": {"text": "a" * 60_000}}
        )

    assert pipeline.step_data == before
    assert db.flush.await_count == 4


async def test_unknown_step_key_rejected_before_mutating_or_flushing() -> None:
    pipeline, db = _pipeline_db()
    with pytest.raises(ValueError):
        await PipelineService.update_pipeline(
            db, pipeline.project_id, step_data={"unbounded-key": {"x": 1}}
        )
    assert pipeline.step_data == {}
    db.flush.assert_not_awaited()


async def test_compact_state_that_expands_in_jsonb_is_rejected_before_write() -> None:
    pipeline, db = _pipeline_db()
    proposed = {"0": [0] * 110_000}
    compact = json.dumps(
        {
            "current_step": 0,
            "completed_steps": [],
            "skipped_steps": [],
            "invalidated_steps": [],
            "step_data": proposed,
        },
        separators=(",", ":"),
    )
    assert len(compact.encode("utf-8")) < MAX_PIPELINE_STATE_BYTES
    db.scalar.return_value = MAX_PIPELINE_PREFETCH_BYTES + 1

    with pytest.raises(PipelineStateLimitError):
        await PipelineService.update_pipeline(
            db, pipeline.project_id, step_data=proposed
        )

    assert pipeline.step_data == {}
    db.scalar.assert_awaited_once()
    db.flush.assert_not_awaited()


async def test_explicit_invalidation_list_keeps_existing_update_semantics() -> None:
    pipeline, db = _pipeline_db()
    pipeline.current_step = 3
    pipeline.completed_steps = [1, 2, 3]

    await PipelineService.update_pipeline(
        db, pipeline.project_id, current_step=1, invalidated_steps=[]
    )

    assert pipeline.current_step == 1
    assert pipeline.invalidated_steps == []
    db.flush.assert_awaited_once()


@pytest.mark.parametrize(
    "update",
    [
        {"completed_steps": [1] * 6},
        {"step_data": {"0": {"text": "é" * 140_000}}},
    ],
)
async def test_list_or_multibyte_payload_cannot_bypass_state_budget(
    update: dict[str, Any],
) -> None:
    pipeline, db = _pipeline_db()
    with pytest.raises(ValueError):
        await PipelineService.update_pipeline(db, pipeline.project_id, **update)
    assert pipeline.completed_steps == []
    assert pipeline.step_data == {}
    db.flush.assert_not_awaited()


async def test_pipeline_budget_error_is_422_while_missing_pipeline_is_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipeline, db = _pipeline_db()
    user = cast(User, SimpleNamespace(id=uuid4()))
    monkeypatch.setattr(pipeline_api, "_ensure_project_access", AsyncMock())

    with pytest.raises(HTTPException) as budget:
        await pipeline_api.update_pipeline(
            pipeline.project_id,
            pipeline_api.UpdatePipelineRequest.model_validate(
                {"step_data": {"4": {"x": "b" * 300_000}}}
            ),
            current_user=user,
            db=db,
        )
    assert budget.value.status_code == 422
    db.commit.assert_not_awaited()

    db.execute.return_value.scalar_one_or_none.return_value = None
    with pytest.raises(HTTPException) as missing:
        await pipeline_api.update_pipeline(
            pipeline.project_id,
            pipeline_api.UpdatePipelineRequest.model_validate({"current_step": 2}),
            current_user=user,
            db=db,
        )
    assert missing.value.status_code == 404


async def test_legacy_oversized_row_returns_compact_get_error_and_reset_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipeline, db = _pipeline_db()
    pipeline.step_data = {"0": {"text": "x" * 1_000_000}}
    db.execute.return_value.one_or_none.return_value = (
        MAX_PIPELINE_PREFETCH_BYTES + 1,
        0,
        0,
        0,
    )
    user = cast(User, SimpleNamespace(id=uuid4()))
    access = SimpleNamespace(
        workspace_role=WorkspaceRole.OWNER,
        workspace=SimpleNamespace(is_archived=False),
        collection=SimpleNamespace(research_status="active"),
    )
    monkeypatch.setattr(pipeline_api, "resolve_project", AsyncMock(return_value=access))
    monkeypatch.setattr(pipeline_api, "_ensure_project_access", AsyncMock())

    with pytest.raises(HTTPException) as oversized:
        await pipeline_api.get_pipeline(pipeline.project_id, current_user=user, db=db)

    assert oversized.value.status_code == 409
    assert len(oversized.value.detail) < 100
    assert db.execute.await_count == 1  # size projection; no full JSONB ORM fetch
    db.commit.assert_not_awaited()

    reset = await pipeline_api.reset_pipeline(
        pipeline.project_id, current_user=user, db=db
    )
    assert reset.step_data == {}
    assert reset.current_step == 0
    db.commit.assert_awaited_once()


async def test_near_limit_legacy_row_is_checked_after_prefetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipeline, db = _pipeline_db()
    pipeline.step_data = {"0": {"text": "x" * 300_000}}
    db.execute.return_value.one_or_none.return_value = (300_010, 0, 0, 0)
    user = cast(User, SimpleNamespace(id=uuid4()))
    access = SimpleNamespace(
        workspace_role=WorkspaceRole.OWNER,
        workspace=SimpleNamespace(is_archived=False),
        collection=SimpleNamespace(research_status="active"),
    )
    monkeypatch.setattr(pipeline_api, "resolve_project", AsyncMock(return_value=access))

    with pytest.raises(HTTPException) as oversized:
        await pipeline_api.get_pipeline(pipeline.project_id, current_user=user, db=db)

    assert oversized.value.status_code == 409
    assert db.execute.await_count == 2
    db.commit.assert_not_awaited()
