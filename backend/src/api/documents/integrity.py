"""Integrity API Router - AI authorship detection for documents."""

from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.core.database import get_db
from src.core.dependencies import get_current_organization, get_current_user
from src.core.rate_limit import create_rate_limiter
from src.models.document import Document
from src.models.integrity_score import IntegrityScore
from src.models.organization import Organization
from src.models.user import User
from src.services.documents.integrity_detection_service import (
    IntegrityCapacityError,
    IntegrityDetectionService,
    IntegrityInputTooLargeError,
    IntegrityTimeBudgetError,
    IntegrityWorkerError,
)
from src.shared.scispace_schemas import IntegrityScoreResponse, IntegritySegmentScore

logger = get_logger()
router = APIRouter(prefix="/api/v1/documents", tags=["integrity"])

_service = IntegrityDetectionService()

# Per-user rate limiter for the heavy RoBERTa integrity-check route (R4-L5).
# Reuses the same Redis-backed/in-memory-fallback limiter as agent/execute.py
# rather than inventing new infrastructure.
_INTEGRITY_RATE_LIMIT_RPM = 5
_integrity_rate_limiter = create_rate_limiter(
    max_attempts=_INTEGRITY_RATE_LIMIT_RPM,
    window_minutes=1,
)


def build_integrity_upsert_stmt(document_id: UUID, result: dict, analyzed_at: datetime):
    """Build an INSERT ... ON CONFLICT DO UPDATE statement for IntegrityScore.

    Conflicts on the (document_id, method) unique constraint (uq_integrity_doc_method),
    so re-running a check for the same document+method updates the existing row
    atomically instead of racing a select-then-update/insert.
    """
    insert_stmt = pg_insert(IntegrityScore).values(
        document_id=document_id,
        ai_probability=result["ai_probability"],
        human_probability=result["human_probability"],
        method=result["method"],
        analyzed_at=analyzed_at,
        segment_scores=result["segment_scores"],
    )
    return insert_stmt.on_conflict_do_update(
        index_elements=[IntegrityScore.document_id, IntegrityScore.method],
        set_={
            "ai_probability": insert_stmt.excluded.ai_probability,
            "human_probability": insert_stmt.excluded.human_probability,
            "analyzed_at": insert_stmt.excluded.analyzed_at,
            "segment_scores": insert_stmt.excluded.segment_scores,
            # BaseModel's onupdate=... never fires for a raw ON CONFLICT DO
            # UPDATE (no ORM-level UPDATE statement runs), so updated_at
            # would otherwise freeze at row-creation time forever.
            "updated_at": datetime.now(timezone.utc),
        },
    )


# ============================================================================
# POST /api/v1/documents/{document_id}/integrity-check
# ============================================================================


@router.post(
    "/{document_id}/integrity-check",
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        413: {"description": "Document exceeds integrity analysis input limit"},
        429: {"description": "Rate limit exceeded"},
        503: {"description": "Integrity analysis is at capacity or timed out"},
    },
)
async def trigger_integrity_check(
    document_id: UUID,
    current_user: User = Depends(get_current_user),
    organization: Organization = Depends(get_current_organization),
    db: AsyncSession = Depends(get_db),
):
    """Trigger AI authorship detection for a document.

    Analyzes the document text using a RoBERTa-based classifier and stores
    the resulting integrity score. Returns 202 Accepted since analysis may
    take time for large documents.
    """
    rate_key = str(current_user.id)
    organization_id = organization.id
    if not await _integrity_rate_limiter.is_allowed(rate_key, prefix="integrity_check"):
        _, retry_after = await _integrity_rate_limiter.check_rate_limit(
            rate_key, prefix="integrity_check"
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Rate limit exceeded. Retry after {max(1, retry_after)}s.",
        )

    # Fetch at most one character beyond the analysis cap. Loading a full
    # Document ORM row here would copy an arbitrarily large content_text into
    # this API worker before the service's input cap or inference slots apply.
    max_chars = _service.MAX_TEXT_CHARACTERS
    doc_result = await db.execute(
        select(
            func.substr(Document.content_text, 1, max_chars + 1), Document.title
        ).where(
            and_(
                Document.id == document_id,
                Document.organization_id == organization_id,
                Document.is_deleted == False,
            )
        )
    )
    document_text = doc_result.one_or_none()
    if document_text is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found",
        )

    # Determine text to analyze (prefer content_text field, fall back to title)
    content_text, title = document_text
    if content_text is not None and len(content_text) > max_chars:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="Document exceeds integrity analysis input limit",
        )
    text = content_text or title or ""

    if not text.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Document has no analyzable text content",
        )

    # Release the read transaction before model loading and inference; the
    # document's text has already been copied from the ORM object.
    await db.rollback()

    try:
        result = await _service.analyze(text)
    except IntegrityInputTooLargeError:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="Document exceeds integrity analysis input limit",
        )
    except IntegrityCapacityError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Integrity analysis is at capacity. Try again later.",
        )
    except IntegrityTimeBudgetError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Integrity analysis exceeded its time limit.",
        )
    except IntegrityWorkerError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Integrity analysis worker is temporarily unavailable.",
        )
    except Exception as exc:
        logger.error(
            "integrity_analysis_failed",
            document_id=str(document_id),
            error_type=type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to analyze document integrity",
        )

    analyzed_at = datetime.now(timezone.utc)

    # Inference runs outside a DB transaction. Lock and recheck the document
    # before writing so deletion or organization changes during inference
    # revoke the pending score write as well.
    live_document = await db.execute(
        select(Document.id)
        .where(
            and_(
                Document.id == document_id,
                Document.organization_id == organization_id,
                Document.is_deleted == False,
            )
        )
        .with_for_update()
    )
    if live_document.scalar_one_or_none() is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found",
        )

    # Upsert on the (document_id, method) unique constraint in one statement.
    # A prior select-then-update/insert raced under concurrent requests for
    # the same document (two requests could both see "no row" and both try
    # to INSERT, raising IntegrityError, or both UPDATE the same row via a
    # non-unique select -> MultipleResultsFound once duplicates existed).
    upsert_stmt = build_integrity_upsert_stmt(document_id, result, analyzed_at)
    await db.execute(upsert_stmt)
    await db.commit()

    logger.info(
        "integrity_check_complete",
        document_id=str(document_id),
        ai_probability=result["ai_probability"],
    )

    return {
        "document_id": str(document_id),
        "status": "accepted",
        "ai_probability": result["ai_probability"],
        "human_probability": result["human_probability"],
        "method": result["method"],
        "analyzed_at": analyzed_at.isoformat(),
    }


# ============================================================================
# GET /api/v1/documents/{document_id}/integrity-score
# ============================================================================


@router.get(
    "/{document_id}/integrity-score",
    response_model=IntegrityScoreResponse,
)
async def get_integrity_score(
    document_id: UUID,
    current_user: User = Depends(get_current_user),
    organization: Organization = Depends(get_current_organization),
    db: AsyncSession = Depends(get_db),
):
    """Retrieve the stored AI integrity score for a document.

    Returns the most recent integrity analysis result. Returns 404 if no
    analysis has been run for this document yet.
    """
    # Verify document exists and belongs to current user's organization
    doc_result = await db.execute(
        select(Document).where(
            and_(
                Document.id == document_id,
                Document.organization_id == organization.id,
                Document.is_deleted == False,
            )
        )
    )
    if not doc_result.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found",
        )

    result = await db.execute(
        select(IntegrityScore)
        .where(
            and_(
                IntegrityScore.document_id == document_id,
                IntegrityScore.is_deleted == False,
            )
        )
        # More than one method can now upsert a row for the same document
        # (unique constraint is (document_id, method)); "most recent" per the
        # docstring means order + limit here, not scalar_one_or_none() on
        # document_id alone (which 500s with MultipleResultsFound once a
        # second method's row exists).
        .order_by(IntegrityScore.analyzed_at.desc())
        .limit(1)
    )
    score = result.scalars().first()

    if not score:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No integrity score found for this document. Run a check first.",
        )

    return IntegrityScoreResponse(
        document_id=str(score.document_id),
        ai_probability=score.ai_probability,
        human_probability=score.human_probability,
        method=score.method,
        analyzed_at=score.analyzed_at,
        segment_scores=[
            IntegritySegmentScore(
                text_preview=seg["text_preview"],
                ai_probability=seg["ai_probability"],
            )
            for seg in (score.segment_scores or [])
        ],
    )
