"""A sequence of small pipeline updates must not grow one JSONB row forever."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from src.api.research import pipeline as pipeline_api
from src.services.research.pipeline_service import PipelineService

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _pipeline_db():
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
    result.scalar_one_or_none.return_value = pipeline
    db = AsyncMock()
    db.execute.return_value = result
    return pipeline, db


async def test_repeated_small_updates_cannot_grow_persisted_state_without_bound():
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


async def test_unknown_step_key_rejected_before_mutating_or_flushing():
    pipeline, db = _pipeline_db()
    with pytest.raises(ValueError):
        await PipelineService.update_pipeline(
            db, pipeline.project_id, step_data={"unbounded-key": {"x": 1}}
        )
    assert pipeline.step_data == {}
    db.flush.assert_not_awaited()


async def test_explicit_invalidation_list_keeps_existing_update_semantics():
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
async def test_list_or_multibyte_payload_cannot_bypass_state_budget(update):
    pipeline, db = _pipeline_db()
    with pytest.raises(ValueError):
        await PipelineService.update_pipeline(db, pipeline.project_id, **update)
    assert pipeline.completed_steps == []
    assert pipeline.step_data == {}
    db.flush.assert_not_awaited()


async def test_pipeline_budget_error_is_422_while_missing_pipeline_is_404(
    monkeypatch: pytest.MonkeyPatch,
):
    pipeline, db = _pipeline_db()
    user = SimpleNamespace(id=uuid4())
    monkeypatch.setattr(pipeline_api, "_ensure_project_access", AsyncMock())

    with pytest.raises(HTTPException) as budget:
        await pipeline_api.update_pipeline(
            pipeline.project_id,
            pipeline_api.UpdatePipelineRequest(step_data={"4": {"x": "b" * 300_000}}),
            current_user=user,
            db=db,
        )
    assert budget.value.status_code == 422
    db.commit.assert_not_awaited()

    db.execute.return_value.scalar_one_or_none.return_value = None
    with pytest.raises(HTTPException) as missing:
        await pipeline_api.update_pipeline(
            pipeline.project_id,
            pipeline_api.UpdatePipelineRequest(current_step=2),
            current_user=user,
            db=db,
        )
    assert missing.value.status_code == 404
