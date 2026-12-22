"""
Evidence Agreement Meter API endpoints
"""

import asyncio
import logging
import time
from threading import BoundedSemaphore, Lock
from typing import Annotated, Dict, List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BeforeValidator
from sqlalchemy import func, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from ...core.database import get_db_sync
from ...core.dependencies import get_current_user
from ...core.thread_offload import to_thread_finish_on_cancel
from ...middleware.rate_limiting import ApiRateLimiter
from ...models.document import Document, ProcessingStatus
from ...models.evidence import StanceClassificationModel
from ...services.evidence import (
    BatchClassificationLimitError,
    BatchClassificationTimeoutError,
    ConsensusCalculator,
    DuplicateSourceIdsError,
    EvidenceCacheService,
    EvidenceSourceLoader,
    EvidenceSourceSet,
    NoActiveSourcesError,
    SourceNotReadyError,
    SourceSetNotFoundError,
    StanceClassifier,
)
from ...services.evidence.source_loader import SourceTooLargeError, current_content_hash
from ...services.expensive_work_admission import (
    EXPENSIVE_WORK_WINDOW_SECONDS,
    admit_expensive_work_units,
)
from ...shared.utils import RateLimiterUnavailable
from .schemas import EvidenceBreakdown, EvidenceMeter, Stance, StanceBreakdownItem

logger = logging.getLogger(__name__)


# Rate limiter for evidence endpoints
class EvidenceRateLimiter:
    """Rate limiter for evidence API endpoints (async — audit I3)."""

    def __init__(self, max_requests: int = 60, window_minutes: int = 1):
        self.max_requests = max_requests
        self.window_minutes = window_minutes
        # Shared async facade: Redis-backed when REDIS_URL is set, with a
        # per-process in-memory fallback that still counts during an outage.
        self._rate_limiter = ApiRateLimiter()

    async def check_rate_limit(self, identifier: str) -> bool:
        """Check if request is allowed, raises HTTPException if not."""
        allowed, info = await self._rate_limiter.is_allowed(
            key=identifier,
            limit=self.max_requests,
            window=self.window_minutes * 60,
        )

        if not allowed:
            retry_after = info.get("retry_after", self.window_minutes * 60)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"Rate limit exceeded. Max {self.max_requests} requests "
                    f"per {self.window_minutes} minute(s)."
                ),
                headers={
                    "X-RateLimit-Limit": str(self.max_requests),
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(
                        int(
                            info.get(
                                "reset_time", time.time() + (self.window_minutes * 60)
                            )
                        )
                    ),
                    "Retry-After": str(retry_after),
                },
            )

        return True


evidence_rate_limiter = EvidenceRateLimiter(max_requests=60, window_minutes=1)


async def rate_limit_dependency(request: Request):
    """Dependency to enforce rate limiting"""
    client_ip = request.client.host if request.client else "unknown"
    route_name = request.url.path.rsplit("/", 1)[-1]
    rate_key = f"evidence:ip:{client_ip}:{route_name}"
    await evidence_rate_limiter.check_rate_limit(rate_key)
    return True


router = APIRouter()
PAID_CLASSIFICATION_MAX_SOURCES = 25
PAID_CLASSIFICATION_SOURCES_PER_UNIT = 5
METER_SOURCE_IDS_MAX_CHARS = 2048
_paid_batch_slots = BoundedSemaphore(2)
_source_load_slots = BoundedSemaphore(2)


class _SourceLoadPermit:
    """Transfer a reserved load slot to the worker without early release."""

    def __init__(self, slots: BoundedSemaphore) -> None:
        self._slots = slots
        self._lock = Lock()
        self._started = False
        self._released = False

    def start(self) -> bool:
        """False if the request ended before this worker could start."""
        with self._lock:
            if self._released:
                return False
            self._started = True
            return True

    def release(self) -> None:
        with self._lock:
            if not self._released:
                self._released = True
                self._slots.release()

    def cancel_if_unstarted(self) -> None:
        """Return a slot only when no worker can be using it."""
        with self._lock:
            if not self._started and not self._released:
                self._released = True
                self._slots.release()


def _reserve_source_load_slot() -> _SourceLoadPermit:
    if not _source_load_slots.acquire(blocking=False):
        raise HTTPException(
            status_code=429,
            detail="Evidence source loading is busy; retry shortly",
            headers={"Retry-After": "5"},
        )
    return _SourceLoadPermit(_source_load_slots)


def _reserve_paid_batch_slot() -> None:
    """Reject before loading sources when this worker's paid route is busy."""
    if not _paid_batch_slots.acquire(blocking=False):
        raise HTTPException(
            status_code=429,
            detail="Classification capacity is busy; retry shortly",
            headers={"Retry-After": "5"},
        )


def _validate_paid_request(claim: str, source_count: int) -> None:
    """Reject oversized paid inputs before loading documents or calling a model."""
    if len(claim) < 10 or len(claim) > 1000:
        raise HTTPException(
            status_code=400, detail="Claim must be 10 to 1000 characters"
        )
    if source_count > PAID_CLASSIFICATION_MAX_SOURCES:
        raise HTTPException(
            status_code=400,
            detail=f"Maximum {PAID_CLASSIFICATION_MAX_SOURCES} sources allowed for classification",
        )


async def _admit_paid_classification(user: object, source_count: int) -> None:
    """Debit shared org budget in bounded groups of five active sources."""
    user_id = getattr(user, "id", None)
    organization_id = getattr(user, "organization_id", None)
    if not user_id or not organization_id:
        raise HTTPException(
            status_code=403, detail="No organization associated with this account"
        )

    units = max(
        1,
        (source_count + PAID_CLASSIFICATION_SOURCES_PER_UNIT - 1)
        // PAID_CLASSIFICATION_SOURCES_PER_UNIT,
    )
    try:
        async with asyncio.timeout(5.0):
            allowed = await admit_expensive_work_units(
                user_id=user_id, organization_id=organization_id, units=units
            )
            if not allowed:
                raise HTTPException(
                    status_code=429,
                    detail="Paid research budget exhausted; retry later",
                    headers={"Retry-After": "60"},
                )
    except (TimeoutError, RateLimiterUnavailable):
        # A timed-out Redis script may have committed before its reply was
        # lost. Keep admission closed and cover the remaining budget window.
        now = int(time.time())
        retry_after = max(
            1, EXPENSIVE_WORK_WINDOW_SECONDS - now % EXPENSIVE_WORK_WINDOW_SECONDS
        )
        raise HTTPException(
            status_code=503,
            detail="Classification admission temporarily unavailable",
            headers={"Retry-After": str(retry_after)},
        ) from None


async def _classify_with_budget(
    *, user: object, claim: str, claim_hash: str, sources: List[Dict]
) -> List[Optional[Dict]]:
    """Reserve provider capacity and charge the org after a cache miss."""
    _reserve_paid_batch_slot()
    try:
        await _admit_paid_classification(user, len(sources))
        return await stance_classifier.classify_sources_batch(
            claim=claim, claim_hash=claim_hash, sources=sources
        )
    finally:
        _paid_batch_slots.release()


# GOO-643 / API-5: these routes use a sync Session. Its queries and commits run
# in a worker thread via the two helpers below so they never block the event
# loop; the session is used by one thread at a time, never concurrently.


def _load_sources_and_release(db: Session, *, load_permit: _SourceLoadPermit, **kwargs):
    """Load the claim's sources, build classifier inputs, release the
    connection (blocking; run with ``asyncio.to_thread``)."""
    if not load_permit.start():
        raise RuntimeError("source load was cancelled before its worker started")
    try:
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SET LOCAL lock_timeout = '2000ms'"))
        loaded = _load_sources_or_http_error(db, **kwargs)
        classifier_sources = [source.classifier_input() for source in loaded.sources]
        return loaded, classifier_sources
    finally:
        try:
            db.rollback()
        finally:
            load_permit.release()


def _save_and_commit(db: Session, **kwargs) -> int:
    """Upsert stance classifications and commit; roll back on failure
    (blocking; run with ``asyncio.to_thread``)."""
    try:
        saved_count = _save_stance_classifications(db=db, **kwargs)
        db.commit()
        return saved_count
    except Exception:
        db.rollback()
        raise


# Initialize services
cache_service = EvidenceCacheService()
stance_classifier = StanceClassifier(cache_service)
consensus_calculator = ConsensusCalculator()
source_loader = EvidenceSourceLoader()


def _classifier_version() -> str:
    """Read the classifier pipeline identity while tolerating test doubles."""
    classifier_version = getattr(stance_classifier, "classifier_version", None)
    if isinstance(classifier_version, str):
        return classifier_version
    return str(getattr(stance_classifier, "model_version"))


def _batch_classification_limit_detail() -> str:
    """Expose the authored limit reason, never text from the caught exception."""
    limit = stance_classifier.max_batch_sources
    # Use only the configured integer so the public reason follows limit changes
    # without admitting arbitrary configuration or exception text into responses.
    if type(limit) is not int or limit < 1:
        return "Batch classification limit exceeded"
    return f"Maximum {limit} sources allowed per batch classification request"


def _parse_source_id(value: object) -> UUID:
    """Parse classify request IDs while preserving the endpoint's 400 contract."""
    try:
        return UUID(str(value))
    except (AttributeError, TypeError, ValueError) as exc:
        # FastAPI normally turns UUID validation failures into a 422 before the
        # handler runs. The evidence API intentionally exposes malformed IDs as
        # a caller error (400), matching the meter endpoint and public contract.
        raise HTTPException(status_code=400, detail="Invalid source ID format") from exc


EvidenceSourceId = Annotated[UUID, BeforeValidator(_parse_source_id)]


def _load_sources_or_http_error(
    db: Session,
    *,
    organization_id: UUID | None,
    source_ids: List[UUID],
    claim: str,
) -> EvidenceSourceSet:
    """Translate source-boundary failures into the public API contract."""
    try:
        return source_loader.load(
            db,
            organization_id=organization_id,
            source_ids=source_ids,
            claim=claim,
        )
    except DuplicateSourceIdsError as exc:
        raise HTTPException(
            status_code=400, detail="Duplicate source IDs are not allowed"
        ) from exc
    except SourceSetNotFoundError as exc:
        raise HTTPException(
            status_code=404, detail="Sources not found or unavailable"
        ) from exc
    except SourceNotReadyError as exc:
        raise HTTPException(
            status_code=409,
            detail="One or more sources are not ready for evidence analysis",
        ) from exc
    except SourceTooLargeError as exc:
        raise HTTPException(
            status_code=413,
            detail="Evidence source text exceeds analysis limit",
        ) from exc
    except OperationalError as exc:
        code = getattr(exc.orig, "pgcode", None) or getattr(exc.orig, "sqlstate", None)
        if code != "55P03":
            raise
        raise HTTPException(
            status_code=503,
            detail="Evidence source is busy; retry shortly",
            headers={"Retry-After": "2"},
        ) from exc
    except NoActiveSourcesError as exc:
        raise HTTPException(
            status_code=400,
            detail="No active sources available for evidence analysis",
        ) from exc


def _save_stance_classifications(
    db: Session,
    classifications: List[Optional[Dict]],
    claim_hash: str,
    claim_text: str,
    classifier_version: str,
    organization_id,
) -> int:
    """
    Persist stance classifications with upsert semantics to avoid duplicate-key races.

    Uses PostgreSQL ON CONFLICT when available and a safe ORM fallback otherwise.

    ``organization_id`` is the tenant boundary — always taken from the authenticated
    user (never request input) and part of the upsert key, so two orgs analyzing the
    same claim/source/model are independent rows.
    """
    valid_classifications = [
        classification for classification in classifications if classification
    ]
    if not valid_classifications:
        return 0

    def _as_uuid(value: object) -> UUID:
        return value if isinstance(value, UUID) else UUID(str(value))

    def _org_as_uuid(value: object) -> UUID | None:
        # organization_id may legitimately be None for a user without an org; keep it
        # NULL rather than coercing. The /breakdown read explicitly rejects NULL-org
        # users, so NULL-org rows are never returned to anyone (fail-closed).
        if value is None:
            return None
        return value if isinstance(value, UUID) else UUID(str(value))

    org_uuid = _org_as_uuid(organization_id)

    rows = [
        {
            "claim_hash": claim_hash,
            "claim_text": claim_text,
            "source_id": _as_uuid(classification["source_id"]),
            "source_content_hash": classification.get("source_content_hash"),
            "organization_id": org_uuid,
            "stance": classification["stance"],
            "confidence": classification["confidence"],
            "justification_excerpt": classification.get("justification_excerpt"),
            "model_version": classifier_version,
            "inference_model_version": classification["model_version"],
        }
        for classification in valid_classifications
    ]

    dialect_name = db.bind.dialect.name if db.bind is not None else ""

    if dialect_name == "postgresql":
        insert_stmt = pg_insert(StanceClassificationModel).values(rows)
        upsert_stmt = insert_stmt.on_conflict_do_update(
            index_elements=[
                "claim_hash",
                "source_id",
                "model_version",
                "organization_id",
            ],
            set_={
                "stance": insert_stmt.excluded.stance,
                "confidence": insert_stmt.excluded.confidence,
                "justification_excerpt": insert_stmt.excluded.justification_excerpt,
                "claim_text": insert_stmt.excluded.claim_text,
                "source_content_hash": insert_stmt.excluded.source_content_hash,
                "inference_model_version": insert_stmt.excluded.inference_model_version,
                "updated_at": func.now(),
            },
        )
        db.execute(upsert_stmt)
        return len(rows)

    # SQLite/test fallback
    for row in rows:
        existing = (
            db.query(StanceClassificationModel)
            .filter(
                StanceClassificationModel.claim_hash == row["claim_hash"],
                StanceClassificationModel.source_id == row["source_id"],
                StanceClassificationModel.model_version == row["model_version"],
                StanceClassificationModel.organization_id == row["organization_id"],
            )
            .one_or_none()
        )
        if existing:
            existing.claim_text = row["claim_text"]
            existing.source_content_hash = row["source_content_hash"]
            existing.stance = row["stance"]
            existing.confidence = row["confidence"]
            existing.justification_excerpt = row["justification_excerpt"]
            existing.inference_model_version = row["inference_model_version"]
        else:
            db.add(StanceClassificationModel(**row))

    return len(rows)


def _generate_reproducibility_hash(
    claim_hash: str, source_ids: List[str], classifier_version: str
) -> str:
    """Generate reproducibility hash for API response"""
    return consensus_calculator._generate_reproducibility_hash(
        claim_hash, source_ids, classifier_version
    )


@router.get("/meter", response_model=EvidenceMeter)
async def get_evidence_meter(
    claim: str = Query(
        ..., min_length=10, max_length=1000, description="The claim to evaluate"
    ),
    source_ids: Optional[str] = Query(None, description="Comma-separated source IDs"),
    query_id: Optional[str] = Query(None, description="Optional query ID for context"),
    _rate_limit: bool = Depends(rate_limit_dependency),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db_sync),
):
    """
    Get consensus meter for a claim across sources

    Returns aggregated stance statistics and consensus level
    """

    try:
        # Parse source IDs if provided
        parsed_source_ids = []
        if source_ids:
            if len(source_ids) > METER_SOURCE_IDS_MAX_CHARS:
                raise HTTPException(
                    status_code=400, detail="source_ids parameter too long"
                )
            _validate_paid_request(claim, source_ids.count(",") + 1)
            try:
                parsed_source_ids = [UUID(s.strip()) for s in source_ids.split(",")]
            except ValueError:
                logger.warning("Invalid source ID format", exc_info=True)
                raise HTTPException(status_code=400, detail="Invalid source ID format")

        if not parsed_source_ids:
            raise HTTPException(status_code=400, detail="source_ids parameter required")

        try:
            stance_classifier.validate_batch_size(len(parsed_source_ids))
        except BatchClassificationLimitError as e:
            logger.warning("Batch classification limit exceeded", exc_info=True)
            raise HTTPException(
                status_code=400, detail=_batch_classification_limit_detail()
            ) from e

        load_permit = _reserve_source_load_slot()
        try:
            loaded, classifier_sources = await to_thread_finish_on_cancel(
                _load_sources_and_release,
                db,
                guard_session=db,
                load_permit=load_permit,
                organization_id=current_user.organization_id,
                source_ids=parsed_source_ids,
                claim=claim,
            )
        finally:
            load_permit.cancel_if_unstarted()
        source_revisions = loaded.revisions
        retracted_source_ids = list(loaded.withdrawn_source_ids)
        claim_hash = consensus_calculator._generate_claim_hash(claim)
        classifier_version = _classifier_version()

        # Check cache first (keyed by org — see cache_service.set_evidence_meter)
        cached_meter = await cache_service.get_evidence_meter(
            claim_hash,
            source_revisions,
            classifier_version,
            current_user.organization_id,
        )

        if cached_meter:
            logger.info(
                "Returning cached evidence meter claim_hash=%s source_count=%d",
                claim_hash,
                len(source_revisions),
            )
            cached_meter["cached"] = True
            return EvidenceMeter(**cached_meter)

        logger.info(
            "Classifying evidence sources claim_hash=%s source_count=%d",
            claim_hash,
            len(classifier_sources),
        )

        # Classify stances in parallel
        try:
            classifications = await _classify_with_budget(
                user=current_user,
                claim=claim,
                claim_hash=claim_hash,
                sources=classifier_sources,
            )
        except BatchClassificationLimitError:
            logger.warning("Batch classification limit exceeded", exc_info=True)
            raise HTTPException(
                status_code=400, detail=_batch_classification_limit_detail()
            )
        except BatchClassificationTimeoutError:
            logger.warning("Batch classification timed out", exc_info=True)
            raise HTTPException(
                status_code=504, detail="Batch classification timed out"
            )

        # Calculate consensus
        evidence_meter = consensus_calculator.calculate_consensus(
            claim=claim,
            classifications=classifications,
            retracted_source_ids=retracted_source_ids,
            source_revisions=source_revisions,
            classifier_version=classifier_version,
        )

        # Store in database (upsert to avoid duplicates/races)
        try:
            saved_count = await to_thread_finish_on_cancel(
                _save_and_commit,
                db,
                guard_session=db,
                classifications=classifications,
                claim_hash=claim_hash,
                claim_text=claim,
                classifier_version=classifier_version,
                organization_id=current_user.organization_id,
            )
            logger.info("Saved/upserted stance classifications count=%d", saved_count)
        except Exception as exc:
            logger.error("Failed to save stance classifications")
            raise HTTPException(
                status_code=500, detail="Failed to generate evidence meter"
            ) from exc

        # Cache the result — keyed by org so cross-tenant requests never share entries.
        # A partial meter (any source failed to classify) is never cached: the
        # key does not change when the provider recovers, so a cached outage
        # result would outlive the outage.
        if evidence_meter.failed_sources:
            logger.warning(
                "Evidence meter is partial; not caching claim_hash=%s "
                "failed_sources=%d source_count=%d",
                claim_hash,
                evidence_meter.failed_sources,
                len(source_revisions),
            )
        else:
            meter_dict = evidence_meter.model_dump()
            meter_dict["cached"] = False

            await cache_service.set_evidence_meter(
                claim_hash,
                source_revisions,
                classifier_version,
                current_user.organization_id,
                meter_dict,
                ttl=86400,  # 24 hour cache
            )

        logger.info(
            "Evidence meter generated claim_hash=%s source_count=%d",
            claim_hash,
            len(source_revisions),
        )
        return evidence_meter

    except HTTPException:
        raise
    except Exception:
        logger.error("Failed to generate evidence meter")
        raise HTTPException(status_code=500, detail="Failed to generate evidence meter")


@router.get("/breakdown", response_model=EvidenceBreakdown)
def get_evidence_breakdown(
    claim_hash: str = Query(..., description="SHA256 hash of claim"),
    stance_filter: Optional[Stance] = Query(
        None, description="Filter by specific stance"
    ),
    limit: int = Query(20, ge=1, le=100, description="Maximum sources to return"),
    offset: int = Query(0, ge=0, description="Number of sources to skip"),
    _rate_limit: bool = Depends(rate_limit_dependency),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db_sync),
):
    """
    Get detailed breakdown of source stances for a claim

    Returns individual source classifications with excerpts and confidence scores
    """

    try:
        # Fail closed for users without an org. SQLAlchemy compiles
        # ``Column == None`` to ``IS NULL``, which would otherwise match every NULL-org
        # row (a shared bucket across all such users) — a tenant-isolation gap. Reject
        # explicitly so no classifications are ever returned without a real org scope.
        # organization_id is always taken from the authenticated user, never request input.
        if current_user.organization_id is None:
            raise HTTPException(
                status_code=404, detail="No classifications found for this claim"
            )

        # Join classifications to their current, tenant-owned documents. This keeps
        # deleted, incomplete, and legacy rows out of the provenance response.
        query = (
            db.query(
                StanceClassificationModel.source_id,
                StanceClassificationModel.claim_text,
                StanceClassificationModel.stance,
                StanceClassificationModel.confidence,
                StanceClassificationModel.justification_excerpt,
                StanceClassificationModel.source_content_hash,
                Document.title,
                Document.content_text,
            )
            .join(Document, StanceClassificationModel.source_id == Document.id)
            .filter(
                StanceClassificationModel.claim_hash == claim_hash,
                StanceClassificationModel.model_version == _classifier_version(),
                StanceClassificationModel.organization_id
                == current_user.organization_id,
                StanceClassificationModel.claim_text.isnot(None),
                Document.organization_id == current_user.organization_id,
                Document.is_deleted.is_(False),
                Document.processing_status == ProcessingStatus.COMPLETED,
            )
            .order_by(
                StanceClassificationModel.confidence.desc(),
                StanceClassificationModel.source_id.asc(),
            )
        )

        if stance_filter:
            query = query.filter(
                StanceClassificationModel.stance == stance_filter.value
            )

        current_classifications = []
        visible_current_count = 0
        for candidate in query.yield_per(100):
            (
                source_id,
                claim_text,
                stance,
                confidence,
                justification_excerpt,
                source_content_hash,
                title,
                content_text,
            ) = candidate
            current_hash = current_content_hash(content_text)
            if current_hash is None or source_content_hash != current_hash:
                continue

            if visible_current_count < offset:
                visible_current_count += 1
                continue

            current_classifications.append(
                (
                    source_id,
                    claim_text,
                    stance,
                    confidence,
                    justification_excerpt,
                    title,
                )
            )
            visible_current_count += 1
            if len(current_classifications) >= limit:
                break

        classifications = current_classifications

        if not classifications:
            raise HTTPException(
                status_code=404, detail="No classifications found for this claim"
            )

        sources = []
        for (
            source_id,
            _claim_text,
            stance,
            confidence,
            justification_excerpt,
            title,
        ) in classifications:
            breakdown_item = StanceBreakdownItem(
                source_id=source_id,
                title=title,
                stance=Stance(getattr(stance, "value", stance)),
                confidence=confidence,
                justification_excerpt=justification_excerpt,
                is_retracted=False,
            )
            sources.append(breakdown_item)

        claim_text = classifications[0][1]

        breakdown = EvidenceBreakdown(
            claim=claim_text, claim_hash=claim_hash, sources=sources
        )

        logger.info(
            f"Evidence breakdown returned {len(sources)} sources for claim {claim_hash[:8]}..."
        )
        return breakdown

    except HTTPException:
        raise
    except Exception:
        logger.error("Failed to get evidence breakdown")
        raise HTTPException(status_code=500, detail="Failed to get evidence breakdown")


@router.post("/classify", status_code=201)
async def classify_sources_for_claim(
    claim: str,
    source_ids: List[EvidenceSourceId],
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db_sync),
):
    """
    Internal endpoint to classify sources for a claim

    This is used by other services to trigger stance classification
    """

    try:
        _validate_paid_request(claim, len(source_ids))
        try:
            stance_classifier.validate_batch_size(len(source_ids))
        except BatchClassificationLimitError as e:
            logger.warning("Batch classification limit exceeded", exc_info=True)
            raise HTTPException(
                status_code=400, detail=_batch_classification_limit_detail()
            ) from e

        load_permit = _reserve_source_load_slot()
        try:
            _loaded, classifier_sources = await to_thread_finish_on_cancel(
                _load_sources_and_release,
                db,
                guard_session=db,
                load_permit=load_permit,
                organization_id=current_user.organization_id,
                source_ids=source_ids,
                claim=claim,
            )
        finally:
            load_permit.cancel_if_unstarted()
        claim_hash = consensus_calculator._generate_claim_hash(claim)
        classifier_version = _classifier_version()

        # Classify stances
        try:
            classifications = await _classify_with_budget(
                user=current_user,
                claim=claim,
                claim_hash=claim_hash,
                sources=classifier_sources,
            )
        except BatchClassificationLimitError:
            logger.warning("Batch classification limit exceeded", exc_info=True)
            raise HTTPException(
                status_code=400, detail=_batch_classification_limit_detail()
            )
        except BatchClassificationTimeoutError:
            logger.warning("Batch classification timed out", exc_info=True)
            raise HTTPException(
                status_code=504, detail="Batch classification timed out"
            )

        # Store results in database (upsert to avoid duplicates/races)
        saved_count = await to_thread_finish_on_cancel(
            _save_and_commit,
            db,
            guard_session=db,
            classifications=classifications,
            claim_hash=claim_hash,
            claim_text=claim,
            classifier_version=classifier_version,
            organization_id=current_user.organization_id,
        )

        return {
            "status": "completed",
            "claim_hash": claim_hash,
            "classifications_created": saved_count,
            "total_sources": len(source_ids),
            "model_version": classifier_version,
        }

    except HTTPException:
        raise
    except Exception:
        await to_thread_finish_on_cancel(db.rollback, guard_session=db)
        logger.error("Failed to classify sources")
        raise HTTPException(status_code=500, detail="Classification failed")


# Health check endpoint
@router.get("/health")
async def health_check(_current_user=Depends(get_current_user)):
    """Health check for evidence meter service"""

    try:
        # Check cache service
        cache_connected = await cache_service._ensure_connected()

        return {
            "status": "healthy",
            "cache_connected": cache_connected,
            "model_version": _classifier_version(),
            "components": {
                "stance_classifier": "operational",
                "consensus_calculator": "operational",
                "cache_service": "operational" if cache_connected else "degraded",
            },
        }

    except Exception:
        logger.error("Health check failed", exc_info=True)
        return {"status": "unhealthy", "error": "Health check failed"}
