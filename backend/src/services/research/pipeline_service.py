"""Pipeline service for managing research project wizard workflow state."""

import json
from typing import Any, Dict, List, Optional
from uuid import UUID

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.research_pipeline import ResearchPipeline

logger = structlog.get_logger()

TOTAL_STEPS = 5
MAX_PIPELINE_STATE_BYTES = 256 * 1024
_STEP_KEYS = frozenset(str(step) for step in range(TOTAL_STEPS))


class PipelineStateLimitError(ValueError):
    """A proposed pipeline state exceeds the wizard's bounded contract."""


def _validate_steps(steps: List[int]) -> None:
    if len(steps) > TOTAL_STEPS or any(
        type(step) is not int or not 0 <= step < TOTAL_STEPS for step in steps
    ):
        raise PipelineStateLimitError("Invalid pipeline step list")


def _validate_state(
    *,
    current_step: int,
    completed_steps: List[int],
    skipped_steps: List[int],
    invalidated_steps: List[int],
    step_data: Dict[str, Any],
) -> None:
    if type(current_step) is not int or not 0 <= current_step < TOTAL_STEPS:
        raise PipelineStateLimitError("Invalid current pipeline step")
    for steps in (completed_steps, skipped_steps, invalidated_steps):
        _validate_steps(steps)
    if set(step_data) - _STEP_KEYS:
        raise PipelineStateLimitError("Invalid pipeline data step key")

    try:
        serialized = json.dumps(
            {
                "current_step": current_step,
                "completed_steps": completed_steps,
                "skipped_steps": skipped_steps,
                "invalidated_steps": invalidated_steps,
                "step_data": step_data,
            },
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        )
    except (RecursionError, TypeError, ValueError) as exc:
        raise PipelineStateLimitError("Invalid pipeline JSON data") from exc
    if len(serialized.encode("utf-8")) > MAX_PIPELINE_STATE_BYTES:
        raise PipelineStateLimitError("Pipeline state exceeds the size limit")


class PipelineService:
    """Service for research pipeline CRUD and state transitions."""

    @staticmethod
    async def get_or_create(
        db: AsyncSession, project_id: UUID, *, create_if_missing: bool = True
    ) -> ResearchPipeline:
        """Get existing pipeline for a project, or create one."""
        result = await db.execute(
            select(ResearchPipeline).where(
                ResearchPipeline.project_id == project_id,
                ResearchPipeline.is_deleted == False,  # noqa: E712
            )
        )
        pipeline = result.scalar_one_or_none()

        if pipeline is None:
            if not create_if_missing:
                raise ValueError("No pipeline found for project")
            pipeline = ResearchPipeline(
                project_id=project_id,
                current_step=0,
                completed_steps=[],
                skipped_steps=[],
                step_data={},
                invalidated_steps=[],
            )
            db.add(pipeline)
            await db.flush()
            logger.info(
                "pipeline.created",
                project_id=str(project_id),
                pipeline_id=str(pipeline.id),
            )

        return pipeline

    @staticmethod
    async def update_pipeline(
        db: AsyncSession,
        project_id: UUID,
        current_step: Optional[int] = None,
        completed_steps: Optional[List[int]] = None,
        skipped_steps: Optional[List[int]] = None,
        step_data: Optional[Dict[str, Any]] = None,
        invalidated_steps: Optional[List[int]] = None,
    ) -> ResearchPipeline:
        """Update pipeline state. Auto-invalidates downstream steps when
        navigating back to a completed step."""
        result = await db.execute(
            select(ResearchPipeline).where(
                ResearchPipeline.project_id == project_id,
                ResearchPipeline.is_deleted == False,  # noqa: E712
            )
        )
        pipeline = result.scalar_one_or_none()

        if pipeline is None:
            raise ValueError(f"No pipeline found for project {project_id}")

        next_current_step = (
            current_step if current_step is not None else pipeline.current_step
        )
        next_completed = list(
            completed_steps
            if completed_steps is not None
            else pipeline.completed_steps or []
        )
        next_skipped = list(
            skipped_steps if skipped_steps is not None else pipeline.skipped_steps or []
        )
        next_invalidated = list(
            invalidated_steps
            if invalidated_steps is not None
            else pipeline.invalidated_steps or []
        )
        next_step_data = dict(pipeline.step_data or {})
        if step_data is not None:
            next_step_data.update(step_data)

        downstream: List[int] = []
        if current_step is not None:
            # Auto-invalidation: when going back to a completed step,
            # invalidate all downstream completed steps
            if current_step < pipeline.current_step:
                existing_completed = list(pipeline.completed_steps or [])
                downstream = [s for s in existing_completed if s > current_step]
                if downstream and invalidated_steps is None:
                    next_invalidated = list(set(next_invalidated + downstream))

        _validate_state(
            current_step=next_current_step,
            completed_steps=next_completed,
            skipped_steps=next_skipped,
            invalidated_steps=next_invalidated,
            step_data=next_step_data,
        )

        if current_step is not None:
            pipeline.current_step = next_current_step
        if completed_steps is not None:
            pipeline.completed_steps = next_completed
        if skipped_steps is not None:
            pipeline.skipped_steps = next_skipped
        if invalidated_steps is not None or downstream:
            pipeline.invalidated_steps = next_invalidated
        if step_data is not None:
            pipeline.step_data = next_step_data
        if downstream:
            logger.info(
                "pipeline.auto_invalidated",
                project_id=str(project_id),
                invalidated=downstream,
            )

        await db.flush()
        return pipeline

    @staticmethod
    async def reset_pipeline(db: AsyncSession, project_id: UUID) -> ResearchPipeline:
        """Reset pipeline to initial state."""
        result = await db.execute(
            select(ResearchPipeline).where(
                ResearchPipeline.project_id == project_id,
                ResearchPipeline.is_deleted == False,  # noqa: E712
            )
        )
        pipeline = result.scalar_one_or_none()

        if pipeline is None:
            raise ValueError(f"No pipeline found for project {project_id}")

        pipeline.current_step = 0
        pipeline.completed_steps = []
        pipeline.skipped_steps = []
        pipeline.step_data = {}
        pipeline.invalidated_steps = []

        await db.flush()
        logger.info("pipeline.reset", project_id=str(project_id))
        return pipeline
