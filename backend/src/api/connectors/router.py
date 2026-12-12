"""REST API for external database connectors.

Provides endpoints to list available connectors, search across them,
and fetch individual records.
"""

from __future__ import annotations

import asyncio
import json
import math
import threading
from itertools import islice
from typing import Any, Dict, List, Optional
from weakref import ReferenceType, WeakKeyDictionary, ref

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field

from src.core.dependencies import get_current_user
from src.models.user import User
from src.services.connectors import connector_registry
from src.services.connectors.base import ConnectorCapability, ConnectorDomain
from src.services.connectors.outbound_permit import run_with_connector_slot
from src.services.connectors.pubmed import is_valid_pubmed_id
from src.services.expensive_work_admission import require_expensive_work_admission

logger = structlog.get_logger(__name__)

MAX_CONNECTOR_NAMES = 12
MAX_CONCURRENT_SEARCHES = 3
MAX_AGGREGATE_RESULTS = 100
MAX_AGGREGATE_RESULT_BYTES = 256 * 1024
MAX_RESULT_FIELD_CHARS = 512
MAX_METADATA_FIELDS = 16
MAX_METADATA_VALUE_CHARS = 256
MAX_AUTHORS = 8
MAX_FETCH_RESULT_BYTES = 256 * 1024
SEARCH_DEADLINE_SECONDS = 30

# One outbound slot pool per API worker event loop, shared by concurrent
# search and record-fetch requests. Redis admission bounds request starts
# across workers, while this semaphore bounds active calls only in one loop.
# Keep the value weak too: a contended asyncio.Semaphore stores its event loop,
# so a strong dictionary value would keep a closed loop alive indefinitely.
_connector_slots: WeakKeyDictionary[
    asyncio.AbstractEventLoop, ReferenceType[asyncio.Semaphore]
] = WeakKeyDictionary()
_connector_slots_lock = threading.Lock()


def _shared_connector_slots() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    with _connector_slots_lock:
        slots_ref = _connector_slots.get(loop)
        slots = slots_ref() if slots_ref is not None else None
        if slots is None:
            slots = asyncio.Semaphore(MAX_CONCURRENT_SEARCHES)
            _connector_slots[loop] = ref(slots)
    return slots


# Authentication enforced at the router level: every connector endpoint drives
# server-side external-database credentials, so all require an authenticated
# caller. They were previously unauthenticated and the tenancy middleware fails
# open on a missing token, so anonymous callers could list connectors and fetch
# arbitrary records.
router = APIRouter(
    prefix="/api/v1/connectors",
    tags=["connectors"],
    dependencies=[Depends(get_current_user)],
)


# ---- Request / Response models ----


class ConnectorSummary(BaseModel):
    name: str
    display_name: str
    description: str
    domains: List[str]
    capabilities: List[str]
    requires_api_key: bool
    available: bool


class SearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=500)
    connectors: Optional[List[str]] = Field(
        None,
        description="Connector names to search. None = all available; repeats are searched once.",
    )
    domain: Optional[str] = Field(None, description="Filter connectors by domain.")
    max_results: int = Field(10, ge=1, le=50)
    filters: Optional[Dict[str, Any]] = None


class SearchResultItem(BaseModel):
    id: str
    title: str
    source: str
    url: str
    content: str = ""
    authors: List[str] = Field(default_factory=list)
    published_date: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)
    document_type: str = "article"


class SearchResponse(BaseModel):
    query: str
    total_results: int
    results: List[SearchResultItem]
    connectors_searched: List[str]
    # Connectors that were attempted but raised — surfaced so a partial failure
    # (auth/upstream error) is distinguishable from "searched and found nothing"
    # instead of being silently swallowed.
    failed_connectors: List[str] = Field(default_factory=list)


def _bounded_metadata(metadata: Dict[str, Any]) -> Dict[str, Any]:
    """Keep useful scalar provider fields without returning raw records."""
    bounded: Dict[str, Any] = {}
    for key, value in islice(metadata.items(), MAX_METADATA_FIELDS):
        if not isinstance(key, str) or key == "raw":
            continue
        key = key[:MAX_RESULT_FIELD_CHARS]
        if isinstance(value, str):
            bounded[key] = value[:MAX_METADATA_VALUE_CHARS]
        elif value is None or isinstance(value, (bool, int)):
            bounded[key] = value
        elif isinstance(value, float) and math.isfinite(value):
            bounded[key] = value
        elif isinstance(value, list):
            bounded[key] = [
                item[:MAX_METADATA_VALUE_CHARS] if isinstance(item, str) else item
                for item in value[:MAX_AUTHORS]
                if isinstance(item, (str, bool, int))
                or isinstance(item, float)
                and math.isfinite(item)
            ]
    return bounded


def _bounded_result(result: Any, *, content_chars: int) -> SearchResultItem:
    return SearchResultItem(
        id=result.id,
        title=result.title[:MAX_RESULT_FIELD_CHARS],
        source=result.source[:MAX_RESULT_FIELD_CHARS],
        url=result.url,
        content=result.content[:content_chars],
        authors=[
            author[:MAX_RESULT_FIELD_CHARS] for author in result.authors[:MAX_AUTHORS]
        ],
        published_date=(
            result.published_date[:MAX_RESULT_FIELD_CHARS]
            if result.published_date is not None
            else None
        ),
        metadata=_bounded_metadata(result.metadata),
        document_type=result.document_type[:MAX_RESULT_FIELD_CHARS],
    )


# ---- Endpoints ----


@router.get("/", response_model=List[ConnectorSummary])
async def list_connectors(
    domain: Optional[str] = Query(None, description="Filter by domain"),
    available_only: bool = Query(True, description="Only show available connectors"),
) -> List[ConnectorSummary]:
    """List all registered external database connectors."""
    if domain:
        try:
            d = ConnectorDomain(domain)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="Invalid connector domain",
            )
        connectors = connector_registry.search_by_domain(d)
    elif available_only:
        connectors = connector_registry.list_available()
    else:
        connectors = connector_registry.list_all()

    return [
        ConnectorSummary(
            name=c.info.name,
            display_name=c.info.display_name,
            description=c.info.description,
            domains=[d.value for d in c.info.domains],
            capabilities=[cap.value for cap in c.info.capabilities],
            requires_api_key=c.info.requires_api_key,
            available=c.is_available(),
        )
        for c in connectors
    ]


@router.post("/search", response_model=SearchResponse)
async def search_connectors(
    body: SearchRequest, current_user: User = Depends(get_current_user)
) -> SearchResponse:
    """Search across one or more external database connectors."""

    # Determine which connectors to search
    if body.connectors:
        targets = []
        seen_names: set[str] = set()
        for name in body.connectors:
            if name in seen_names:
                continue
            if len(seen_names) >= MAX_CONNECTOR_NAMES:
                raise HTTPException(
                    status_code=422, detail="Too many distinct connectors requested"
                )
            seen_names.add(name)
            c = connector_registry.get(name)
            if c is None:
                raise HTTPException(status_code=404, detail="Connector not found")
            if not c.is_available():
                raise HTTPException(
                    status_code=503,
                    detail="Connector is not available",
                )
            targets.append(c)
    elif body.domain:
        try:
            d = ConnectorDomain(body.domain)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid connector domain")
        targets = connector_registry.search_by_domain(d)
    else:
        targets = connector_registry.list_available()

    if len(targets) > MAX_CONNECTOR_NAMES:
        raise HTTPException(
            status_code=503, detail="Too many connectors available for one search"
        )

    if not targets:
        return SearchResponse(
            query=body.query,
            total_results=0,
            results=[],
            connectors_searched=[],
        )

    # Semantic validation must precede the shared debit: unknown/unavailable
    # names and an oversized implicit selection perform no outbound work.
    await require_expensive_work_admission(current_user)

    # Slots are shared by requests on this worker loop. The permit stays with
    # still-running connector work after a request timeout or cancellation.
    semaphore = _shared_connector_slots()

    async def search_one(connector: Any) -> Any:
        return await run_with_connector_slot(
            semaphore,
            lambda: connector.search(
                body.query, max_results=body.max_results, filters=body.filters
            ),
        )

    try:
        async with asyncio.timeout(SEARCH_DEADLINE_SECONDS):
            all_results = await asyncio.gather(
                *(search_one(c) for c in targets), return_exceptions=True
            )
    except TimeoutError:
        raise HTTPException(
            status_code=503, detail="Connector search timed out"
        ) from None

    merged: List[SearchResultItem] = []
    result_bytes = 0
    searched: List[str] = []
    failed: List[str] = []
    from src.core.async_utils import reraise_if_cancelled

    for connector, result in zip(targets, all_results):
        searched.append(connector.info.name)
        reraise_if_cancelled(result)
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            # A connector raising must not vanish: log it and report it as a
            # failed connector so the caller knows the result set is partial.
            logger.warning(
                "connector_search_failed",
                connector=connector.info.name,
                error=str(result),
                error_type=type(result).__name__,
            )
            failed.append(connector.info.name)
            continue
        for r in result[: max(0, MAX_AGGREGATE_RESULTS - len(merged))]:
            # An ID or URL this long cannot fit the byte budget. Check before
            # projecting or serializing provider-controlled strings.
            if (
                len(r.id) > MAX_AGGREGATE_RESULT_BYTES
                or len(r.url) > MAX_AGGREGATE_RESULT_BYTES
            ):
                continue
            item = _bounded_result(r, content_chars=500)
            encoded_bytes = len(
                json.dumps(item.model_dump(), ensure_ascii=True).encode("utf-8")
            )
            if result_bytes + encoded_bytes > MAX_AGGREGATE_RESULT_BYTES:
                continue
            merged.append(item)
            result_bytes += encoded_bytes

    return SearchResponse(
        query=body.query,
        total_results=len(merged),
        results=merged,
        connectors_searched=searched,
        failed_connectors=failed,
    )


@router.get("/{connector_name}/{record_id}")
# Leave the return untyped to preserve this route's existing OpenAPI schema.
async def fetch_record(  # type: ignore[no-untyped-def]
    connector_name: str,
    record_id: str,
    current_user: User = Depends(get_current_user),
):
    """Fetch a single record from a specific connector by ID."""
    if connector_name == "pubmed" and not is_valid_pubmed_id(record_id):
        raise HTTPException(status_code=422, detail="Expected one numeric PubMed ID")
    connector = connector_registry.get(connector_name)
    if connector is None:
        raise HTTPException(status_code=404, detail="Connector not found")
    if not connector.is_available():
        raise HTTPException(
            status_code=503,
            detail="Connector is not available",
        )
    if ConnectorCapability.FETCH not in connector.info.capabilities:
        raise HTTPException(
            status_code=404,
            detail="Record not found",
        )

    await require_expensive_work_admission(current_user)
    try:
        async with asyncio.timeout(SEARCH_DEADLINE_SECONDS):
            result = await run_with_connector_slot(
                _shared_connector_slots(), lambda: connector.fetch_by_id(record_id)
            )
    except TimeoutError:
        raise HTTPException(
            status_code=503, detail="Connector fetch timed out"
        ) from None
    if result is None:
        raise HTTPException(
            status_code=404,
            detail="Record not found",
        )

    payload = {
        "id": result.id,
        "title": result.title,
        "source": result.source,
        "url": result.url,
        "content": result.content,
        "authors": result.authors,
        "published_date": result.published_date,
        "metadata": result.metadata,
        "document_type": result.document_type,
    }
    # Fetch is a detail API: preserve complete small records, including nested
    # metadata. Reject an oversized provider record explicitly instead of
    # silently removing its content or fields.
    encoded = jsonable_encoder(payload)
    if (
        len(json.dumps(encoded, ensure_ascii=True).encode("utf-8"))
        > MAX_FETCH_RESULT_BYTES
    ):
        raise HTTPException(
            status_code=502, detail="Provider record exceeds size limit"
        )
    return encoded
