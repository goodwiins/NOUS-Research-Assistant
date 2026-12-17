"""Transactional queue admission for paid evaluation jobs (GOO-950)."""

from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from src.core.config import settings
from src.models.evaluation import EvaluationJob, EvaluationStatus
from src.models.organization import Organization

MAX_USER_ACTIVE_EVALUATIONS = 2
MAX_ORG_ACTIVE_EVALUATIONS = 5
# A pending delivery can outlive the worker's hard limit while it waits in the
# broker. After this grace period, fail it before admitting replacement work;
# a late delivery will see the terminal row and skip its provider call.
MAX_QUEUED_AGE_SECONDS = settings.EVALUATION_TASK_TIME_LIMIT_SECONDS + 3600
_ACTIVE = (EvaluationStatus.PENDING.value, EvaluationStatus.RUNNING.value)


def preflight_evaluation_capacity(
    db: Session, *, user_id: UUID, organization_id: UUID
) -> None:
    """Reject already-full capacity before consuming the shared Redis budget.

    This read-only snapshot is an early denial, not the reservation. The
    locked check in ``reserve_evaluation_capacity`` remains authoritative if
    another request commits after this transaction is released.
    """
    try:
        organization = (
            db.query(Organization.id)
            .filter(
                Organization.id == organization_id,
                Organization.is_deleted.is_(False),
                Organization.is_active.is_(True),
            )
            .first()
        )
        if organization is None:
            raise HTTPException(status_code=403, detail="Organization unavailable")

        stale_before = datetime.now(timezone.utc) - timedelta(
            seconds=MAX_QUEUED_AGE_SECONDS
        )
        active_window = or_(
            and_(
                EvaluationJob.status == EvaluationStatus.PENDING.value,
                EvaluationJob.created_at >= stale_before,
            ),
            and_(
                EvaluationJob.status == EvaluationStatus.RUNNING.value,
                func.coalesce(EvaluationJob.started_at, EvaluationJob.created_at)
                >= stale_before,
            ),
        )
        active_org = (
            db.query(func.count(EvaluationJob.id))
            .filter(EvaluationJob.organization_id == organization_id, active_window)
            .scalar()
            or 0
        )
        active_user = (
            db.query(func.count(EvaluationJob.id))
            .filter(EvaluationJob.user_id == user_id, active_window)
            .scalar()
            or 0
        )
        if (
            active_org >= MAX_ORG_ACTIVE_EVALUATIONS
            or active_user >= MAX_USER_ACTIVE_EVALUATIONS
        ):
            raise HTTPException(
                status_code=429, detail="Evaluation capacity reached; retry later"
            )
    finally:
        # Do not retain a read snapshot or DB connection across Redis/network
        # admission. No row is inserted by this early check.
        db.rollback()


def reserve_evaluation_capacity(
    db: Session, *, user_id: UUID, organization_id: UUID
) -> None:
    """Hold the organization lock until the caller commits its new job row.

    All evaluation POST routes call this before the first enqueue. Their
    insert/commit is the reservation; a competing worker then observes it.
    """
    organization = (
        db.query(Organization.id)
        .filter(
            Organization.id == organization_id,
            Organization.is_deleted.is_(False),
            Organization.is_active.is_(True),
        )
        .with_for_update()
        .first()
    )
    if organization is None:
        db.rollback()
        raise HTTPException(status_code=403, detail="Organization unavailable")

    stale_before = datetime.now(timezone.utc) - timedelta(
        seconds=MAX_QUEUED_AGE_SECONDS
    )
    # A job can wait in the broker well past the queue grace period and still
    # start legitimately. Once RUNNING, age it from the worker's start, not
    # from the API request; otherwise a new admission can fail a live worker
    # and accept replacement paid work in the same capacity slot.
    for state, age_column in (
        (EvaluationStatus.PENDING.value, EvaluationJob.created_at),
        (
            EvaluationStatus.RUNNING.value,
            func.coalesce(EvaluationJob.started_at, EvaluationJob.created_at),
        ),
    ):
        db.query(EvaluationJob).filter(
            EvaluationJob.organization_id == organization_id,
            EvaluationJob.status == state,
            age_column < stale_before,
        ).update(
            {
                EvaluationJob.status: EvaluationStatus.FAILED.value,
                EvaluationJob.error_message: "Evaluation expired before completion",
                EvaluationJob.completed_at: datetime.now(timezone.utc),
            },
            synchronize_session=False,
        )

    active_org = (
        db.query(func.count(EvaluationJob.id))
        .filter(
            EvaluationJob.organization_id == organization_id,
            EvaluationJob.status.in_(_ACTIVE),
        )
        .scalar()
        or 0
    )
    active_user = (
        db.query(func.count(EvaluationJob.id))
        .filter(
            EvaluationJob.user_id == user_id,
            EvaluationJob.status.in_(_ACTIVE),
        )
        .scalar()
        or 0
    )
    if (
        active_org >= MAX_ORG_ACTIVE_EVALUATIONS
        or active_user >= MAX_USER_ACTIVE_EVALUATIONS
    ):
        db.rollback()
        raise HTTPException(
            status_code=429, detail="Evaluation capacity reached; retry later"
        )
