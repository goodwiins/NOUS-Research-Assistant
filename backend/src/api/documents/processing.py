"""
Processing pipeline API endpoints
"""

import asyncio
import hashlib
import logging
from datetime import datetime, timedelta
from typing import List, Literal, Optional, cast
from uuid import UUID

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Header,
    HTTPException,
    Query,
    status,
)
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

logger = logging.getLogger(__name__)

from src.core.database import get_db
from src.core.dependencies import (
    get_current_organization,
    get_current_user,
    require_admin,
)
from src.core.tenant_rls import db_tenant_scope
from src.models.document import Document, ProcessingStatus
from src.models.organization import Organization
from src.models.processing import JobStatus, JobType, ProcessingJob
from src.models.user import User, UserRole
from src.services.processing.batch_trigger_admission import (
    CAPABILITY_TTL_SECONDS,
    MAX_BATCH_DOCUMENTS,
    MAX_USER_DOCUMENTS_PER_MINUTE,
    BatchAdmissionError,
    authorize_batch_documents,
    batch_fingerprint,
    batch_trigger_admission,
    lock_live_processing_actor,
)
from src.services.processing.processing_service import (
    ProcessingPipeline,
    get_processing_service,
)

router = APIRouter(prefix="/processing", tags=["processing"])
MAX_DIRECT_REQUEST_IDS = 100


# Request/Response Models
def _canonical_request_ids(values: List[str]) -> List[str]:
    """Validate bounded UUID values while keeping the existing string schema."""
    canonical: List[str] = []
    for value in values:
        if len(value) > 36:
            raise ValueError("Invalid processing ID")
        try:
            canonical.append(str(UUID(value)))
        except ValueError as exc:
            raise ValueError("Invalid processing ID") from exc
    return canonical


class ProcessingJobResponse(BaseModel):
    id: UUID
    job_type: str
    status: str
    progress_percentage: float
    current_step: Optional[str]
    created_at: datetime
    started_at: Optional[datetime]
    completed_at: Optional[datetime]
    duration_seconds: Optional[float]
    error_message: Optional[str]
    result: Optional[dict] = None


class ProcessingStatusResponse(BaseModel):
    document_id: str
    processing_status: str
    is_embedded: bool
    is_indexed: bool
    processing_error: Optional[str]
    jobs: List[ProcessingJobResponse]


class BatchProcessingRequest(BaseModel):
    document_ids: List[str] = Field(..., max_length=MAX_DIRECT_REQUEST_IDS)
    priority: Optional[str] = "normal"

    @field_validator("document_ids")
    @classmethod
    def validate_document_ids(cls, values: List[str]) -> List[str]:
        return _canonical_request_ids(values)


class RetryProcessingRequest(BaseModel):
    job_ids: Optional[List[str]] = Field(None, max_length=MAX_DIRECT_REQUEST_IDS)
    organization_wide: bool = False

    @field_validator("job_ids")
    @classmethod
    def validate_job_ids(cls, values: Optional[List[str]]) -> Optional[List[str]]:
        return _canonical_request_ids(values) if values is not None else None


class BatchTriggerAdmissionRequest(BaseModel):
    document_ids: List[UUID] = Field(..., min_length=1, max_length=MAX_BATCH_DOCUMENTS)
    idempotency_key: UUID
    priority: Literal["low", "normal", "high"] = "normal"


class BatchTriggerAdmissionResponse(BaseModel):
    state: Literal["new", "resume", "existing"]
    run_id: Optional[str] = None
    capability: Optional[str] = None


class BatchTriggerCompletionRequest(BatchTriggerAdmissionRequest):
    run_id: str = Field(
        ..., min_length=1, max_length=128, pattern=r"^run_[A-Za-z0-9_-]+$"
    )


@router.post(
    "/trigger-batch-admission",
    response_model=BatchTriggerAdmissionResponse,
    responses={413: {"description": "Processing request body too large"}},
)
async def admit_trigger_document_batch(
    request: BatchTriggerAdmissionRequest,
    current_user: User = Depends(get_current_user),
    organization: Organization = Depends(get_current_organization),
    db: AsyncSession = Depends(get_db),
) -> BatchTriggerAdmissionResponse:
    """Authorize every document and reserve shared work before Trigger enqueue."""
    try:
        processable = await authorize_batch_documents(
            db,
            document_ids=request.document_ids,
            user_id=current_user.id,
            organization_id=organization.id,
            is_admin=current_user.has_permission(UserRole.ADMIN),
        )
        state, run_id, capability = await batch_trigger_admission.reserve(
            user_id=current_user.id,
            organization_id=organization.id,
            document_ids=request.document_ids,
            idempotency_key=request.idempotency_key,
            fingerprint=batch_fingerprint(request.document_ids, request.priority),
            document_count=len(request.document_ids),
            processable=processable,
        )
    except BatchAdmissionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    if state == "limited":
        raise HTTPException(status_code=429, detail="Batch work limit exceeded")
    if state == "unprocessable":
        raise HTTPException(
            status_code=409, detail="Document is not ready for processing"
        )
    if state in ("pending", "conflict"):
        raise HTTPException(
            status_code=409, detail="Batch submission already in progress"
        )
    if state not in ("new", "resume", "existing"):
        raise HTTPException(status_code=503, detail="Batch admission unavailable")
    return BatchTriggerAdmissionResponse(
        state=state, run_id=run_id or None, capability=capability
    )


@router.post(
    "/trigger-batch-completion",
    status_code=204,
    responses={413: {"description": "Processing request body too large"}},
)
async def complete_trigger_document_batch(
    request: BatchTriggerCompletionRequest,
    current_user: User = Depends(get_current_user),
) -> None:
    """Record the Trigger run so a repeated key returns its original run ID."""
    try:
        await batch_trigger_admission.complete(
            user_id=current_user.id,
            idempotency_key=request.idempotency_key,
            fingerprint=batch_fingerprint(request.document_ids, request.priority),
            run_id=request.run_id,
        )
    except BatchAdmissionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


async def _load_trigger_batch_user(
    db: AsyncSession, user_id: UUID, organization_id: UUID
) -> User:
    result = await db.execute(
        select(User)
        .join(Organization, User.organization_id == Organization.id)
        .where(
            User.id == user_id,
            User.organization_id == organization_id,
            User.is_active.is_(True),
            User.is_deleted.is_(False),
            Organization.is_active.is_(True),
            Organization.is_deleted.is_(False),
        )
        # Keep current role, account state and organization state stable until
        # process_document commits the durable job and capability binding.
        .with_for_update(read=True, of=(User, Organization))
        .execution_options(populate_existing=True)
    )
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail="Batch work not found")
    return user


@router.post("/trigger-batch/documents/{document_id}/process")
async def start_trigger_batch_document(
    document_id: UUID,
    x_trigger_batch_capability: str = Header(
        ..., min_length=43, max_length=43, pattern=r"^[A-Za-z0-9_-]{43}$"
    ),
    db: AsyncSession = Depends(get_db),
    processing_service: ProcessingPipeline = Depends(get_processing_service),
):
    """One-use start for an approved ID; the capability is never a user JWT."""
    try:
        capability = await batch_trigger_admission.claim_document(
            x_trigger_batch_capability, document_id
        )
        # No tenancy middleware on this route: act for the capability's
        # organization before the first transaction begins (GOO-455).
        with db_tenant_scope(capability.organization_id):
            user = await _load_trigger_batch_user(
                db, capability.user_id, capability.organization_id
            )
            job = await processing_service.process_document(
                document_id=str(document_id),
                user_id=str(user.id),
                organization_id=str(capability.organization_id),
                is_admin=user.has_permission(UserRole.ADMIN),
                trigger_batch_capability_hash=hashlib.sha256(
                    x_trigger_batch_capability.encode()
                ).hexdigest(),
            )
        await batch_trigger_admission.bind_job(
            x_trigger_batch_capability, document_id, job.id
        )
    except BatchAdmissionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail="Invalid processing request"
        ) from exc
    return {
        "message": "Document processing started",
        "job_id": str(job.id),
        "status": job.status.value,
    }


@router.get("/trigger-batch/jobs/{job_id}", response_model=ProcessingJobResponse)
async def get_trigger_batch_job_status(
    job_id: UUID,
    x_trigger_batch_capability: str = Header(
        ..., min_length=43, max_length=43, pattern=r"^[A-Za-z0-9_-]{43}$"
    ),
    db: AsyncSession = Depends(get_db),
) -> ProcessingJobResponse:
    """Poll only a job started for one document by this capability."""
    try:
        capability, document_id = await batch_trigger_admission.lookup_job(
            x_trigger_batch_capability, job_id
        )
    except BatchAdmissionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    # No tenancy middleware on this route: act for the capability's
    # organization before the first transaction begins (GOO-455).
    with db_tenant_scope(capability.organization_id):
        user = await _load_trigger_batch_user(
            db, capability.user_id, capability.organization_id
        )
        conditions = [
            ProcessingJob.id == job_id,
            ProcessingJob.document_id == document_id,
            ProcessingJob.organization_id == capability.organization_id,
            ProcessingJob.is_deleted.is_(False),
            Document.organization_id == capability.organization_id,
            Document.is_deleted.is_(False),
        ]
        if not user.has_permission(UserRole.ADMIN):
            conditions.append(Document.uploaded_by_user_id == user.id)
        result = await db.execute(
            select(ProcessingJob)
            .join(Document, ProcessingJob.document_id == Document.id)
            .where(*conditions)
        )
        job = result.scalar_one_or_none()
        if job is None:
            raise HTTPException(status_code=404, detail="Batch work not found")
        return ProcessingJobResponse(**job.to_dict())


@router.post("/documents/{document_id}/process")
async def start_document_processing(
    document_id: UUID,
    current_user: User = Depends(get_current_user),
    organization: Organization = Depends(get_current_organization),
    processing_service: ProcessingPipeline = Depends(get_processing_service),
    db: AsyncSession = Depends(get_db),
):
    """Start processing for a document"""
    try:
        processable = await authorize_batch_documents(
            db,
            document_ids=[document_id],
            user_id=cast(UUID, current_user.id),
            organization_id=cast(UUID, organization.id),
            is_admin=current_user.has_permission(UserRole.ADMIN),
        )
        if not processable:
            raise HTTPException(status_code=400, detail="Invalid processing request")
        admitted = await batch_trigger_admission.reserve_direct(
            user_id=cast(UUID, current_user.id),
            organization_id=cast(UUID, organization.id),
            document_count=1,
        )
    except BatchAdmissionError as exc:
        # Retain the route's existing 400 for an inaccessible document.
        if exc.status_code == 404:
            raise HTTPException(
                status_code=400, detail="Invalid processing request"
            ) from exc
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    if not admitted:
        raise HTTPException(status_code=429, detail="Processing work limit exceeded")

    try:
        actor = await lock_live_processing_actor(
            db,
            user_id=cast(UUID, current_user.id),
            organization_id=cast(UUID, organization.id),
        )
        job = await processing_service.process_document(
            document_id=str(document_id),
            user_id=str(actor.id),
            organization_id=str(organization.id),
            is_admin=actor.has_permission(UserRole.ADMIN),
        )

        return {
            "message": "Document processing started",
            "job_id": str(job.id),
            "status": job.status.value,
        }

    except BatchAdmissionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except ValueError:
        logger.warning("Invalid processing request", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid processing request",
        )
    except Exception:
        logger.error("Failed to start processing", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to start processing",
        )


@router.get("/documents/{document_id}/status", response_model=ProcessingStatusResponse)
async def get_document_processing_status(
    document_id: UUID,
    current_user: User = Depends(get_current_user),
    organization: Organization = Depends(get_current_organization),
    processing_service: ProcessingPipeline = Depends(get_processing_service),
    db: AsyncSession = Depends(get_db),
):
    """Get processing status for a document"""
    # Check if document belongs to user's organization
    doc_result = await db.execute(
        select(Document).where(
            Document.id == document_id,
            Document.organization_id == organization.id,
            Document.is_deleted == False,
        )
    )
    document = doc_result.scalar_one_or_none()

    if not document:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
        )

    status_info = await processing_service.get_processing_status(str(document_id))

    return ProcessingStatusResponse(**status_info)


@router.get("/jobs/{job_id}", response_model=ProcessingJobResponse)
async def get_processing_job_status(
    job_id: UUID,
    current_user: User = Depends(get_current_user),
    organization: Organization = Depends(get_current_organization),
    db: AsyncSession = Depends(get_db),
):
    """Get status of a specific processing job"""
    job_result = await db.execute(
        select(ProcessingJob).where(
            ProcessingJob.id == job_id, ProcessingJob.organization_id == organization.id
        )
    )
    job = job_result.scalar_one_or_none()

    if not job:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Processing job not found"
        )

    return ProcessingJobResponse(**job.to_dict())


@router.get("/jobs")
async def list_processing_jobs(
    status_filter: Optional[str] = Query(default=None, alias="status"),
    job_type: Optional[str] = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: User = Depends(get_current_user),
    organization: Organization = Depends(get_current_organization),
    db: AsyncSession = Depends(get_db),
):
    """List processing jobs for the organization"""
    conditions = [
        ProcessingJob.organization_id == organization.id,
        ProcessingJob.is_deleted == False,  # noqa: E712 — SQLAlchemy column comparison
    ]

    if status_filter:
        try:
            job_status = JobStatus(status_filter)
            conditions.append(ProcessingJob.status == job_status)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid status: {status_filter}",
            )

    if job_type:
        from src.models.processing import JobType

        try:
            job_type_enum = JobType(job_type)
            conditions.append(ProcessingJob.job_type == job_type_enum)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid job type: {job_type}",
            )

    total_result = await db.execute(
        select(func.count(ProcessingJob.id)).where(*conditions)
    )
    total = total_result.scalar_one()

    jobs_result = await db.execute(
        select(ProcessingJob)
        .where(*conditions)
        .order_by(ProcessingJob.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    jobs = jobs_result.scalars().all()

    serialized: List[ProcessingJobResponse] = []
    for job in jobs:
        try:
            serialized.append(ProcessingJobResponse(**job.to_dict()))
        except Exception:
            # One bad row (stale enum value, NULL in a non-nullable column,
            # JSON column with a non-serializable payload) must not 500 the
            # whole list. Log job.id so we can pinpoint it after deploy.
            logger.exception(
                "processing_jobs.serialize_failed",
                extra={"job_id": str(getattr(job, "id", None))},
            )

    return {
        "jobs": serialized,
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.post(
    "/batch",
    response_model=dict,
    responses={413: {"description": "Processing request body too large"}},
)
async def start_batch_processing(
    request: BatchProcessingRequest,
    current_user: User = Depends(get_current_user),
    organization: Organization = Depends(get_current_organization),
    processing_service: ProcessingPipeline = Depends(get_processing_service),
    db: AsyncSession = Depends(get_db),
):
    """Start batch processing for multiple documents"""
    requested_ids = [str(document_id) for document_id in request.document_ids]
    if len(set(requested_ids)) != len(requested_ids):
        raise HTTPException(
            status_code=400, detail="Duplicate document IDs are not allowed"
        )
    results = []
    errors = []
    is_admin = current_user.has_permission(UserRole.ADMIN)

    # Only expose processable documents owned by the caller (or an admin).
    conditions = [
        Document.id.in_(request.document_ids),
        Document.organization_id == organization.id,
        Document.is_deleted == False,
    ]
    if not is_admin:
        conditions.append(Document.uploaded_by_user_id == current_user.id)
    # Project only fields needed for admission: extracted text and metadata
    # may be large and must not be transferred before the work reservation.
    documents_result = await db.execute(
        select(Document.id, Document.processing_status).where(*conditions)
    )
    documents = documents_result.all()

    found_document_ids = {str(doc.id) for doc in documents}
    missing_document_ids = set(requested_ids) - found_document_ids

    if missing_document_ids:
        errors.extend(
            [
                {"document_id": doc_id, "error": "Document not found"}
                for doc_id in missing_document_ids
            ]
        )

    candidate_documents = [
        document
        for document in documents
        if document.processing_status
        in (ProcessingStatus.PENDING, ProcessingStatus.FAILED)
    ]
    active_document_ids: set[str] = set()
    if candidate_documents:
        active_document_ids = {
            str(document_id)
            for document_id in (
                await db.scalars(
                    select(ProcessingJob.document_id).where(
                        ProcessingJob.document_id.in_(
                            [document.id for document in candidate_documents]
                        ),
                        ProcessingJob.organization_id == organization.id,
                        ProcessingJob.job_type == JobType.DOCUMENT_INGESTION,
                        ProcessingJob.is_deleted.is_(False),
                        ProcessingJob.status.in_(
                            (
                                JobStatus.PENDING,
                                JobStatus.QUEUED,
                                JobStatus.RUNNING,
                                JobStatus.RETRYING,
                            )
                        ),
                    )
                )
            ).all()
        }

    processable_documents = []
    for document in documents:
        if (
            document.processing_status
            in (ProcessingStatus.PENDING, ProcessingStatus.FAILED)
            and str(document.id) not in active_document_ids
        ):
            processable_documents.append(document)
        else:
            errors.append(
                {"document_id": str(document.id), "error": "Failed to queue document"}
            )

    if len(processable_documents) > MAX_USER_DOCUMENTS_PER_MINUTE:
        raise HTTPException(status_code=429, detail="Processing work limit exceeded")

    if processable_documents:
        try:
            admitted = await batch_trigger_admission.reserve_direct(
                user_id=cast(UUID, current_user.id),
                organization_id=cast(UUID, organization.id),
                document_count=len(processable_documents),
            )
        except BatchAdmissionError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        if not admitted:
            raise HTTPException(
                status_code=429, detail="Processing work limit exceeded"
            )

    # A single reservation precedes the first side effect. Individual job
    # failures retain the historical partial-success response shape.
    for index, document in enumerate(processable_documents):
        try:
            actor = await lock_live_processing_actor(
                db,
                user_id=cast(UUID, current_user.id),
                organization_id=cast(UUID, organization.id),
            )
            # Pass org explicitly (defense-in-depth) — these documents were
            # pre-filtered by org above, but process_document shouldn't rely on
            # the caller having scoped first; a future refactor of that filter
            # would otherwise silently reopen the id-only-lookup IDOR.
            job = await processing_service.process_document(
                document_id=str(document.id),
                user_id=str(actor.id),
                organization_id=str(organization.id),
                is_admin=actor.has_permission(UserRole.ADMIN),
            )
            results.append(
                {
                    "document_id": str(document.id),
                    "job_id": str(job.id),
                    "status": "queued",
                }
            )
        except BatchAdmissionError:
            errors.extend(
                {"document_id": str(remaining.id), "error": "Failed to queue document"}
                for remaining in processable_documents[index:]
            )
            break
        except Exception:
            logger.error("Batch processing: failed to queue document", exc_info=True)
            errors.append(
                {"document_id": str(document.id), "error": "Failed to queue document"}
            )

    return {
        "message": f"Batch processing initiated for {len(results)} documents",
        "successful": results,
        "errors": errors,
        "total_requested": len(requested_ids),
        "successful_count": len(results),
        "error_count": len(errors),
    }


@router.post(
    "/retry",
    response_model=dict,
    responses={413: {"description": "Processing request body too large"}},
)
async def retry_failed_jobs(
    request: RetryProcessingRequest,
    current_user: User = Depends(require_admin),
    organization: Organization = Depends(get_current_organization),
    processing_service: ProcessingPipeline = Depends(get_processing_service),
    db: AsyncSession = Depends(get_db),
):
    """Retry at most one reserved batch of failed processing jobs."""
    try:
        if not request.organization_wide and not request.job_ids:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Either job_ids or organization_wide must be specified",
            )

        # A skipped job rolls back this session and expires ORM attributes,
        # including primary keys on the request's actor and organization.
        actor_id = cast(UUID, current_user.id)
        organization_id = cast(UUID, organization.id)
        actor = await lock_live_processing_actor(
            db,
            user_id=actor_id,
            organization_id=organization_id,
        )
        if not actor.has_permission(UserRole.ADMIN):
            raise HTTPException(status_code=403, detail="Admin access required")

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
        if not request.organization_wide:
            # An unrequested old failure must not hide an explicitly chosen
            # newer failure for the same document.
            earlier_candidates = earlier_candidates.where(
                earlier.id.in_(request.job_ids or [])
            )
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
        if not request.organization_wide:
            candidates = candidates.where(ProcessingJob.id.in_(request.job_ids or []))
        selected = (
            await db.execute(
                candidates.order_by(ProcessingJob.created_at, ProcessingJob.id).limit(
                    MAX_USER_DOCUMENTS_PER_MINUTE + 1
                )
            )
        ).all()
        if len(selected) > MAX_USER_DOCUMENTS_PER_MINUTE:
            raise HTTPException(
                status_code=429, detail="Retry batch exceeds work limit"
            )
        if selected:
            admitted = await batch_trigger_admission.reserve_direct(
                user_id=cast(UUID, actor.id),
                organization_id=organization_id,
                document_count=len(selected),
            )
            if not admitted:
                raise HTTPException(
                    status_code=429, detail="Processing work limit exceeded"
                )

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

        scope = "organization-wide" if request.organization_wide else "specified"
        message = f"Retried {retried_count} {scope} failed jobs"

        return {"message": message, "retried_count": retried_count}

    except BatchAdmissionError as exc:
        await db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except HTTPException:
        raise
    except Exception:
        # get_db hands back the request-scoped session shared with the rest
        # of this request (multi_tenancy middleware) -- leaving it dirty
        # after a mid-loop failure poisons whatever runs next on it.
        await db.rollback()
        logger.error("Failed to retry jobs", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retry jobs",
        )


@router.post("/jobs/{job_id}/cancel")
async def cancel_processing_job(
    job_id: UUID,
    current_user: User = Depends(get_current_user),
    organization: Organization = Depends(get_current_organization),
    db: AsyncSession = Depends(get_db),
):
    """Cancel a processing job"""
    job_result = await db.execute(
        select(ProcessingJob).where(
            ProcessingJob.id == job_id, ProcessingJob.organization_id == organization.id
        )
    )
    job = job_result.scalar_one_or_none()

    if not job:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Processing job not found"
        )

    if not job.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Job is not active and cannot be cancelled",
        )

    # Check permissions (job owner or admin)
    if job.created_by_user_id != current_user.id and not current_user.has_permission(
        UserRole.ADMIN
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Can only cancel your own jobs or require admin role",
        )

    from src.tasks.processing_lifecycle import ACTIVE_JOB_STATUSES, end_processing_job

    try:
        # IN-1: lock Document -> job (GOO-356 order), re-check the job is still
        # active and fail its ingestion document with it, in one transaction.
        cancelled = await db.run_sync(
            end_processing_job,
            job.id,
            message="Processing cancelled by user",
            cancel=True,
            expected_statuses=ACTIVE_JOB_STATUSES,
        )
        if not cancelled:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Job is not active and cannot be cancelled",
            )
        await db.commit()

        # Also try to cancel the Celery task if it exists
        if job.celery_task_id:
            from src.tasks.processing_tasks import current_app

            # Blocking broker round-trip: worker thread (GOO-643 / API-5).
            await asyncio.to_thread(
                current_app.control.revoke, job.celery_task_id, terminate=True
            )

        return {
            "message": "Job cancelled successfully",
            "job_id": str(job.id),
            "status": job.status.value,
        }

    except HTTPException:
        raise
    except Exception:
        await db.rollback()
        logger.error("Failed to cancel job", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to cancel job",
        )


@router.get("/queue/status")
async def get_queue_status(
    current_user: User = Depends(require_admin),  # Admin only
    organization: Organization = Depends(get_current_organization),
    db: AsyncSession = Depends(get_db),
):
    """Get processing queue status (admin only)"""
    try:
        from src.models.processing import JobStatus, JobType

        async def _count(*conditions) -> int:
            result = await db.execute(
                select(func.count(ProcessingJob.id)).where(*conditions)
            )
            return result.scalar_one()

        # Get queue statistics
        queue_stats = {}

        for job_type in JobType:
            queued_count = await _count(
                ProcessingJob.job_type == job_type,
                ProcessingJob.status == JobStatus.QUEUED,
                ProcessingJob.organization_id == organization.id,
            )

            running_count = await _count(
                ProcessingJob.job_type == job_type,
                ProcessingJob.status == JobStatus.RUNNING,
                ProcessingJob.organization_id == organization.id,
            )

            queue_stats[job_type.value] = {
                "queued": queued_count,
                "running": running_count,
                "total": queued_count + running_count,
            }

        # Get overall statistics
        total_queued = await _count(
            ProcessingJob.status == JobStatus.QUEUED,
            ProcessingJob.organization_id == organization.id,
        )

        total_running = await _count(
            ProcessingJob.status == JobStatus.RUNNING,
            ProcessingJob.organization_id == organization.id,
        )

        total_failed = await _count(
            ProcessingJob.status == JobStatus.FAILED,
            ProcessingJob.organization_id == organization.id,
        )

        return {
            "queue_stats": queue_stats,
            "overall_stats": {
                "queued": total_queued,
                "running": total_running,
                "failed": total_failed,
                "total": total_queued + total_running + total_failed,
            },
        }

    except Exception:
        logger.error("Failed to get queue status", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get queue status",
        )


@router.delete("/jobs/cleanup")
async def cleanup_old_jobs(
    days: int = Query(30),
    current_user: User = Depends(require_admin),
    organization: Organization = Depends(get_current_organization),
    db: AsyncSession = Depends(get_db),
):
    """Clean up terminal jobs while preserving live Trigger bindings."""
    try:
        now = datetime.utcnow()
        cutoff_date = now - timedelta(days=days)
        capability_cutoff = now - timedelta(seconds=CAPABILITY_TTL_SECONDS)

        old_jobs_result = await db.execute(
            select(ProcessingJob).where(
                ProcessingJob.created_at < cutoff_date,
                ProcessingJob.organization_id == organization.id,
                ProcessingJob.status.in_(
                    [JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED]
                ),
                # A job cannot precede its batch admission. Once the job is
                # two hours old, that admission's capability has expired.
                or_(
                    ProcessingJob.parameters["trigger_batch_capability_hash"]
                    .as_string()
                    .is_(None),
                    ProcessingJob.created_at < capability_cutoff,
                ),
            )
        )
        old_jobs = old_jobs_result.scalars().all()

        for job in old_jobs:
            await db.delete(job)

        await db.commit()

        return {
            "message": f"Cleaned up {len(old_jobs)} old processing jobs",
            "cleaned_count": len(old_jobs),
            "cutoff_days": days,
        }

    except Exception:
        await db.rollback()
        logger.error("Failed to cleanup jobs", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to cleanup jobs",
        )
