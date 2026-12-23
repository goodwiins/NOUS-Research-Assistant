"""
Extraction Matrix API Router
Literature review extraction matrix management and data extraction endpoints.

Security: All endpoints require authentication. Project-scoped endpoints
validate project ownership before granting access.
"""

import uuid
from datetime import datetime, timedelta, timezone
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.core.config import settings
from src.core.database import get_db
from src.core.dependencies import get_current_user
from src.models import Collection, CollectionDocument, Workspace
from src.models.document import Document
from src.models.extraction_matrix import ExtractionCell, ExtractionMatrix
from src.models.user import User
from src.services.research import draft_release_service, extraction_forms_service
from src.services.research import matrix_extraction_admission as admission
from src.services.research.extraction_matrix_service import ExtractionMatrixService
from src.services.research_engine.project_access import (
    ProjectContext,
    ResearchAction,
    project_documents_query,
    resolve_project,
)
from src.shared.scispace_schemas import (
    CreateMatrixRequest,
    CreateMatrixResult,
    ExtractionAcceptCreate,
    ExtractionAcceptedValueResponse,
    ExtractionCellObservationsResponse,
    ExtractionCellResponse,
    ExtractionFormVersionResponse,
    ExtractionObservationCreate,
    ExtractionObservationResponse,
    TriggerExtractionRequest,
    UpdateMatrixRequest,
)

logger = get_logger()


def _scoped_document_query(doc_id, project_id):
    """Build a Document fetch constrained to a project's collection.

    A document is only returned when it is a member of ``project_id``'s
    collection (collection_documents). Callers must have already verified they
    own ``project_id``; this drops any client-supplied document id that is not
    actually in that project, preventing cross-tenant/cross-project reads.
    """
    from src.services.research.extraction_matrix_service import (
        _scoped_document_query as scoped_query,
    )

    return scoped_query(doc_id, project_id)


router = APIRouter(prefix="/api/v1/research", tags=["extraction-matrix"])


# ============================================================================
# Security Helper
# ============================================================================


async def _validate_project_ownership(
    project_id: UUID,
    current_user: User,
    db: AsyncSession,
    action: ResearchAction = ResearchAction.VIEW,
) -> Collection:
    """Apply the canonical project authorization and lifecycle boundary."""
    return (await resolve_project(db, project_id, current_user.id, action)).collection


# ============================================================================
# List Matrices for Project
# ============================================================================


@router.get("/projects/{project_id}/matrices")
async def list_matrices(
    project_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List all extraction matrices for a project."""
    await _validate_project_ownership(project_id, current_user, db)

    query = (
        select(ExtractionMatrix)
        .where(
            ExtractionMatrix.project_id == project_id,
            ExtractionMatrix.is_deleted.is_(False),
        )
        .order_by(ExtractionMatrix.created_at.desc())
    )
    result = await db.execute(query)
    matrices = result.scalars().all()

    return {
        "matrices": [
            {
                "id": str(m.id),
                "project_id": str(m.project_id),
                "name": m.name,
                "columns": m.columns,
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in matrices
        ],
        "total": len(matrices),
    }


# ============================================================================
# Create Matrix (with auto-extraction)
# ============================================================================


@router.post(
    "/projects/{project_id}/matrices",
    status_code=201,
    response_model=CreateMatrixResult,
)
async def create_matrix(
    project_id: UUID,
    request: CreateMatrixRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a new extraction matrix for a project.

    Defines column headers (e.g. Methodology, Sample Size) that will be
    used to extract structured data from project documents.
    Automatically triggers extraction for all existing project documents.
    """
    context = await resolve_project(
        db, project_id, current_user.id, ResearchAction.EDIT
    )
    # resolve_project(EDIT) holds the Collection row lock until create_version
    # commits. Count before creating the matrix so a rejected request cannot
    # leave a matrix behind or enqueue paid extraction work.
    active_count = (
        await db.execute(
            select(func.count(ExtractionMatrix.id)).where(
                ExtractionMatrix.project_id == project_id,
                ExtractionMatrix.is_deleted.is_(False),
            )
        )
    ).scalar_one()
    if active_count >= settings.EXTRACTION_MATRIX_MAX_ACTIVE_PER_PROJECT:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Project has reached its active extraction matrix limit",
        )

    # Include deleted matrices to prevent delete/recreate from evading this
    # rolling project cap. The shared paid-work ledger below separately
    # controls automatic and manual extraction spend across the organization.
    recent_count = (
        await db.execute(
            select(func.count(ExtractionMatrix.id)).where(
                ExtractionMatrix.project_id == project_id,
                ExtractionMatrix.created_at
                >= datetime.now(timezone.utc) - timedelta(days=1),
            )
        )
    ).scalar_one()
    if recent_count >= settings.EXTRACTION_MATRIX_MAX_CREATIONS_PER_DAY:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Project has reached its daily extraction matrix limit",
        )

    # Fetch at most cap + 1 ids; reject the entire creation before commit if
    # automatic extraction would fan out past the per-request document budget.
    doc_query = (
        project_documents_query(project_id)
        .with_only_columns(Document.id)
        .limit(settings.EXTRACTION_MATRIX_MAX_AUTO_DOCUMENTS + 1)
    )
    document_ids = [row[0] for row in (await db.execute(doc_query)).all()]
    if len(document_ids) > settings.EXTRACTION_MATRIX_MAX_AUTO_DOCUMENTS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Project has too many documents for automatic matrix extraction",
        )

    columns = [col.model_dump() for col in request.columns]
    matrix = ExtractionMatrix(project_id=project_id, name=request.name, columns=columns)
    db.add(matrix)
    # GOO-304: v1 (authored) lands in the same transaction as the matrix.
    await extraction_forms_service.create_version(
        db, context, matrix, columns, current_user.id
    )

    logger.info(
        "matrix_created",
        matrix_id=str(matrix.id),
        project_id=str(project_id),
        user_id=str(current_user.id),
    )

    extraction_task_id = None
    extraction_skipped_reason = None
    if document_ids:
        proposed_task_id = f"auto-create-{uuid.uuid4().hex[:12]}"
        kwargs = await extraction_forms_service.extraction_task_kwargs(
            db, matrix, document_ids, current_user.id, proposed_task_id
        )
        try:
            reservation = await admission.reserve(
                db,
                matrix=matrix,
                organization_id=current_user.organization_id,
                user_id=current_user.id,
                task_kwargs=kwargs,
            )
        except HTTPException as error:
            if error.status_code != status.HTTP_404_NOT_FOUND:
                raise
            extraction_skipped_reason = "document_unavailable"
        else:
            extraction_task_id = reservation.task_id
            if reservation.status != "accepted":
                extraction_skipped_reason = (
                    "paid_work_budget"
                    if reservation.status == "budget_exceeded"
                    else "already_pending"
                )
            if extraction_task_id:
                await admission.dispatch(extraction_task_id)
                logger.info(
                    "auto_extraction_admitted",
                    matrix_id=str(matrix.id),
                    task_id=extraction_task_id,
                    document_count=reservation.document_count,
                )

    return {
        "id": str(matrix.id),
        "project_id": str(matrix.project_id),
        "name": matrix.name,
        # matrix.columns is a display summary; the validated request retains
        # the typed fields that create_version just persisted.
        "columns": columns,
        "created_at": matrix.created_at.isoformat() if matrix.created_at else None,
        "extraction_task_id": extraction_task_id,
        "extraction_skipped_reason": extraction_skipped_reason,
    }


# ============================================================================
# Get Matrix with Cells
# ============================================================================


@router.get("/matrices/{matrix_id}")
async def get_matrix(
    matrix_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get an extraction matrix with all its cells.

    Returns the matrix definition and all extracted cell values,
    organized for rendering as a comparison grid. Columns are the current form
    version's fields; each cell is the accepted value, else the latest machine
    observation, else the frozen legacy cell (``source``), with ``stale``
    derived at read time.
    """
    query = select(ExtractionMatrix).where(
        and_(
            ExtractionMatrix.id == matrix_id,
            ExtractionMatrix.is_deleted == False,
        )
    )
    result = await db.execute(query)
    matrix = result.scalar_one_or_none()

    if not matrix:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Matrix not found",
        )

    # Validate ownership via project
    await _validate_project_ownership(matrix.project_id, current_user, db)

    allowed_ids = set(
        (
            await db.execute(
                project_documents_query(matrix.project_id).with_only_columns(
                    Document.id
                )
            )
        )
        .scalars()
        .all()
    )
    form_version, cells = await extraction_forms_service.cell_view(
        db, matrix, sorted(allowed_ids, key=str)
    )

    return {
        "id": str(matrix.id),
        "project_id": str(matrix.project_id),
        "name": matrix.name,
        "columns": form_version["fields"] if form_version else matrix.columns,
        "form_version": form_version,
        "cells": cells,
        "created_at": matrix.created_at.isoformat() if matrix.created_at else None,
        "updated_at": matrix.updated_at.isoformat() if matrix.updated_at else None,
    }


# ============================================================================
# Update Matrix (PATCH)
# ============================================================================


@router.patch("/matrices/{matrix_id}")
async def update_matrix(
    matrix_id: UUID,
    request: UpdateMatrixRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update an extraction matrix (rename, add/remove/reorder columns).

    A column change appends an immutable form version; identical columns
    create nothing. Prior values are never deleted: when clear_stale_cells is
    true and columns changed, stale_document_ids lists the documents holding
    values on removed columns.
    """
    query = select(ExtractionMatrix).where(
        and_(
            ExtractionMatrix.id == matrix_id,
            ExtractionMatrix.is_deleted == False,
        )
    )
    result = await db.execute(query)
    matrix = result.scalar_one_or_none()

    if not matrix:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Matrix not found",
        )

    # GOO-721: only a column change can stale releases.
    resolve = (
        draft_release_service.resolve_for_staling
        if request.columns is not None
        else resolve_project
    )
    context = await resolve(db, matrix.project_id, current_user.id, ResearchAction.EDIT)

    columns_changed = False
    stale_document_ids: List[str] = []

    if request.name is not None:
        matrix.name = request.name

    if request.columns is None:
        await db.commit()
    else:
        old_col_names = {c["name"] for c in matrix.columns}
        new_col_names = {c.name for c in request.columns}
        columns_changed = old_col_names != new_col_names

        if request.clear_stale_cells and columns_changed:
            stale_document_ids = (
                await extraction_forms_service.removed_field_document_ids(
                    db, matrix, sorted(old_col_names - new_col_names)
                )
            )
        # Commits the rename too, in the same transaction as the version.
        await extraction_forms_service.create_version(
            db,
            context,
            matrix,
            [col.model_dump() for col in request.columns],
            current_user.id,
        )

    logger.info(
        "matrix_updated",
        matrix_id=str(matrix_id),
        user_id=str(current_user.id),
        columns_changed=columns_changed,
    )

    return {
        "id": str(matrix.id),
        "project_id": str(matrix.project_id),
        "name": matrix.name,
        "columns": matrix.columns,
        "columns_changed": columns_changed,
        "stale_document_ids": stale_document_ids,
        "updated_at": matrix.updated_at.isoformat() if matrix.updated_at else None,
    }


# ============================================================================
# Trigger Extraction
# ============================================================================


@router.post("/matrices/{matrix_id}/extract", status_code=202)
async def trigger_extraction(
    matrix_id: UUID,
    request: TriggerExtractionRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Trigger LLM extraction for selected documents.

    Processes each document against the matrix columns and stores
    the extracted values as cells. Returns 202 Accepted since
    extraction may take time for large document sets.
    """
    query = select(ExtractionMatrix).where(
        and_(
            ExtractionMatrix.id == matrix_id,
            ExtractionMatrix.is_deleted == False,
        )
    )
    result = await db.execute(query)
    matrix = result.scalar_one_or_none()

    if not matrix:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Matrix not found",
        )

    await _validate_project_ownership(
        matrix.project_id, current_user, db, ResearchAction.EDIT
    )

    logger.info(
        "extraction_triggered",
        matrix_id=str(matrix_id),
        document_count=len(request.document_ids),
        user_id=str(current_user.id),
    )

    azure_key = settings.AZURE_OPENAI_CHAT_API_KEY or settings.AZURE_OPENAI_API_KEY
    azure_endpoint = (
        settings.AZURE_OPENAI_CHAT_ENDPOINT or settings.AZURE_OPENAI_ENDPOINT
    )
    openai_key = settings.OPENAI_API_KEY

    if not openai_key and (
        settings.NOUS_LLM_PROVIDER == "openai" or not (azure_key and azure_endpoint)
    ):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="No OpenAI or Azure OpenAI API key configured.",
        )

    # R5-M23/R5-L16: the LLM loop ran INLINE — a large matrix pinned the
    # request for tens of minutes and client retries re-paid the spend.
    # Offload to a tracked background task; 202 now tells the truth.
    if len(request.document_ids) > 10:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Maximum 10 documents per extraction batch",
        )

    task_id = str(uuid.uuid4())
    kwargs = await extraction_forms_service.extraction_task_kwargs(
        db, matrix, request.document_ids, current_user.id, task_id
    )
    reservation = await admission.reserve(
        db,
        matrix=matrix,
        organization_id=current_user.organization_id,
        user_id=current_user.id,
        task_kwargs=kwargs,
    )
    if reservation.status == "budget_exceeded":
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Extraction budget exceeded; try again later",
        )
    if reservation.task_id is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Extraction already pending for selected documents",
        )
    task_id = reservation.task_id
    if reservation.status == "accepted":
        await ExtractionMatrixService.set_extraction_status(
            task_id,
            {
                "matrix_id": str(matrix_id),
                "status": "pending",
                "extracted": 0,
                "completed": 0,
                "failed": 0,
                "skipped": 0,
                "total": reservation.document_count,
            },
        )
    await admission.dispatch(task_id)

    pending_ids = set(reservation.already_pending_document_ids)
    admitted_ids = (
        [
            str(doc_id)
            for doc_id in dict.fromkeys(request.document_ids)
            if str(doc_id) not in pending_ids
        ]
        if reservation.status == "accepted"
        else []
    )
    if reservation.status == "already_pending":
        message = f"Extraction already pending for {len(pending_ids)} document(s)"
    else:
        message = f"Extraction accepted for {reservation.document_count} document(s)"
        if pending_ids:
            message += f"; {len(pending_ids)} already pending"

    return {
        "task_id": task_id,
        "matrix_id": str(matrix_id),
        "document_ids": admitted_ids,
        "already_pending_document_ids": list(reservation.already_pending_document_ids),
        "status": reservation.status,
        "message": message,
    }


# ============================================================================
# Extraction Task Status
# ============================================================================


@router.get("/extraction-tasks/{task_id}")
async def get_extraction_task_status(
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get a task only through its authorized, retained matrix."""
    task_status = await admission.durable_status(db, task_id)
    if task_status is None:
        task_status = await ExtractionMatrixService.get_extraction_status(task_id)

    if not task_status:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Extraction task not found",
        )

    matrix = (
        await db.execute(
            select(ExtractionMatrix).where(
                ExtractionMatrix.id == task_status.get("matrix_id"),
                ExtractionMatrix.is_deleted.is_(False),
            )
        )
    ).scalar_one_or_none()
    if matrix is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Extraction task not found",
        )
    try:
        await _validate_project_ownership(matrix.project_id, current_user, db)
    except HTTPException as exc:
        if exc.status_code != status.HTTP_404_NOT_FOUND:
            raise
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Extraction task not found",
        ) from None
    return task_status


# ============================================================================
# Delete Matrix
# ============================================================================


@router.delete("/matrices/{matrix_id}")
async def delete_matrix(
    matrix_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Soft-delete an extraction matrix and all its cells."""
    query = select(ExtractionMatrix).where(
        and_(
            ExtractionMatrix.id == matrix_id,
            ExtractionMatrix.is_deleted == False,
        )
    )
    result = await db.execute(query)
    matrix = result.scalar_one_or_none()

    if not matrix:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Matrix not found",
        )

    await _validate_project_ownership(
        matrix.project_id, current_user, db, ResearchAction.EDIT
    )

    matrix.soft_delete()
    # Acquire the matrix row's UPDATE lock before cancelling reservations.
    # Admission holds a shared lock on the same row through its commit.
    await db.flush()
    await admission.cancel_unstarted_for_matrix(db, matrix_id)
    await db.commit()

    logger.info(
        "matrix_deleted",
        matrix_id=str(matrix_id),
        user_id=str(current_user.id),
    )

    return {"message": "Matrix deleted", "matrix_id": str(matrix_id)}


# ============================================================================
# GOO-304: form versions, observations and accepted values
# ============================================================================


async def _matrix_context(
    db: AsyncSession, matrix_id: UUID, current_user: User, action: ResearchAction
) -> ProjectContext:
    project_id = await extraction_forms_service.matrix_project_id(db, matrix_id)
    return await resolve_project(db, project_id, current_user.id, action)


@router.get(
    "/matrices/{matrix_id}/form-versions",
    response_model=List[ExtractionFormVersionResponse],
)
async def list_form_versions(
    matrix_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> List[ExtractionFormVersionResponse]:
    """Every immutable form version of a matrix, oldest first."""
    context = await _matrix_context(db, matrix_id, current_user, ResearchAction.VIEW)
    return await extraction_forms_service.list_versions(db, context, matrix_id)


@router.get(
    "/matrices/{matrix_id}/observations",
    response_model=ExtractionCellObservationsResponse,
)
async def list_cell_observations(
    matrix_id: UUID,
    document_id: UUID,
    field_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ExtractionCellObservationsResponse:
    """All observations (any form version) and the accepted chain of one cell."""
    context = await _matrix_context(db, matrix_id, current_user, ResearchAction.VIEW)
    return await extraction_forms_service.list_observations(
        db, context, matrix_id, document_id, field_id
    )


@router.post(
    "/matrices/{matrix_id}/observations",
    status_code=201,
    response_model=ExtractionObservationResponse,
)
async def create_observation(
    matrix_id: UUID,
    request: ExtractionObservationCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ExtractionObservationResponse:
    """Record a reviewer's own value or missingness reason (REVIEWER role)."""
    context = await _matrix_context(db, matrix_id, current_user, ResearchAction.REVIEW)
    return await extraction_forms_service.observe(
        db, context, matrix_id, current_user.id, request
    )


@router.post(
    "/matrices/{matrix_id}/accepted-values",
    status_code=201,
    response_model=ExtractionAcceptedValueResponse,
)
async def accept_extraction_value(
    matrix_id: UUID,
    request: ExtractionAcceptCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ExtractionAcceptedValueResponse:
    """Accept a value that equals a cited observation (ADJUDICATOR role only)."""
    project_id = await extraction_forms_service.matrix_project_id(db, matrix_id)
    context = await draft_release_service.resolve_for_staling(
        db, project_id, current_user.id, ResearchAction.ADJUDICATE
    )
    return await extraction_forms_service.accept_value(
        db, context, matrix_id, current_user.id, request
    )
