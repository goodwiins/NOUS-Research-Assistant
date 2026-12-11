"""
Drafts API Router
Literature review draft generation and management endpoints

Security: All endpoints validate project ownership before granting access.
"""

import io
import zipfile
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import PlainTextResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.core.database import get_db
from src.core.dependencies import get_current_user
from src.models import Collection, DraftReview, Workspace
from src.models.user import User
from src.services.research import claim_rules, draft_release_service
from src.services.research.bibliography_service import REFERENCE_FILES
from src.services.research.draft_generation_service import (
    DraftGenerationService,
    DraftGenerationStatus,
    DraftRetainedError,
    get_task_result,
    reconcile_task,
)
from src.services.research_engine.project_access import ResearchAction, resolve_project
from src.shared.peer_review_schemas import DraftDiffResponse
from src.shared.research_schemas import (
    DraftPromoteRequest,
    DraftReleaseResponse,
    ReleaseCheckResponse,
)

logger = get_logger()
router = APIRouter(prefix="/api/v1/projects/{project_id}/drafts", tags=["drafts"])


class DraftReviewPayload(BaseModel):
    verdicts: List[Dict[str, Any]] = Field(default_factory=list)
    uncited_assertions: List[Dict[str, Any]] = Field(default_factory=list)
    summary: Dict[str, int] = Field(default_factory=dict)
    coverage: Dict[str, Any] = Field(default_factory=dict)
    fully_verified: bool = False
    claims: List[Dict[str, Any]] = Field(default_factory=list)
    docs_checked: int = 0
    docs_skipped: int = 0
    duration_ms: int = 0


class DraftReviewResponse(BaseModel):
    id: UUID
    project_id: UUID
    base_draft_id: Optional[UUID] = None
    candidate_content_hash: str
    candidate_content: str
    source_document_ids: List[UUID]
    review: DraftReviewPayload
    outcome: str
    created_at: datetime


class DraftReviewListResponse(BaseModel):
    reviews: List[DraftReviewResponse]


class DraftTaskStatusResponse(BaseModel):
    """Draft task status: live cache, or the retained ``draft_task_results`` row."""

    # The live payload also carries document_ids, selection_mode, ...
    model_config = ConfigDict(extra="allow")

    task_id: str
    status: str
    progress: int = 0
    current_step: str = ""
    started_at: str
    updated_at: Optional[str] = None
    draft_id: Optional[str] = None
    duration: Optional[float] = None
    artifact_version: Optional[int] = None
    artifact_hash: Optional[str] = None
    error_code: Optional[str] = None
    state_source: Literal["cache", "database"]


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


async def _release_fields(
    db: AsyncSession, project_id: UUID, draft: Any
) -> Dict[str, Any]:
    status_by_id = await draft_release_service.statuses(db, project_id, [draft.id])
    return {
        "release_status": status_by_id[draft.id],
        "content_hash": claim_rules.content_hash(draft.content),
    }


# ============================================================================
# Draft Generation (T079)
# ============================================================================


@router.post("", status_code=202)
async def generate_draft(
    project_id: UUID,
    themes: List[str] = Query(
        ...,
        max_length=500,
        description="Themes to focus on (max 10 items, 500 chars each)",
    ),
    document_ids: Optional[List[UUID]] = Query(
        None, description="Specific documents to include"
    ),
    style: str = Query(
        "academic", description="Writing style: academic, technical, summary"
    ),
    max_sections: int = Query(5, ge=2, le=10, description="Maximum number of sections"),
    include_abstract: bool = Query(True, description="Include an abstract"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Generate a literature review draft from project documents.

    Returns a task_id that can be used to check generation status.
    Generation runs asynchronously in the background.
    """
    if len(themes) > 10:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Maximum 10 themes allowed",
        )
    if any(len(theme) > 500 for theme in themes):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Each theme must be 500 characters or fewer",
        )

    # Validate project ownership
    await _validate_project_ownership(project_id, current_user, db, ResearchAction.EDIT)

    service = DraftGenerationService(db)

    try:
        result = await service.generate_draft(
            project_id=project_id,
            user_id=current_user.id,
            themes=themes,
            document_ids=document_ids,
            style=style,
            max_sections=max_sections,
            include_abstract=include_abstract,
        )
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid draft generation request.",
        ) from None

    if result.get("error_category") == "draft_generation_conflict":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A draft generation is already active for this project.",
        )

    if result.get("error_category") == "draft_generation_rate_limited":
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Draft generation budget reached; retry later.",
        )

    return result


# ============================================================================
# Draft Listing (T080)
# ============================================================================


@router.get("/reviews", response_model=DraftReviewListResponse)
async def list_draft_reviews(
    project_id: UUID,
    limit: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List durable candidate reviews, including blocked candidates."""
    await _validate_project_ownership(project_id, current_user, db)
    reviews = list(
        (
            await db.execute(
                select(DraftReview)
                .where(
                    DraftReview.project_id == project_id,
                    DraftReview.is_deleted.is_(False),
                )
                .order_by(DraftReview.created_at.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return {"reviews": [review.to_frontend_format() for review in reviews]}


@router.get("")
async def list_drafts(
    project_id: UUID,
    include_content: bool = Query(False, description="Include full content"),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    List all drafts for a project.

    Returns drafts ordered by version (newest first).
    """
    # Validate project ownership
    await _validate_project_ownership(project_id, current_user, db)

    service = DraftGenerationService(db)

    result = await service.list_drafts(
        project_id=project_id,
        include_content=include_content,
        skip=skip,
        limit=limit,
    )

    release = await draft_release_service.statuses(
        db, project_id, [draft.id for draft in result["drafts"]]
    )
    drafts = []
    for draft in result["drafts"]:
        draft_data = {
            "id": str(draft.id),
            "project_id": str(draft.project_id),
            "version": draft.version,
            "title": draft.title,
            "themes": draft.themes,
            "word_count": draft.word_count,
            "citation_count": draft.citation_count,
            "is_current": draft.is_current,
            "created_at": draft.created_at.isoformat() if draft.created_at else None,
            # GOO-307: candidate until promoted; is_current never verifies.
            "release_status": release[draft.id],
            "content_hash": claim_rules.content_hash(draft.content),
        }
        if include_content:
            draft_data["content"] = draft.content
        drafts.append(draft_data)

    return {
        "drafts": drafts,
        "total": result["total"],
        "skip": result["skip"],
        "limit": result["limit"],
    }


# ============================================================================
# Draft Detail Endpoints (T081)
# ============================================================================


@router.get("/current")
async def get_current_draft(
    project_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get the current (latest) draft for a project."""
    # Validate project ownership
    await _validate_project_ownership(project_id, current_user, db)

    service = DraftGenerationService(db)

    draft = await service.get_draft(project_id, current_only=True)
    if not draft:
        raise HTTPException(status_code=404, detail="No current draft found")

    return {
        "id": str(draft.id),
        "project_id": str(draft.project_id),
        "version": draft.version,
        "title": draft.title,
        "content": draft.content,
        "themes": draft.themes,
        "word_count": draft.word_count,
        "citation_count": draft.citation_count,
        "generation_params": draft.generation_params,
        "is_current": draft.is_current,
        "created_at": draft.created_at.isoformat() if draft.created_at else None,
        **(await _release_fields(db, project_id, draft)),
    }


@router.get("/{draft_id:uuid}")
async def get_draft(
    project_id: UUID,
    draft_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get a specific draft by ID."""
    # Validate project ownership
    await _validate_project_ownership(project_id, current_user, db)

    service = DraftGenerationService(db)

    draft = await service.get_draft(project_id, draft_id=draft_id)
    if not draft:
        raise HTTPException(status_code=404, detail="Draft not found")

    return {
        "id": str(draft.id),
        "project_id": str(draft.project_id),
        "version": draft.version,
        "title": draft.title,
        "content": draft.content,
        "themes": draft.themes,
        "word_count": draft.word_count,
        "citation_count": draft.citation_count,
        "generation_params": draft.generation_params,
        "is_current": draft.is_current,
        "created_at": draft.created_at.isoformat() if draft.created_at else None,
        **(await _release_fields(db, project_id, draft)),
    }


@router.delete("/{draft_id:uuid}")
async def delete_draft(
    project_id: UUID,
    draft_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete a specific draft."""
    # Validate project ownership
    await _validate_project_ownership(project_id, current_user, db, ResearchAction.EDIT)

    service = DraftGenerationService(db)

    try:
        success = await service.delete_draft(project_id, draft_id)
    except DraftRetainedError:
        raise HTTPException(
            status_code=409, detail="Draft has claims; it is retained as evidence"
        ) from None
    if not success:
        raise HTTPException(status_code=404, detail="Draft not found")

    return {"message": "Draft deleted", "draft_id": str(draft_id)}


# ============================================================================
# Verified release (GOO-307)
# ============================================================================


@router.get(
    "/{draft_id:uuid}/versions/{version}/release",
    response_model=ReleaseCheckResponse,
)
async def get_draft_release(
    project_id: UUID,
    draft_id: UUID,
    version: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ReleaseCheckResponse:
    """Release status, every blocker and the invalidation report (VIEW)."""
    context = await resolve_project(db, project_id, current_user.id)
    return await draft_release_service.check(db, context, draft_id, version)


@router.post(
    "/{draft_id:uuid}/versions/{version}/promote",
    status_code=201,
    response_model=DraftReleaseResponse,
)
async def promote_draft(
    project_id: UUID,
    draft_id: UUID,
    version: int,
    body: DraftPromoteRequest,
    response: Response,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DraftReleaseResponse:
    """Promote this exact version to verified (adjudicator or supervisor).

    201 new, 200 replayed; 409 blocked (every blocker listed), content
    changed or stale; 403 without the role."""
    context = await resolve_project(
        db, project_id, current_user.id, ResearchAction.RELEASE
    )
    try:
        release, replayed = await draft_release_service.promote(
            db, context, current_user.id, draft_id, version, body
        )
    except draft_release_service.ReleaseBlocked as blocked:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "release_blocked",
                "blockers": [
                    b.model_dump(mode="json")
                    for b in draft_release_service.blocker_models(blocked.blockers)
                ],
            },
        ) from None
    if replayed:
        response.status_code = 200
    return release


# ============================================================================
# Draft Citations (T082)
# ============================================================================


@router.get("/{draft_id:uuid}/citations")
async def get_draft_citations(
    project_id: UUID,
    draft_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get citations mapped to [Doc N] indices for a draft."""
    # Validate project ownership
    await _validate_project_ownership(project_id, current_user, db)

    service = DraftGenerationService(db)

    citations = await service.get_draft_citations(project_id, draft_id)

    return {
        "citations": [
            {
                "id": str(c.id),
                "citation_index": c.citation_index,
                "document_id": str(c.document_id) if c.document_id else None,
                "citation_id": str(c.citation_id) if c.citation_id else None,
                "snippet": c.snippet,
                "context": c.context,
            }
            for c in citations
        ],
        "total": len(citations),
    }


# ============================================================================
# Draft Comparison (T083)
# ============================================================================


@router.get("/compare")
async def compare_drafts(
    project_id: UUID,
    version_a: int = Query(..., description="First version to compare"),
    version_b: int = Query(..., description="Second version to compare"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Compare two draft versions."""
    # Validate project ownership
    await _validate_project_ownership(project_id, current_user, db)

    service = DraftGenerationService(db)

    result = await service.compare_drafts(project_id, version_a, version_b)

    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])

    return result


@router.get("/diff", response_model=DraftDiffResponse)
async def diff_drafts(
    project_id: UUID,
    from_draft_id: UUID = Query(..., description="Base saved version"),
    to_draft_id: UUID = Query(..., description="Revised saved version"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DraftDiffResponse:
    """GOO-314: sentence-level anchored diff between two saved versions."""
    await _validate_project_ownership(project_id, current_user, db)
    result = await DraftGenerationService(db).diff_drafts(
        project_id, from_draft_id, to_draft_id
    )
    if result is None:
        raise HTTPException(status_code=404, detail="Draft not found")
    return DraftDiffResponse.model_validate(result)


# ============================================================================
# Draft Export (T084)
# ============================================================================


@router.post("/{draft_id:uuid}/export")
async def export_draft(
    project_id: UUID,
    draft_id: UUID,
    format: str = Query(
        "markdown", description="Export format: markdown, latex, csl-json, ris"
    ),
    include_bibliography: bool = Query(True, description="Include bibliography"),
    bib_format: str = Query("bibtex", description="Bibliography format"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Export draft to LaTeX (.tex + .bib) or Markdown, or its references
    alone as CSL JSON or RIS (GOO-317; ``X-Reference-Omissions`` counts the
    fields left out because the record lacks them)."""
    # Validate project ownership
    await _validate_project_ownership(project_id, current_user, db)

    service = DraftGenerationService(db)

    result = await service.export_draft(
        project_id=project_id,
        draft_id=draft_id,
        format=format,
        include_bibliography=include_bibliography,
        bib_format=bib_format,
    )

    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])

    if result.get("format") == "markdown":
        filename = result.get("filename") or "draft.md"
        return PlainTextResponse(
            content=result.get("content", ""),
            media_type=result.get("mime_type", "text/markdown"),
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    if result.get("format") in REFERENCE_FILES:
        return Response(
            content=str(result["content"]).encode("utf-8"),
            media_type=result["mime_type"],
            headers={
                "Content-Disposition": f'attachment; filename="{result["filename"]}"',
                "X-Reference-Omissions": str(len(result["omissions"])),
            },
        )

    if result.get("format") == "latex":
        files = result.get("files") or []
        if not files:
            raise HTTPException(status_code=500, detail="No LaTeX files generated")

        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(
            zip_buffer, mode="w", compression=zipfile.ZIP_DEFLATED
        ) as zip_file:
            for file_data in files:
                name = file_data.get("filename")
                content = file_data.get("content", "")
                if not name:
                    continue
                # GOO-394: writestr(name) stamps the build clock, so equal
                # drafts gave unequal zips. Pin it; 0o600 and DEFLATE are what
                # writestr(name) already set, so only the timestamp changed.
                info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o600 << 16
                zip_file.writestr(info, content)

        zip_buffer.seek(0)
        filename = (result.get("files", [{}])[0].get("filename", "draft.tex")).replace(
            ".tex", ".zip"
        )
        return Response(
            content=zip_buffer.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    return result


# ============================================================================
# Generation Status (T085)
# ============================================================================


@router.get("/status", response_model=DraftTaskStatusResponse)
async def get_generation_status(
    project_id: UUID,
    task_id: Optional[str] = Query(
        None, description="Optional task ID. If omitted, returns latest project status"
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get generation status for a task or the latest project generation."""
    # Validate project ownership
    await _validate_project_ownership(project_id, current_user, db)

    row = None
    if task_id:
        generation_status = await DraftGenerationService.get_status_shared(task_id)
        # The retained row is the record. Scope-check it before reconciling:
        # only the owner's read may commit a stale row's interrupt flip.
        row = await get_task_result(db, task_id)
        if (
            row is not None
            and row.collection_id == project_id
            and row.actor_user_id == current_user.id
        ):
            row = await reconcile_task(db, task_id)
    else:
        generation_status = DraftGenerationService.get_latest_status(
            project_id=project_id,
            user_id=current_user.id,
        )

    if row is not None:
        if row.collection_id != project_id or row.actor_user_id != current_user.id:
            raise HTTPException(status_code=404, detail="Task not found")
    else:
        if not generation_status:
            raise HTTPException(status_code=404, detail="Task not found")

        if generation_status.get("project_id") != str(project_id):
            raise HTTPException(status_code=404, detail="Task not found")

        if generation_status.get("user_id") != str(current_user.id):
            raise HTTPException(status_code=404, detail="Task not found")

    if row is not None and (generation_status is None or row.state != "running"):
        return {
            "started_at": row.started_at.isoformat(),
            "updated_at": row.terminal_at.isoformat() if row.terminal_at else None,
            **(generation_status or {}),
            "task_id": row.task_id,
            "status": row.state,
            "draft_id": str(row.artifact_id) if row.artifact_id else None,
            "artifact_version": row.artifact_version,
            "artifact_hash": row.artifact_hash,
            "error_code": row.error_code,
            "state_source": "database",
        }
    return {**(generation_status or {}), "state_source": "cache"}


@router.get("/status/{task_id}", response_model=DraftTaskStatusResponse)
async def get_generation_status_by_task(
    project_id: UUID,
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Backward-compatible status endpoint using task_id in path."""
    return await get_generation_status(
        project_id=project_id,
        task_id=task_id,
        current_user=current_user,
        db=db,
    )


# ============================================================================
# Cancel Generation (T086)
# ============================================================================


@router.post("/cancel")
async def cancel_generation(
    project_id: UUID,
    task_id: Optional[str] = Query(
        None,
        description="Optional task ID. If omitted, cancels latest active generation",
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Cancel a task or latest active generation for the project."""
    # Validate project ownership
    await _validate_project_ownership(project_id, current_user, db, ResearchAction.EDIT)

    if task_id:
        generation_status = DraftGenerationService.get_status(task_id)
        if not generation_status:
            # Another replica may own the task: the retained row is the record.
            row = await get_task_result(db, task_id)
            if (
                row is None
                or row.collection_id != project_id
                or row.actor_user_id != current_user.id
            ):
                raise HTTPException(status_code=404, detail="Task not found")
        elif generation_status.get("project_id") != str(project_id):
            raise HTTPException(status_code=404, detail="Task not found")
        elif generation_status.get("user_id") != str(current_user.id):
            raise HTTPException(status_code=404, detail="Task not found")
        cancelled = await DraftGenerationService.cancel_task(db, task_id)
    else:
        latest_task_id, cancelled = await DraftGenerationService.cancel_latest_task(
            db,
            project_id=project_id,
            user_id=current_user.id,
        )
        if latest_task_id is None:
            raise HTTPException(
                status_code=400,
                detail="Cannot cancel: no draft generation is in progress",
            )
        task_id = latest_task_id

    # Already finished, per this process's status (None) or the retained
    # row (False): nothing was cancelled.
    if not cancelled:
        raise HTTPException(status_code=409, detail="Task already finished")

    await DraftGenerationService.publish_status(task_id)
    return {"message": "Generation cancelled", "task_id": task_id, "cancelled": True}


@router.post("/cancel/{task_id}")
async def cancel_generation_by_task(
    project_id: UUID,
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Backward-compatible cancel endpoint using task_id in path."""
    return await cancel_generation(
        project_id=project_id,
        task_id=task_id,
        current_user=current_user,
        db=db,
    )
