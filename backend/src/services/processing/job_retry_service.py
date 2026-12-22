"""Bounded admin retry of failed processing jobs (``POST /processing/retry``).

GOO-1087 moved this transaction out of ``api/documents/processing.py``; the
router keeps request validation and HTTP mapping only. This service owns
candidate selection, the shared work reservation, row locks, job mutation and
every commit/rollback of the retry.

Lock order per job, unchanged from GOO-1060: first the live actor/organization
SHARE lock (``lock_live_processing_actor``), which authorizes the retry and
belongs to the retry alone; then, for ingestion jobs only, ``Document`` FOR
UPDATE; then ``ProcessingJob`` FOR UPDATE. Worker claims and new-job creation
take no actor lock, but they share the Document-first order, so a retry
serializes with sibling admission.
"""

from typing import List, Optional, cast
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from src.models.document import Document, ProcessingStatus
from src.models.processing import JobStatus, JobType, ProcessingJob
from src.models.user import UserRole
from src.services.processing.batch_trigger_admission import (
    MAX_USER_DOCUMENTS_PER_MINUTE,
    BatchAdmissionError,
    batch_trigger_admission,
    lock_live_processing_actor,
)
from src.services.processing.processing_service import ProcessingPipeline


class RetryRollbackFailed(Exception):
    """Rolling the session back after a failed retry itself failed.

    ``error`` is the rollback's own exception. The router re-raises it so it
    reaches the app's database error handler, as it did before GOO-1087,
    instead of being reported as an ordinary retry failure.
    """

    def __init__(self, error: Exception):
        super().__init__("Rollback after a failed retry failed")
        self.error = error


class JobRetryRejected(Exception):
    """A safe, public refusal raised before any job is mutated.

    Unlike ``BatchAdmissionError`` it does not roll the session back: nothing
    was written, matching the router's historical ``HTTPException`` path.
    """

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


async def retry_failed_processing_jobs(
    db: AsyncSession,
    *,
    processing_service: ProcessingPipeline,
    actor_id: UUID,
    organization_id: UUID,
    job_ids: Optional[List[str]],
    organization_wide: bool,
) -> int:
    """Retry at most one reserved batch of failed jobs; return the published count.

    ``actor_id`` and ``organization_id`` are plain IDs captured by the caller
    before this runs: a skipped job rolls back the session and expires ORM
    attributes, including primary keys on the request's actor and organization.

    Raises ``JobRetryRejected`` (no rollback) for a non-admin actor or an
    over-limit batch, and rolls back before re-raising ``BatchAdmissionError``
    or any other failure. If that rollback fails too, raises
    ``RetryRollbackFailed`` carrying the rollback's error. The request-scoped session is shared with the rest
    of the request (multi_tenancy middleware), so leaving it dirty after a
    mid-loop failure would poison whatever runs next on it.
    """
    try:
        return await _retry_failed_processing_jobs(
            db,
            processing_service=processing_service,
            actor_id=actor_id,
            organization_id=organization_id,
            job_ids=job_ids,
            organization_wide=organization_wide,
        )
    except JobRetryRejected:
        raise
    except Exception:
        try:
            await db.rollback()
        except Exception as rollback_error:
            raise RetryRollbackFailed(rollback_error) from rollback_error
        raise


async def _retry_failed_processing_jobs(
    db: AsyncSession,
    *,
    processing_service: ProcessingPipeline,
    actor_id: UUID,
    organization_id: UUID,
    job_ids: Optional[List[str]],
    organization_wide: bool,
) -> int:
    actor = await lock_live_processing_actor(
        db,
        user_id=actor_id,
        organization_id=organization_id,
    )
    if not actor.has_permission(UserRole.ADMIN):
        raise JobRetryRejected(403, "Admin access required")

    sibling = aliased(ProcessingJob)
    active_sibling = (
        select(sibling.id)
        .where(
            sibling.organization_id == ProcessingJob.organization_id,
            sibling.document_id == ProcessingJob.document_id,
            sibling.id != ProcessingJob.id,
            sibling.job_type == JobType.DOCUMENT_INGESTION,
            sibling.is_deleted.is_(False),
            sibling.status.in_(
                [
                    JobStatus.PENDING,
                    JobStatus.QUEUED,
                    JobStatus.RUNNING,
                    JobStatus.RETRYING,
                ]
            ),
        )
        .correlate(ProcessingJob)
        .exists()
    )
    earlier = aliased(ProcessingJob)
    earlier_candidates = select(earlier.id).where(
        earlier.organization_id == ProcessingJob.organization_id,
        earlier.document_id == ProcessingJob.document_id,
        earlier.id != ProcessingJob.id,
        earlier.job_type == JobType.DOCUMENT_INGESTION,
        earlier.is_deleted.is_(False),
        earlier.status == JobStatus.FAILED,
        earlier.retry_count < earlier.max_retries,
        or_(
            earlier.created_at < ProcessingJob.created_at,
            and_(
                earlier.created_at == ProcessingJob.created_at,
                earlier.id < ProcessingJob.id,
            ),
        ),
    )
    if not organization_wide:
        # An unrequested old failure must not hide an explicitly chosen
        # newer failure for the same document.
        earlier_candidates = earlier_candidates.where(earlier.id.in_(job_ids or []))
    earlier_retryable_sibling = earlier_candidates.correlate(ProcessingJob).exists()
    retryable_document = (
        select(Document.id)
        .where(
            Document.id == ProcessingJob.document_id,
            Document.organization_id == ProcessingJob.organization_id,
            Document.is_deleted.is_(False),
            Document.processing_status.in_(
                [ProcessingStatus.PENDING, ProcessingStatus.FAILED]
            ),
        )
        .correlate(ProcessingJob)
        .exists()
    )
    candidates = select(
        ProcessingJob.id, ProcessingJob.document_id, ProcessingJob.job_type
    ).where(
        ProcessingJob.organization_id == organization_id,
        ProcessingJob.is_deleted.is_(False),
        ProcessingJob.status == JobStatus.FAILED,
        ProcessingJob.retry_count < ProcessingJob.max_retries,
        or_(
            ProcessingJob.job_type != JobType.DOCUMENT_INGESTION,
            and_(
                ProcessingJob.document_id.is_not(None),
                retryable_document,
                ~active_sibling,
                ~earlier_retryable_sibling,
            ),
        ),
    )
    if not organization_wide:
        candidates = candidates.where(ProcessingJob.id.in_(job_ids or []))
    selected = (
        await db.execute(
            candidates.order_by(ProcessingJob.created_at, ProcessingJob.id).limit(
                MAX_USER_DOCUMENTS_PER_MINUTE + 1
            )
        )
    ).all()
    if len(selected) > MAX_USER_DOCUMENTS_PER_MINUTE:
        raise JobRetryRejected(429, "Retry batch exceeds work limit")
    if selected:
        admitted = await batch_trigger_admission.reserve_direct(
            user_id=cast(UUID, actor.id),
            organization_id=organization_id,
            document_count=len(selected),
        )
        if not admitted:
            raise JobRetryRejected(429, "Processing work limit exceeded")

    retried_count = 0
    for job_id, document_id, job_type in selected:
        # A prior queue call commits this session, so renew the actor and
        # tenant SHARE locks before every later job mutation.
        try:
            actor = await lock_live_processing_actor(
                db,
                user_id=actor_id,
                organization_id=organization_id,
            )
        except BatchAdmissionError:
            break
        if not actor.has_permission(UserRole.ADMIN):
            break
        if job_type == JobType.DOCUMENT_INGESTION:
            if document_id is None:
                await db.rollback()
                continue
            # Worker claim and new-job creation also lock Document first.
            # That order serializes sibling admission with this retry.
            document = (
                await db.execute(
                    select(Document)
                    .where(
                        Document.id == document_id,
                        Document.organization_id == organization_id,
                        Document.is_deleted.is_(False),
                    )
                    .with_for_update(of=Document)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if document is None or document.processing_status not in (
                ProcessingStatus.PENDING,
                ProcessingStatus.FAILED,
            ):
                await db.rollback()
                continue
        job = (
            await db.execute(
                select(ProcessingJob)
                .where(
                    ProcessingJob.id == job_id,
                    ProcessingJob.organization_id == organization_id,
                    ProcessingJob.is_deleted.is_(False),
                )
                .with_for_update(of=ProcessingJob)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if (
            job is None
            or not job.can_retry
            or job.document_id != document_id
            or job.job_type != job_type
        ):
            await db.rollback()
            continue
        if job_type == JobType.DOCUMENT_INGESTION:
            active_sibling_id = (
                await db.execute(
                    select(ProcessingJob.id)
                    .where(
                        ProcessingJob.organization_id == organization_id,
                        ProcessingJob.document_id == document_id,
                        ProcessingJob.id != job_id,
                        ProcessingJob.job_type == JobType.DOCUMENT_INGESTION,
                        ProcessingJob.is_deleted.is_(False),
                        ProcessingJob.status.in_(
                            [
                                JobStatus.PENDING,
                                JobStatus.QUEUED,
                                JobStatus.RUNNING,
                                JobStatus.RETRYING,
                            ]
                        ),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if active_sibling_id is not None:
                await db.rollback()
                continue
        job.retry_job()
        await db.commit()
        if await processing_service.queue_processing_job(job_id):
            retried_count += 1

    return retried_count
