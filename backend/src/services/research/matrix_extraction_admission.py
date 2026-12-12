"""Durable admission, dispatch, and terminal accounting for paid matrix work.

A committed run is both the rolling budget debit and the outbox entry. Every
writer locks its organization row before counting and reserving, so independent
API replicas cannot admit the same last unit of capacity. The partial unique
pair index is the final guard against duplicate in-flight paid work.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Literal
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.core.config import settings
from src.core.database import AsyncSessionLocal
from src.models.document import Document
from src.models.extraction_matrix import (
    ExtractionFormVersion,
    ExtractionMatrix,
    MatrixExtractionPair,
    MatrixExtractionRun,
)
from src.models.organization import Organization
from src.services.research.extraction_forms_service import document_pins
from src.services.research.source_anchors import plan_windows
from src.services.research_engine.project_access import project_documents_query

logger = get_logger()

# Celery's hard time limit is 600s. A running lease must outlive that limit so
# no reconciler can start another paid worker while the first remains alive.
RUN_LEASE = timedelta(minutes=15)
QUEUE_LEASE = timedelta(hours=1)
DISPATCH_RETRY = timedelta(minutes=1)
BUDGET_WINDOW = timedelta(hours=1)
MAX_RUN_ATTEMPTS = 3
MAX_RELAY_BATCH = 25

AdmissionStatus = Literal["accepted", "already_pending", "budget_exceeded"]


@dataclass(frozen=True)
class Admission:
    status: AdmissionStatus
    task_id: str | None
    document_count: int = 0
    already_pending_document_ids: tuple[str, ...] = ()


def _estimated_tokens(contents: list[str | None], columns: list[dict[str, Any]]) -> int:
    """Bound input by UTF-8 bytes and add the maximum output for every call."""
    field_bytes = len(json.dumps(columns, ensure_ascii=False).encode("utf-8"))
    total = 0
    for source_text in contents:
        content = source_text or ""
        windows = plan_windows(len(content)) or [(0, 0)]
        total += sum(
            len(content[start:end].encode("utf-8")) + field_bytes + 3_000
            for start, end in windows
        )
    return max(1, total)


async def reserve(
    db: AsyncSession,
    *,
    matrix: Any,
    organization_id: UUID,
    user_id: UUID,
    task_kwargs: dict[str, Any],
) -> Admission:
    """Commit a bounded run before any broker publish can occur.

    An entirely repeated input returns its single existing task, or an
    explicit already-pending result when multiple runs cover the batch.
    A mixed batch reserves only its new pairs.
    """
    requested = list(
        dict.fromkeys(UUID(str(value)) for value in task_kwargs["document_ids"])
    )
    if not requested:
        raise HTTPException(status_code=409, detail="No documents to extract")
    version_id = UUID(str(task_kwargs["form_version_id"]))
    task_id = str(task_kwargs["task_id"])

    # Serialize every reservation in this org, across projects and API pods.
    org = (
        await db.execute(
            select(Organization.id)
            .where(
                Organization.id == organization_id, Organization.is_deleted.is_(False)
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if org is None:
        await db.commit()
        raise HTTPException(status_code=409, detail="Organization is unavailable")

    # Deletion updates this row before cancelling unstarted runs. Holding a
    # shared lock until the reservation commits makes that cancellation see
    # every run admitted before deletion, and rejects admissions after it.
    live_matrix = (
        await db.execute(
            select(ExtractionMatrix.id)
            .where(
                ExtractionMatrix.id == matrix.id,
                ExtractionMatrix.project_id == matrix.project_id,
                ExtractionMatrix.is_deleted.is_(False),
            )
            .with_for_update(read=True)
        )
    ).scalar_one_or_none()
    if live_matrix is None:
        await db.commit()
        raise HTTPException(status_code=404, detail="Matrix not found")

    documents = (
        await db.execute(
            project_documents_query(matrix.project_id)
            .with_only_columns(
                Document.id, Document.content_text, Document.checksum_sha256
            )
            .where(Document.id.in_(requested))
        )
    ).all()
    by_id = {
        doc_id: SimpleNamespace(content_text=content, checksum_sha256=checksum)
        for doc_id, content, checksum in documents
    }
    if len(by_id) != len(requested):
        await db.commit()
        raise HTTPException(status_code=404, detail="Document not found in project")
    # Repin both the source checksum and extracted text under the admission
    # lock. A stable file checksum must not hide later, longer OCR text.
    pins = {str(doc_id): document_pins(by_id[doc_id]) for doc_id in requested}
    source_hashes = {doc_id: pair[0] for doc_id, pair in pins.items()}
    text_hashes = {doc_id: pair[1] for doc_id, pair in pins.items()}
    fields = (
        await db.execute(
            select(ExtractionFormVersion.fields).where(
                ExtractionFormVersion.id == version_id,
                ExtractionFormVersion.matrix_id == matrix.id,
            )
        )
    ).scalar_one_or_none()
    if fields is None:
        await db.commit()
        raise HTTPException(
            status_code=409, detail="Extraction form version unavailable"
        )

    active_pairs = (
        (
            await db.execute(
                select(MatrixExtractionPair).where(
                    MatrixExtractionPair.matrix_id == matrix.id,
                    MatrixExtractionPair.form_version_id == version_id,
                    MatrixExtractionPair.document_id.in_(requested),
                    MatrixExtractionPair.terminal_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    existing = {
        pair.document_id: pair.run_id
        for pair in active_pairs
        if pair.source_hash == source_hashes[str(pair.document_id)]
        and pair.text_sha256 == text_hashes[str(pair.document_id)]
    }
    already_pending_document_ids = tuple(
        str(doc_id) for doc_id in requested if doc_id in existing
    )
    new_ids = [doc_id for doc_id in requested if doc_id not in existing]
    if not new_ids:
        run_ids = set(existing.values())
        existing_task = None
        if len(run_ids) == 1:
            existing_task = (
                await db.execute(
                    select(MatrixExtractionRun.task_id).where(
                        MatrixExtractionRun.id == next(iter(run_ids))
                    )
                )
            ).scalar_one_or_none()
        # The caller may keep using ORM objects loaded before this reservation.
        # Commit releases the read-only row lock without expiring those objects.
        await db.commit()
        return Admission(
            "already_pending", existing_task, 0, already_pending_document_ids
        )

    cost = _estimated_tokens([by_id[doc_id].content_text for doc_id in new_ids], fields)
    admitted_at = datetime.now(timezone.utc)
    cutoff = admitted_at - BUDGET_WINDOW
    counted = or_(
        MatrixExtractionRun.created_at >= cutoff,
        MatrixExtractionRun.terminal_at.is_(None),
    )
    org_total = (
        await db.execute(
            select(func.coalesce(func.sum(MatrixExtractionRun.cost_units), 0)).where(
                MatrixExtractionRun.organization_id == organization_id, counted
            )
        )
    ).scalar_one()
    user_total = (
        await db.execute(
            select(func.coalesce(func.sum(MatrixExtractionRun.cost_units), 0)).where(
                MatrixExtractionRun.organization_id == organization_id,
                MatrixExtractionRun.user_id == user_id,
                counted,
            )
        )
    ).scalar_one()
    if (
        org_total + cost > settings.EXTRACTION_MATRIX_ORG_TOKENS_PER_HOUR
        or user_total + cost > settings.EXTRACTION_MATRIX_USER_TOKENS_PER_HOUR
    ):
        await db.commit()
        return Admission("budget_exceeded", None)

    payload = {
        **task_kwargs,
        "columns": fields,
        "document_ids": [str(doc_id) for doc_id in new_ids],
        "source_hashes": {
            str(doc_id): source_hashes[str(doc_id)] for doc_id in new_ids
        },
        "text_hashes": {str(doc_id): text_hashes[str(doc_id)] for doc_id in new_ids},
    }
    run = MatrixExtractionRun(
        task_id=task_id,
        matrix_id=matrix.id,
        project_id=matrix.project_id,
        organization_id=organization_id,
        user_id=user_id,
        form_version_id=version_id,
        payload=payload,
        cost_units=cost,
        status="pending",
        created_at=admitted_at,
        dispatch_after=admitted_at,
    )
    db.add(run)
    await db.flush()
    db.add_all(
        MatrixExtractionPair(
            run_id=run.id,
            matrix_id=matrix.id,
            document_id=doc_id,
            form_version_id=version_id,
            source_hash=source_hashes[str(doc_id)],
            text_sha256=text_hashes[str(doc_id)],
        )
        for doc_id in new_ids
    )
    await db.commit()
    return Admission("accepted", task_id, len(new_ids), already_pending_document_ids)


async def _end_run(
    db: AsyncSession,
    run: MatrixExtractionRun,
    *,
    status: Literal["completed", "failed", "cancelled"],
    document_results: dict[str, str] | None = None,
) -> None:
    now = datetime.now(timezone.utc)
    run.status = status
    run.terminal_at = now
    run.lease_until = None
    run.updated_at = now
    pairs = (
        (
            await db.execute(
                select(MatrixExtractionPair).where(
                    MatrixExtractionPair.run_id == run.id,
                    MatrixExtractionPair.terminal_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    for pair in pairs:
        pair.result = (document_results or {}).get(str(pair.document_id), status)
        pair.terminal_at = now


async def cancel_unstarted_for_matrix(db: AsyncSession, matrix_id: UUID) -> int:
    """Cancel committed work that cannot have started before matrix deletion."""
    runs = (
        (
            await db.execute(
                select(MatrixExtractionRun)
                .where(
                    MatrixExtractionRun.matrix_id == matrix_id,
                    MatrixExtractionRun.terminal_at.is_(None),
                    MatrixExtractionRun.run_attempts == 0,
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    for run in runs:
        await _end_run(db, run, status="cancelled")
    return len(runs)


async def dispatch(task_id: str) -> bool:
    """Publish a committed intent without failing its already-accepted caller."""
    try:
        return await _dispatch_once(task_id)
    except Exception:
        # The reservation already committed. A database error before publish
        # leaves it pending; one after publish leaves it dispatching. In both
        # cases the relay retries with the same task ID and worker claim.
        logger.exception(
            "matrix_extraction_dispatch_bookkeeping_failed", task_id=task_id
        )
        return False


async def _dispatch_once(task_id: str) -> bool:
    """Publish a committed intent; a failed or ambiguous publish remains due."""
    now = datetime.now(timezone.utc)
    async with AsyncSessionLocal() as db:
        run = (
            await db.execute(
                select(MatrixExtractionRun)
                .where(MatrixExtractionRun.task_id == task_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if run is None or run.terminal_at is not None:
            return False
        if run.status == "running":
            if run.lease_until is not None and run.lease_until > now:
                return False
            if run.run_attempts >= MAX_RUN_ATTEMPTS:
                await _end_run(db, run, status="failed")
                await db.commit()
                return False
        elif run.status in {"dispatching", "pending"}:
            if run.dispatch_after is not None and run.dispatch_after > now:
                return False
        elif run.status == "queued":
            if run.lease_until is not None and run.lease_until > now:
                return False
        else:
            return False
        run.status = "dispatching"
        run.dispatch_attempts += 1
        attempt = run.dispatch_attempts
        run.dispatch_after = now + DISPATCH_RETRY
        run.lease_until = None
        run.updated_at = now
        payload = dict(run.payload)
        await db.commit()

    from src.tasks.research_tasks import run_extraction_matrix

    try:
        await asyncio.to_thread(
            run_extraction_matrix.apply_async,
            kwargs=payload,
            task_id=task_id,
            queue="low_priority",
        )
    except Exception:
        # A broker response may fail after accepting the message. Republish
        # the same task id; the worker claim prevents concurrent paid work.
        logger.exception("matrix_extraction_dispatch_failed", task_id=task_id)
        return False

    async with AsyncSessionLocal() as db:
        run = (
            await db.execute(
                select(MatrixExtractionRun)
                .where(MatrixExtractionRun.task_id == task_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if (
            run is not None
            and run.status == "dispatching"
            and run.dispatch_attempts == attempt
        ):
            run.status = "queued"
            run.dispatched_at = datetime.now(timezone.utc)
            run.lease_until = run.dispatched_at + QUEUE_LEASE
            run.updated_at = run.dispatched_at
            await db.commit()
    return True


async def reconcile() -> int:
    """Retry ambiguous publishes and recover workers killed before terminal commit."""
    now = datetime.now(timezone.utc)
    async with AsyncSessionLocal() as db:
        task_ids = (
            (
                await db.execute(
                    select(MatrixExtractionRun.task_id)
                    .where(
                        MatrixExtractionRun.terminal_at.is_(None),
                        or_(
                            and_(
                                MatrixExtractionRun.status.in_(
                                    ("pending", "dispatching")
                                ),
                                or_(
                                    MatrixExtractionRun.dispatch_after.is_(None),
                                    MatrixExtractionRun.dispatch_after <= now,
                                ),
                            ),
                            and_(
                                MatrixExtractionRun.status.in_(("queued", "running")),
                                or_(
                                    MatrixExtractionRun.lease_until.is_(None),
                                    MatrixExtractionRun.lease_until <= now,
                                ),
                            ),
                        ),
                    )
                    .order_by(MatrixExtractionRun.created_at)
                    .limit(MAX_RELAY_BATCH)
                )
            )
            .scalars()
            .all()
        )
    for task_id in task_ids:
        await dispatch(task_id)
    return len(task_ids)


async def _claim(task_id: str) -> tuple[bool, dict[str, Any] | None]:
    """Claim one execution; pre-ledger tasks keep their existing path."""
    now = datetime.now(timezone.utc)
    async with AsyncSessionLocal() as db:
        run = (
            await db.execute(
                select(MatrixExtractionRun)
                .where(MatrixExtractionRun.task_id == task_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if run is None:
            return False, None
        if run.terminal_at is not None:
            return True, None
        if run.status == "running" and run.lease_until and run.lease_until > now:
            return True, None
        if run.run_attempts >= MAX_RUN_ATTEMPTS:
            await _end_run(db, run, status="failed")
            await db.commit()
            return True, None
        run.status = "running"
        run.run_attempts += 1
        run.lease_until = now + RUN_LEASE
        run.updated_at = now
        payload = dict(run.payload)
        await db.commit()
        return True, payload


async def _finish(task_id: str, outcome: dict[str, Any]) -> None:
    async with AsyncSessionLocal() as db:
        run = (
            await db.execute(
                select(MatrixExtractionRun)
                .where(MatrixExtractionRun.task_id == task_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if run is None or run.terminal_at is not None:
            return
        final_status: Literal["completed", "failed"] = (
            "failed" if outcome.get("status") == "failed" else "completed"
        )
        await _end_run(
            db, run, status=final_status, document_results=outcome.get("documents")
        )
        await db.commit()


async def execute_reserved_extraction(
    task_id: str, fallback_kwargs: dict[str, Any]
) -> None:
    """Run the pinned outbox payload; pre-migration messages retain old behavior."""
    managed, payload = await _claim(task_id)
    if managed and payload is None:
        return
    kwargs = payload if payload is not None else fallback_kwargs
    from src.services.research.extraction_matrix_service import ExtractionMatrixService

    outcome = await ExtractionMatrixService().run_background_extraction(
        matrix_id=UUID(str(kwargs["matrix_id"])),
        document_ids=[UUID(str(value)) for value in kwargs["document_ids"]],
        columns=kwargs["columns"],
        task_id=task_id,
        form_version_id=(
            UUID(str(kwargs["form_version_id"]))
            if kwargs.get("form_version_id")
            else None
        ),
        initiated_by_user_id=(
            UUID(str(kwargs["initiated_by_user_id"]))
            if kwargs.get("initiated_by_user_id")
            else None
        ),
        source_hashes=kwargs.get("source_hashes"),
        text_hashes=kwargs.get("text_hashes"),
    )
    if managed:
        await _finish(task_id, outcome or {"status": "failed"})


async def durable_status(db: AsyncSession, task_id: str) -> dict[str, Any] | None:
    """Status authority for committed runs, including broker and Redis outages."""
    run = (
        await db.execute(
            select(MatrixExtractionRun).where(MatrixExtractionRun.task_id == task_id)
        )
    ).scalar_one_or_none()
    if run is None:
        return None
    from src.services.research.extraction_matrix_service import ExtractionMatrixService

    cached = await ExtractionMatrixService.get_extraction_status(task_id) or {}
    state = (
        "pending" if run.status in {"pending", "dispatching", "queued"} else run.status
    )
    if run.terminal_at is not None:
        results = (
            (
                await db.execute(
                    select(MatrixExtractionPair.result).where(
                        MatrixExtractionPair.run_id == run.id
                    )
                )
            )
            .scalars()
            .all()
        )
        counts = {key: results.count(key) for key in ("completed", "failed", "skipped")}
    else:
        counts = {key: cached.get(key, 0) for key in ("completed", "failed", "skipped")}
    return {
        "task_id": task_id,
        "matrix_id": str(run.matrix_id),
        "status": state,
        "total": len(run.payload["document_ids"]),
        **counts,
        "extracted": counts["completed"],
        "error": cached.get("error") if state == "failed" else None,
        "updated_at": run.updated_at.isoformat(),
    }
