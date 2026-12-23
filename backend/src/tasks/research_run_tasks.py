"""Sweeper for research runs wedged in RUNNING (R5-M17).

A worker death between the RUNNING transition and a terminal event left the
run bricked: no timeout existed, so it stayed RUNNING forever and could be
neither streamed nor resumed. The sweeper fails runs with no progress past a
threshold, mirroring sweep_stale_agent_runs.
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict

import structlog
from sqlalchemy import select

from src.core.config import get_settings
from src.core.database import SessionLocal
from src.models.research_run import ResearchRun, RunStatus
from src.tasks.celery_app import celery_app

logger = structlog.get_logger(__name__)

STALE_AFTER = timedelta(hours=2)
# Rows loaded and locked per pass; the next beat tick takes the rest.
SWEEP_BATCH_SIZE = 500


@celery_app.task(name="src.tasks.research_run_tasks.sweep_stale_research_runs")
def sweep_stale_research_runs() -> Dict[str, Any]:
    """Beat entry point, flag-gated by SWEEPERS_ENABLED."""
    if not get_settings().SWEEPERS_ENABLED:
        logger.info("sweep_stale_research_runs: skipped (SWEEPERS_ENABLED=false)")
        return {"skipped": "sweepers-disabled"}
    db = SessionLocal()
    try:
        cutoff = datetime.utcnow() - STALE_AFTER
        # A live run is safe because execution is capped at 15 minutes
        # (MAX_RUN_WALL_TIME_SECONDS in research_engine/engine.py), far below
        # STALE_AFTER. The lock does not protect it: a stream holds no row lock
        # while a step runs. M2-review: the WHERE is re-checked under the lock,
        # so a run that just reached a terminal state is not overwritten. A row
        # another transaction holds right now is skipped and seen next pass.
        runs = db.scalars(
            select(ResearchRun)
            .where(
                ResearchRun.status == RunStatus.RUNNING.value,
                ResearchRun.updated_at < cutoff,
            )
            .order_by(ResearchRun.updated_at)
            .limit(SWEEP_BATCH_SIZE)
            .with_for_update(skip_locked=True)
        ).all()
        for run in runs:
            # GOO-1184: research_runs has no error column. The run API records
            # a failure reason in the manifest, so write the same keys here.
            # A non-object value (jsonb null || {...} is an array) is replaced:
            # raising on it would roll back the whole batch on every pass.
            stored = run.reproducibility_manifest
            manifest = dict(stored) if isinstance(stored, dict) else {}
            manifest.pop("_pause_requested", None)
            manifest.pop("user_pause", None)
            manifest["final_status"] = "failed"
            manifest["failure"] = (
                "Swept as stale: RUNNING with no progress "
                f"since {cutoff.isoformat()}"
            )
            run.reproducibility_manifest = manifest
            run.status = RunStatus.FAILED.value
            run.completed_at = datetime.now(timezone.utc)
        run_ids = [str(run.id) for run in runs]
        db.commit()
        swept = len(run_ids)
        if swept:
            logger.warning(
                "sweep_stale_research_runs: failed %d wedged runs",
                swept,
                run_ids=run_ids,
            )
        return {"swept": swept}
    except Exception:
        db.rollback()
        logger.exception("sweep_stale_research_runs failed")
        raise
    finally:
        db.close()


# --- GOO-313 fresh reruns --------------------------------------------------------


@celery_app.task(name="src.tasks.research_run_tasks.execute_experiment_rerun")
def execute_experiment_rerun(rerun_id: str, attempt: int) -> None:
    """One rerun attempt; enqueued after the admission or retry commit."""
    from uuid import UUID

    from src.core.database import AsyncSessionLocal
    from src.services.research_engine import rerun_service
    from src.tasks._async_utils import run_async

    run_async(rerun_service.execute_attempt(AsyncSessionLocal, UUID(rerun_id), attempt))


async def _sweep_reruns() -> int:
    from src.core.database import AsyncSessionLocal
    from src.services.research_engine import rerun_service

    async with AsyncSessionLocal() as db:
        return await rerun_service.sweep_expired(db)


@celery_app.task(name="src.tasks.research_run_tasks.sweep_expired_reruns")
def sweep_expired_reruns() -> int:
    """A rerun attempt whose lease expired without a terminal row (worker
    death) ends ``interrupted``, never ``running`` forever."""
    from src.tasks._async_utils import run_async

    swept = run_async(_sweep_reruns())
    if swept:
        logger.warning("sweep_expired_reruns: interrupted %d attempts", swept)
    return swept
