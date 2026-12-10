"""
Knowledge Graph API endpoints
"""

import logging
from typing import Any, Dict, Iterable, List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse
from neo4j.exceptions import ServiceUnavailable as Neo4jServiceUnavailable
from pydantic import BaseModel, Field

from src.api.search._tenancy import require_org_id as _require_org_id
from src.core.circuit_breaker import ServiceUnavailableError as CircuitBreakerError
from src.core.database import get_db_sync
from src.core.dependencies import get_current_user
from src.models.collection import Collection, CollectionDocument
from src.models.document import Document
from src.models.graph import (
    BatchEntityRequest,
    BatchEntityResponse,
    CreateEntityRequest,
    CreateRelationshipRequest,
    Entity,
    EntityResponse,
    EntityType,
    ExtractionMethod,
    GraphAnalytics,
    GraphHealthStatus,
    GraphPath,
    GraphSearchRequest,
    GraphSearchResponse,
    GraphVisualizationData,
    GraphVisualizationEdge,
    GraphVisualizationNode,
    PaginatedEntitiesResponse,
    Relationship,
    RelationshipResponse,
    RelationshipType,
    UpdateEntityRequest,
)
from src.models.processing import JobPriority, JobStatus, JobType, ProcessingJob
from src.models.user import User, UserRole
from src.models.workspace import Workspace
from src.services.knowledge_graph.knowledge_graph_service import (
    GraphExtractor,
    RelationshipScopeError,
    knowledge_graph_service,
)
from src.services.knowledge_graph.mutation_access import (
    GraphMutationPermissionError,
    editable_graph_document_ids,
    require_editable_graph_documents,
)
from src.services.processing.entity_extraction_service import EntityExtractionService
from src.services.processing.entity_extraction_service import (
    EntityType as ProcessingEntityType,
)
from src.services.processing.job_reservation import fail_unpublished_job, reserve_job
from src.tasks.processing_tasks import kg_extract_entities_job, kg_merge_entities_job

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/knowledge-graph", tags=["knowledge-graph"])


def _get_org_document_ids(db, organization_id) -> List[str]:
    """Get all document IDs belonging to an organization for tenant scoping."""
    return [
        str(doc_id)
        for (doc_id,) in db.query(Document.id)
        .filter(Document.organization_id == organization_id)
        .all()
    ]


def _require_org_source_documents(
    org_doc_ids: List[str], source_document_ids: Iterable[Optional[str]]
) -> None:
    """403 unless every client-supplied source_document_id is one of the org's.

    An unchecked ID could attach graph data to another organization's document;
    read predicates also verify organization provenance as defense in depth.
    """
    allowed = set(org_doc_ids)
    for doc_id in source_document_ids:
        if doc_id and str(doc_id) not in allowed:
            raise HTTPException(
                status_code=403,
                detail="source_document_id does not belong to your organization",
            )


def _editable_graph_documents(
    db, current_user: User, org_id: str
) -> Optional[List[str]]:
    """Map the document-edit policy to the fixed public 403 response."""
    try:
        return editable_graph_document_ids(db, current_user, org_id)
    except GraphMutationPermissionError:
        raise HTTPException(status_code=403, detail="Graph mutation is not permitted")


def _require_editable_documents(
    document_ids: List[str], editable_document_ids: Optional[List[str]]
) -> None:
    try:
        require_editable_graph_documents(document_ids, editable_document_ids)
    except GraphMutationPermissionError:
        raise HTTPException(status_code=403, detail="Graph mutation is not permitted")


def _get_project_document_ids(
    db, organization_id, user_id, project_id: UUID
) -> List[str]:
    """Get document IDs in a project owned by the caller and their org."""
    return [
        str(doc_id)
        for (doc_id,) in db.query(CollectionDocument.document_id)
        .join(Collection, Collection.id == CollectionDocument.collection_id)
        .join(Workspace, Workspace.id == Collection.workspace_id)
        .join(Document, Document.id == CollectionDocument.document_id)
        .filter(
            Collection.id == project_id,
            Workspace.owner_id == user_id,
            Collection.is_deleted == False,  # noqa: E712
            CollectionDocument.is_deleted == False,  # noqa: E712
            Document.organization_id == organization_id,
            Document.is_deleted == False,  # noqa: E712
        )
        .all()
    ]


def _scope_doc_ids(db, current_user: User, project_id: Optional[UUID]) -> List[str]:
    """Return the set of document IDs that bound a knowledge-graph query.

    Without `project_id`, scopes to the user's organization. With `project_id`,
    further narrows to documents attached to that project (still org-bound).
    """
    if project_id is None:
        return _get_org_document_ids(db, current_user.organization_id)
    return _get_project_document_ids(
        db, current_user.organization_id, current_user.id, project_id
    )


def _is_neo4j_unavailable_error(error: Exception) -> bool:
    if isinstance(error, (CircuitBreakerError, Neo4jServiceUnavailable)):
        return True
    message = str(error).lower()
    return "circuit breaker is open" in message or "service unavailable" in message


def _raise_kg_http_error(error: Exception, context: str) -> None:
    """Map a KnowledgeGraphService failure to a stable public HTTP error.

    The service re-raises driver/breaker/query errors instead of returning
    empty values (audit #2123 item 4), so a Neo4j outage becomes a 503 here
    rather than a 404 "Entity not found" or a 200 with no results. Detail text
    is fixed; raw exception text never reaches the client.
    """
    if isinstance(error, GraphMutationPermissionError):
        raise HTTPException(status_code=403, detail="Graph mutation is not permitted")
    logger.error("Error %s", context, exc_info=True)
    if _is_neo4j_unavailable_error(error):
        raise HTTPException(
            status_code=503, detail="Knowledge graph temporarily unavailable"
        )
    raise HTTPException(status_code=500, detail="Internal server error")


def _reserve_and_publish_job(db, job: ProcessingJob, task: Any, queue: str) -> None:
    """Reserve ``job`` durably, then publish ``task`` for it.

    GOO-464: publishing before the commit let a fast worker look up a job row
    that was not durable yet. The persistence (reserve; fail on publish error)
    is owned by ``services/processing/job_reservation.py``; this helper only
    publishes under the reserved task id and maps a publish failure to 503.
    """
    task_id = reserve_job(db, job, queue)

    try:
        task.apply_async(args=[str(job.id)], queue=queue, task_id=task_id)
    except Exception:
        logger.error(
            "Failed to publish job %s (task %s)", job.id, task_id, exc_info=True
        )
        fail_unpublished_job(db, job, task_id)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Job queue temporarily unavailable",
        )


class MergeJobEntityRef(BaseModel):
    id: str
    name: str


class MergeJobGroupRequest(BaseModel):
    entities: List[MergeJobEntityRef] = Field(default_factory=list)
    suggested_primary: str


class CreateMergeJobRequest(BaseModel):
    groups: List[MergeJobGroupRequest] = Field(default_factory=list)


class CreateExtractionJobRequest(BaseModel):
    document_ids: List[str] = Field(default_factory=list)


def _map_processing_entity_type_to_graph(
    entity_type: ProcessingEntityType,
) -> EntityType:
    mapping = {
        "person": EntityType.PERSON,
        "organization": EntityType.ORGANIZATION,
        "location": EntityType.LOCATION,
        "product": EntityType.PRODUCT,
        "concept": EntityType.CONCEPT,
        "date": EntityType.DATE,
        "number": EntityType.OTHER,
        "email": EntityType.EMAIL,
        "phone": EntityType.PHONE,
        "url": EntityType.URL,
        "event": EntityType.EVENT,
        "financial": EntityType.FINANCIAL,
        "job_title": EntityType.JOB_TITLE,
        "topic": EntityType.TOPIC,
        "technology": EntityType.TECHNOLOGY,
        "research": EntityType.RESEARCH,
        "document": EntityType.DOCUMENT,
        "custom": EntityType.OTHER,
    }
    return mapping.get(entity_type.value, EntityType.OTHER)


def _safe_graph_relationship_type(raw_type: str) -> RelationshipType:
    if not raw_type:
        return RelationshipType.RELATED_TO

    normalized = str(raw_type).strip().upper().replace("-", "_").replace(" ", "_")
    if normalized == "LEADS":
        normalized = "MANAGES"

    try:
        return RelationshipType(normalized)
    except ValueError:
        return RelationshipType.RELATED_TO


# Entity Management Endpoints
@router.post("/entities", response_model=EntityResponse)
def create_entity(
    request: CreateEntityRequest,
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Create a new entity in the knowledge graph"""
    # 403 for an org-less caller (before any try), never a "None" tenant.
    org_id = _require_org_id(current_user)
    # Tenant guard: the client supplies source_document_id; without this check a
    # caller could attach an entity to (and thus read/inject into) another org's
    # document. Validate membership against the caller's org documents.
    # Force the caller's org onto the request — never trust a client-supplied
    # organization_id. Without this a caller could omit source_document_id (the
    # only other guard) and stamp the new node with another tenant's org, so it
    # surfaces in that tenant's org-scoped entity list / search / analytics
    # (cross-tenant graph poisoning). Mirrors create_relationship.
    request.organization_id = org_id
    editable_document_ids = _editable_graph_documents(db, current_user, org_id)
    _require_editable_documents([request.source_document_id], editable_document_ids)
    if request.source_document_id:
        _require_org_source_documents(
            _get_org_document_ids(db, org_id),
            [request.source_document_id],
        )
    try:
        entity = knowledge_graph_service.create_entity(
            request, editable_document_ids=editable_document_ids
        )
        return entity
    except Exception as e:
        _raise_kg_http_error(e, "creating entity")


# Registered before /entities/{entity_id}: FastAPI matches in registration
# order, so the path parameter would otherwise capture "search" and 404.
@router.get("/entities/search", response_model=List[EntityResponse])
def search_entities(
    query: str = Query(..., description="Search query"),
    entity_types: Optional[List[EntityType]] = Query(
        None, description="Filter by entity types"
    ),
    limit: int = Query(default=50, ge=1, le=200, description="Maximum results"),
    project_id: Optional[UUID] = Query(
        None, description="Scope to documents attached to a project (collection)"
    ),
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Search for entities by name or properties"""
    # Before the try: 403 for an org-less caller, never a phantom "None" tenant.
    org_id = _require_org_id(current_user)
    try:
        # Project reads require both org ownership and document membership.
        org_scope = org_id
        if project_id is None:
            scope_doc_ids = None
        else:
            scope_doc_ids = _scope_doc_ids(db, current_user, project_id)
            if not scope_doc_ids:
                return []
        entities = knowledge_graph_service.search_entities(
            query,
            entity_types,
            limit,
            source_document_ids=scope_doc_ids,
            organization_id=org_scope,
            document_scope=project_id is not None,
        )
        return entities
    except Exception as e:
        _raise_kg_http_error(e, "searching entities")


@router.get("/entities/{entity_id}", response_model=EntityResponse)
def get_entity(
    entity_id: str,
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Get an entity by ID"""
    org_id = _require_org_id(current_user)
    # Org-wide scope: filter by the indexed organization_id (stamped on every
    # entity by write-path + backfill), no per-request document-id list needed.
    try:
        entity = knowledge_graph_service.get_entity(
            entity_id,
            organization_id=org_id,
        )
    except Exception as e:
        # A Neo4j outage must not be reported as a missing entity.
        _raise_kg_http_error(e, "retrieving entity")
    if not entity:
        raise HTTPException(status_code=404, detail="Entity not found")
    return entity


@router.put("/entities/{entity_id}", response_model=EntityResponse)
def update_entity(
    entity_id: str,
    request: UpdateEntityRequest,
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Update an existing entity"""
    org_id = _require_org_id(current_user)
    editable_document_ids = _editable_graph_documents(db, current_user, org_id)
    try:
        entity = knowledge_graph_service.update_entity(
            entity_id,
            request,
            organization_id=org_id,
            editable_document_ids=editable_document_ids,
        )
    except Exception as e:
        _raise_kg_http_error(e, "updating entity")
    if not entity:
        raise HTTPException(status_code=404, detail="Entity not found")
    return entity


@router.delete("/entities/{entity_id}")
def delete_entity(
    entity_id: str,
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Delete an entity and all its relationships"""
    org_id = _require_org_id(current_user)
    editable_document_ids = _editable_graph_documents(db, current_user, org_id)
    try:
        success = knowledge_graph_service.delete_entity(
            entity_id,
            organization_id=org_id,
            editable_document_ids=editable_document_ids,
        )
    except Exception as e:
        _raise_kg_http_error(e, "deleting entity")
    if not success:
        raise HTTPException(status_code=404, detail="Entity not found")
    return {"message": "Entity deleted successfully"}


@router.get("/entities", response_model=PaginatedEntitiesResponse)
def get_all_entities(
    limit: int = Query(
        default=100, ge=1, le=1000, description="Maximum results to return"
    ),
    offset: int = Query(default=0, ge=0, description="Number of results to skip"),
    entity_types: Optional[List[EntityType]] = Query(
        None, description="Filter by entity types"
    ),
    connected_only: bool = Query(
        default=False, description="Only return entities that have relationships"
    ),
    project_id: Optional[UUID] = Query(
        None, description="Scope to documents attached to a project (collection)"
    ),
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Get all entities with pagination and optional filtering"""
    # Before the try: an org-less caller gets a 403, not a 500 via the
    # generic handler, and no DB/service work runs.
    org_id = _require_org_id(current_user)
    try:
        # Org-wide reads use the org index. Project reads require both org
        # ownership and membership in one of the project's documents.
        org_scope = org_id
        if project_id is None:
            scope_doc_ids = None
        else:
            scope_doc_ids = _scope_doc_ids(db, current_user, project_id)
            if not scope_doc_ids:
                return PaginatedEntitiesResponse(
                    entities=[], total=0, limit=limit, offset=offset, has_more=False
                )

        entities = knowledge_graph_service.get_all_entities(
            limit,
            offset,
            entity_types,
            source_document_ids=scope_doc_ids,
            connected_only=connected_only,
            organization_id=org_scope,
            document_scope=project_id is not None,
        )
        total = knowledge_graph_service.count_entities(
            entity_types,
            source_document_ids=scope_doc_ids,
            connected_only=connected_only,
            organization_id=org_scope,
            document_scope=project_id is not None,
        )
        return PaginatedEntitiesResponse(
            entities=entities,
            total=total,
            limit=limit,
            offset=offset,
            has_more=(offset + len(entities)) < total,
        )
    except Exception as e:
        _raise_kg_http_error(e, "getting entities")


@router.get(
    "/entities/{entity_id}/relationships", response_model=List[RelationshipResponse]
)
def get_entity_relationships(
    entity_id: str,
    relationship_types: Optional[List[RelationshipType]] = Query(
        None, description="Filter by relationship types"
    ),
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Get all relationships for an entity"""
    org_id = _require_org_id(current_user)
    try:
        relationships = knowledge_graph_service.get_relationships(
            entity_id,
            relationship_types,
            organization_id=org_id,
        )
        return relationships
    except Exception as e:
        logger.error(f"Error getting relationships: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/entities/{entity_id}/related", response_model=List[EntityResponse])
def get_related_entities(
    entity_id: str,
    max_depth: int = Query(
        default=2, ge=1, le=5, description="Maximum traversal depth"
    ),
    min_strength: float = Query(
        default=0.1, ge=0.0, le=1.0, description="Minimum relationship strength"
    ),
    limit: int = Query(default=50, ge=1, le=200, description="Maximum results"),
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Find entities related to a given entity"""
    org_id = _require_org_id(current_user)
    try:
        entities = knowledge_graph_service.find_related_entities(
            entity_id,
            max_depth,
            min_strength,
            limit,
            organization_id=org_id,
        )
        return entities
    except Exception as e:
        _raise_kg_http_error(e, "finding related entities")


@router.get("/entities/{entity_id}/neighborhood")
def get_entity_neighborhood(
    entity_id: str,
    max_depth: int = Query(
        default=2, ge=1, le=5, description="Maximum traversal depth"
    ),
    min_strength: float = Query(
        default=0.1, ge=0.0, le=1.0, description="Minimum relationship strength"
    ),
    limit: int = Query(default=50, ge=1, le=200, description="Maximum results"),
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Get neighborhood entities and relationships in a single call"""
    org_id = _require_org_id(current_user)
    try:
        data = knowledge_graph_service.get_neighborhood(
            entity_id,
            max_depth,
            min_strength,
            limit,
            organization_id=org_id,
        )
        return data
    except Exception as e:
        _raise_kg_http_error(e, "getting neighborhood")


# Relationship Management Endpoints
@router.get("/relationships", response_model=List[RelationshipResponse])
def get_all_relationships(
    limit: int = Query(
        default=500, ge=1, le=2000, description="Maximum results to return"
    ),
    offset: int = Query(default=0, ge=0, description="Number of results to skip"),
    relationship_types: Optional[List[RelationshipType]] = Query(
        None, description="Filter by relationship types"
    ),
    project_id: Optional[UUID] = Query(
        None, description="Scope to documents attached to a project (collection)"
    ),
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Get all relationships with pagination and optional filtering"""
    org_id = _require_org_id(current_user)
    try:
        scope_doc_ids = _scope_doc_ids(db, current_user, project_id)
        if project_id is not None and not scope_doc_ids:
            return []
        relationships = knowledge_graph_service.get_all_relationships(
            limit,
            offset,
            relationship_types,
            source_document_ids=scope_doc_ids,
            organization_id=org_id,
            document_scope=project_id is not None,
        )
        return relationships
    except Exception as e:
        logger.error(f"Error getting relationships: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/relationships", response_model=RelationshipResponse)
def create_relationship(
    request: CreateRelationshipRequest,
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Create a new relationship between entities"""
    # 403 for an org-less caller (before any try), never a "None" tenant.
    org_id = _require_org_id(current_user)
    # Force the caller's org onto the request (never trust a client-supplied
    # value — a tenantless caller must not be able to set one). Both
    # endpoints are then org-scoped; the org-doc-id list stays as a fallback.
    request.organization_id = org_id
    editable_document_ids = _editable_graph_documents(db, current_user, org_id)
    _require_editable_documents([request.source_document_id], editable_document_ids)
    org_doc_ids = _get_org_document_ids(db, org_id)
    # The edge's own source_document_id must be the caller's too: project
    # relationship reads filter on r.source_document_id alone.
    _require_org_source_documents(org_doc_ids, [request.source_document_id])
    try:
        relationship = knowledge_graph_service.create_relationship(
            request,
            source_document_ids=org_doc_ids,
            editable_document_ids=editable_document_ids,
        )
        return relationship
    except RelationshipScopeError:
        raise HTTPException(status_code=404, detail="Relationship not created")
    except Exception as e:
        _raise_kg_http_error(e, "creating relationship")


@router.get("/relationships/{relationship_id}", response_model=RelationshipResponse)
def get_relationship(
    relationship_id: str,
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Get a relationship by ID"""
    org_id = _require_org_id(current_user)
    try:
        relationship = knowledge_graph_service.get_relationship(
            relationship_id,
            organization_id=org_id,
        )
        if not relationship:
            raise HTTPException(
                status_code=404, detail=f"Relationship {relationship_id} not found"
            )
        return relationship
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting relationship {relationship_id}: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.delete("/relationships/{relationship_id}")
def delete_relationship(
    relationship_id: str,
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Delete a relationship"""
    org_id = _require_org_id(current_user)
    editable_document_ids = _editable_graph_documents(db, current_user, org_id)
    try:
        org_doc_ids = _get_org_document_ids(db, org_id)
        success = knowledge_graph_service.delete_relationship(
            relationship_id,
            source_document_ids=org_doc_ids,
            # Prefer the indexed org partition: arXiv-ingested entities carry
            # no source_document_id, so the legacy doc-id list alone 404'd
            # forever on relationships the same org could list.
            organization_id=org_id,
            editable_document_ids=editable_document_ids,
        )
        if not success:
            raise HTTPException(status_code=404, detail="Relationship not found")
        return {"message": "Relationship deleted successfully"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting relationship: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


# Graph Search and Traversal Endpoints
@router.post("/search", response_model=GraphSearchResponse)
def search_graph(
    request: GraphSearchRequest,
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Perform a comprehensive graph search"""
    org_id = _require_org_id(current_user)
    try:
        import time

        start_time = time.time()

        # Search entities
        entities = knowledge_graph_service.search_entities(
            request.query,
            request.entity_types,
            request.max_results,
            organization_id=org_id,
        )

        # Find relationships incident to the found entities in ONE query
        # (was a get_relationships call per entity — N+1).
        relationships = knowledge_graph_service.get_relationships_for_entities(
            [e.id for e in entities],
            organization_id=org_id,
        )
        if request.relationship_types:
            wanted = {
                t.value if hasattr(t, "value") else t
                for t in request.relationship_types
            }
            relationships = [
                r
                for r in relationships
                if (
                    r.relationship_type.value
                    if hasattr(r.relationship_type, "value")
                    else r.relationship_type
                )
                in wanted
            ]

        # Find paths between entities. Cap the entity set used for pairwise
        # path-finding so this stays O(cap^2), not O(n^2) over all results.
        paths = []
        path_entities = entities[:10]
        if len(path_entities) >= 2:
            for i in range(len(path_entities) - 1):
                for j in range(i + 1, min(len(path_entities), i + 5)):
                    entity_paths = knowledge_graph_service.find_paths(
                        path_entities[i].id,
                        path_entities[j].id,
                        request.max_depth,
                        request.min_strength,
                        organization_id=org_id,
                    )
                    paths.extend(entity_paths)

        search_time = time.time() - start_time

        return GraphSearchResponse(
            query=request.query,
            entities=entities,
            relationships=relationships,
            paths=paths,
            total_entities=len(entities),
            total_relationships=len(relationships),
            total_paths=len(paths),
            search_time=search_time,
        )
    except Exception as e:
        _raise_kg_http_error(e, "performing graph search")


@router.get("/paths/{source_id}/{target_id}", response_model=List[GraphPath])
def find_paths(
    source_id: str,
    target_id: str,
    max_depth: int = Query(default=3, ge=1, le=5, description="Maximum path length"),
    min_strength: float = Query(
        default=0.1, ge=0.0, le=1.0, description="Minimum relationship strength"
    ),
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Find paths between two entities"""
    org_id = _require_org_id(current_user)
    try:
        paths = knowledge_graph_service.find_paths(
            source_id,
            target_id,
            max_depth,
            min_strength,
            organization_id=org_id,
        )
        return paths
    except Exception as e:
        logger.error(f"Error finding paths: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


# Batch Operations Endpoints
@router.post("/batch", response_model=BatchEntityResponse)
def batch_create_entities(
    request: BatchEntityRequest,
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Create multiple entities and relationships in a batch"""
    # 403 for an org-less caller (before any try), never a "None" tenant.
    org_id = _require_org_id(current_user)
    # Force the caller's org onto every item — never trust client-supplied
    # organization_id on batch entities/relationships (same cross-tenant
    # poisoning vector as the single create_entity endpoint).
    for entity in request.entities:
        entity.organization_id = org_id
    for relationship in request.relationships:
        relationship.organization_id = org_id
    editable_document_ids = _editable_graph_documents(db, current_user, org_id)
    if request.entities or request.relationships:
        _require_editable_documents(
            [
                item.source_document_id
                for item in (*request.entities, *request.relationships)
            ],
            editable_document_ids,
        )
    org_doc_ids = _get_org_document_ids(db, org_id)
    # Every item's source_document_id is stamped as-is by the service, so reject
    # the whole batch if any of them names another org's document.
    _require_org_source_documents(
        org_doc_ids,
        [e.source_document_id for e in request.entities]
        + [r.source_document_id for r in request.relationships],
    )
    try:
        result = knowledge_graph_service.create_entities_batch(
            request,
            source_document_ids=org_doc_ids,
            editable_document_ids=editable_document_ids,
        )
        return result
    except Exception as e:
        _raise_kg_http_error(e, "creating entity batch")


@router.post("/merge-jobs", status_code=status.HTTP_202_ACCEPTED)
def create_merge_job(
    request: CreateMergeJobRequest,
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Queue a background merge job for selected duplicate groups."""
    if not current_user.organization_id:
        raise HTTPException(
            status_code=403,
            detail="Organization is required to merge knowledge graph entities",
        )

    if not request.groups:
        raise HTTPException(
            status_code=400, detail="At least one merge group is required"
        )

    # Validate every participant, including the primary: merge re-points edges
    # onto it and deletes the duplicates.
    entity_ids = set()
    for group in request.groups:
        if group.suggested_primary:
            entity_ids.add(group.suggested_primary)
        for entity in group.entities:
            if entity.id:
                entity_ids.add(entity.id)

    if not entity_ids:
        raise HTTPException(
            status_code=400, detail="At least one entity ID is required"
        )

    # Scope by the exact organization stamp. Admins can merge stamped nodes
    # without source documents; members still need editable provenance below.
    # NULL-org legacy nodes remain unavailable until their stamp is repaired.
    org_id = str(current_user.organization_id)
    editable_document_ids = _editable_graph_documents(db, current_user, org_id)
    entity_source_docs: Dict[str, str] = {}
    for entity_id in entity_ids:
        try:
            entity = knowledge_graph_service.get_entity(
                entity_id, organization_id=org_id
            )
        except Exception as e:
            _raise_kg_http_error(e, "validating merge job entities")
        if not entity:
            raise HTTPException(
                status_code=404, detail=f"Entity not found: {entity_id}"
            )
        try:
            permitted = knowledge_graph_service.can_mutate_entity(
                entity_id, org_id, editable_document_ids
            )
        except Exception as e:
            _raise_kg_http_error(e, "validating merge job entity access")
        if not permitted:
            raise HTTPException(
                status_code=403, detail="Graph mutation is not permitted"
            )

        source_document_id = getattr(entity, "source_document_id", None)
        if source_document_id:
            entity_source_docs[entity_id] = str(source_document_id)

    source_doc_ids = sorted(set(entity_source_docs.values()))

    # Find documents that exist but belong to a DIFFERENT organization.
    # Entities whose source documents were permanently deleted are treated as
    # orphans and are safe to merge (they can't belong to another org).
    if source_doc_ids:
        cross_org_docs = (
            db.query(Document.id)
            .filter(
                Document.id.in_(source_doc_ids),
                Document.organization_id != current_user.organization_id,
            )
            .all()
        )
        cross_org_doc_ids = {str(doc_id) for (doc_id,) in cross_org_docs}
        unauthorized_entities = [
            entity_id
            for entity_id, doc_id in entity_source_docs.items()
            if doc_id in cross_org_doc_ids
        ]
        if unauthorized_entities:
            raise HTTPException(
                status_code=403,
                detail=(
                    "One or more entities are outside your organization: "
                    f"{unauthorized_entities}"
                ),
            )

    job = ProcessingJob(
        job_type=JobType.BATCH_PROCESSING,
        status=JobStatus.PENDING,
        priority=JobPriority.NORMAL,
        organization_id=current_user.organization_id,
        created_by_user_id=current_user.id,
        parameters={
            "operation": "entity_merge",
            "groups": [group.dict() for group in request.groups],
        },
        total_steps=len(request.groups),
        queue_name="graph_processing",
    )
    _reserve_and_publish_job(db, job, kg_merge_entities_job, "graph_processing")

    return {"job_id": str(job.id), "status": job.status.value}


@router.post("/extraction-jobs", status_code=status.HTTP_202_ACCEPTED)
def create_extraction_job(
    request: CreateExtractionJobRequest,
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Queue a background entity extraction job for one or more documents."""
    # 403 for an org-less caller (before any try), never a "None" tenant.
    org_id = _require_org_id(current_user)
    if not request.document_ids:
        raise HTTPException(
            status_code=400, detail="At least one document ID is required"
        )

    # Ensure all requested documents belong to the current organization
    docs = (
        db.query(Document)
        .filter(
            Document.id.in_(request.document_ids),
            Document.organization_id == org_id,
            Document.is_deleted == False,
        )
        .all()
    )
    found_ids = {str(doc.id) for doc in docs}
    missing = [
        doc_id for doc_id in request.document_ids if str(doc_id) not in found_ids
    ]
    if missing:
        raise HTTPException(status_code=404, detail=f"Documents not found: {missing}")
    editable_document_ids = _editable_graph_documents(db, current_user, org_id)
    _require_editable_documents(
        [str(doc_id) for doc_id in request.document_ids], editable_document_ids
    )

    job = ProcessingJob(
        job_type=JobType.ENTITY_EXTRACTION,
        status=JobStatus.PENDING,
        priority=JobPriority.NORMAL,
        organization_id=org_id,
        created_by_user_id=current_user.id,
        parameters={
            "operation": "document_entity_extraction",
            "document_ids": [str(doc_id) for doc_id in request.document_ids],
        },
        total_steps=len(request.document_ids),
        queue_name="entity_processing",
    )
    _reserve_and_publish_job(db, job, kg_extract_entities_job, "entity_processing")

    return {"job_id": str(job.id), "status": job.status.value}


# Document Integration Endpoints
@router.post("/documents/{document_id}/extract-entities", response_model=Dict[str, Any])
def extract_entities_from_document(
    document_id: str,
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Extract entities from a document and add them to the knowledge graph"""
    # 403 for an org-less caller (before any try), never a "None" tenant.
    org_id = _require_org_id(current_user)
    try:
        # Get document from database — scoped to the caller's organization so a
        # user cannot extract/attach entities to another org's document.
        document = (
            db.query(Document)
            .filter(
                Document.id == document_id,
                Document.organization_id == org_id,
                Document.is_deleted == False,  # noqa: E712
            )
            .first()
        )
        if not document:
            raise HTTPException(status_code=404, detail="Document not found")
        editable_document_ids = _editable_graph_documents(db, current_user, org_id)
        _require_editable_documents([document_id], editable_document_ids)

        content = (
            getattr(document, "content_text", "")
            or getattr(document, "content", "")
            or ""
        )
        if not content.strip():
            raise HTTPException(
                status_code=400,
                detail="Document has no text content available for entity extraction",
            )

        # Extract entities + relationships using entity extraction service
        entity_extractor = EntityExtractionService()
        entities_data, relationships_data = (
            entity_extractor.extract_entities_and_relationships_from_text(
                document, content
            )
        )

        # Convert extracted entities to CreateEntityRequest objects.
        create_requests = []
        for entity_data in entities_data:
            position = None
            if entity_data.properties:
                start = entity_data.properties.get("start_char")
                end = entity_data.properties.get("end_char")
                if isinstance(start, int) and isinstance(end, int):
                    position = [start, end]

            create_requests.append(
                CreateEntityRequest(
                    name=entity_data.name,
                    entity_type=_map_processing_entity_type_to_graph(
                        entity_data.entity_type
                    ),
                    confidence_score=min(1.0, max(0.0, entity_data.confidence or 0.8)),
                    extraction_method=ExtractionMethod.MANUAL,
                    position=position,
                    context=(
                        entity_data.properties.get("context_window")
                        if entity_data.properties
                        else None
                    ),
                    metadata={
                        "source": "document_extract_endpoint",
                        "document_id": document_id,
                    },
                    source_document_id=document_id,
                    # Stamp the caller's org (the document is already verified as
                    # theirs). Without this the entities are created with an empty
                    # org_key and never appear in the caller's own org-scoped
                    # entity list / search — the relationships below already do
                    # this; the entity requests were missed.
                    organization_id=org_id,
                )
            )

        # Create entities first.
        entity_batch_request = BatchEntityRequest(
            entities=create_requests, upsert=True, document_id=document_id
        )
        entity_result = knowledge_graph_service.create_entities_batch(
            entity_batch_request,
            extractor=GraphExtractor.SPACY,
            editable_document_ids=editable_document_ids,
        )

        # Build lookup for relationship endpoint resolution.
        created_entity_id_by_key = {}
        for created in entity_result.created_entities:
            created_key = (
                created.entity_type.value,
                created.name.strip().lower(),
            )
            created_entity_id_by_key[created_key] = created.id

        relationship_requests = []
        for relationship in relationships_data:
            source_entity = relationship.get("source_entity")
            target_entity = relationship.get("target_entity")
            if not source_entity or not target_entity:
                continue

            source_key = (
                _map_processing_entity_type_to_graph(source_entity.entity_type).value,
                source_entity.name.strip().lower(),
            )
            target_key = (
                _map_processing_entity_type_to_graph(target_entity.entity_type).value,
                target_entity.name.strip().lower(),
            )
            source_entity_id = created_entity_id_by_key.get(source_key)
            target_entity_id = created_entity_id_by_key.get(target_key)
            if not source_entity_id or not target_entity_id:
                continue

            confidence = float(relationship.get("confidence", 0.7))
            confidence = min(1.0, max(0.0, confidence))
            evidence = relationship.get("evidence")
            relationship_requests.append(
                CreateRelationshipRequest(
                    source_entity_id=source_entity_id,
                    target_entity_id=target_entity_id,
                    relationship_type=_safe_graph_relationship_type(
                        relationship.get("relationship_type", "")
                    ),
                    strength=confidence,
                    confidence_score=confidence,
                    context=evidence,
                    evidence=[evidence] if evidence else [],
                    metadata={
                        "source": "document_extract_endpoint",
                        "document_id": document_id,
                        "pattern_matched": relationship.get("pattern_matched"),
                    },
                    source_document_id=document_id,
                    organization_id=org_id,
                )
            )

        relationship_result_count = 0
        relationship_error_count = 0
        if relationship_requests:
            relationship_result = knowledge_graph_service.create_entities_batch(
                BatchEntityRequest(
                    entities=[],
                    relationships=relationship_requests,
                    upsert=True,
                    document_id=document_id,
                ),
                extractor=GraphExtractor.SPACY,
                editable_document_ids=editable_document_ids,
            )
            relationship_result_count = len(relationship_result.created_relationships)
            relationship_error_count = len(relationship_result.errors)

        # Re-extraction appends only; drop the membership/edges this document
        # no longer emits (KN2 follow-up). Only after an error-free write: a
        # failed entity write leaves edges unresolved, which would read as
        # stale. Best-effort — the extraction itself already succeeded.
        if not entity_result.errors and not relationship_error_count:
            try:
                knowledge_graph_service.reconcile_document_graph(
                    document_id,
                    (
                        str(current_user.organization_id)
                        if current_user.organization_id
                        else None
                    ),
                    extractor=GraphExtractor.SPACY,
                    entities=create_requests,
                    relationships=relationship_requests,
                )
            except Exception as reconcile_error:
                logger.warning(
                    "Graph reconcile failed for document %s: %s",
                    document_id,
                    reconcile_error,
                )

        return {
            "document_id": document_id,
            "entities_found": len(entities_data),
            "entities_created": len(entity_result.created_entities),
            "relationships_found": len(relationships_data),
            "relationships_created": relationship_result_count,
            "errors": len(entity_result.errors) + relationship_error_count,
            "processing_time": entity_result.processing_time,
        }
    except HTTPException:
        raise
    except Exception as e:
        _raise_kg_http_error(e, "extracting entities from document")


@router.get("/documents/{document_id}/entities", response_model=List[EntityResponse])
def get_document_entities(
    document_id: str,
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Get all entities extracted from a specific document"""
    org_id = _require_org_id(current_user)
    try:
        # Verify the document belongs to the caller's org, then scope the query
        # to that single document. The old path fetched up to 1000 org-wide
        # entities and filtered in Python — silently truncating (and leaking
        # work) once an org had >1000 entities.
        org_doc_ids = _get_org_document_ids(db, org_id)
        if document_id not in org_doc_ids:
            raise HTTPException(status_code=404, detail="Document not found")
        document_entities = knowledge_graph_service.search_entities(
            query="",  # Empty query to find all
            limit=1000,
            source_document_ids=[document_id],
            organization_id=org_id,
            document_scope=True,
        )
        return document_entities
    except HTTPException:
        raise
    except Exception as e:
        _raise_kg_http_error(e, "getting document entities")


# Analytics and Statistics Endpoints
@router.get("/analytics", response_model=GraphAnalytics)
def get_graph_analytics(
    project_id: Optional[UUID] = Query(
        None, description="Scope to documents attached to a project (collection)"
    ),
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Get comprehensive graph analytics"""
    org_id = _require_org_id(current_user)
    try:
        scope_doc_ids = _scope_doc_ids(db, current_user, project_id)
        if project_id is not None and not scope_doc_ids:
            return GraphAnalytics()
        analytics = knowledge_graph_service.get_graph_analytics(
            # No project filter → pure org equality. arXiv entities carry no
            # source_document_id, so passing the org's doc-id list here hid them
            # and zeroed the counts (R5-M8). With ?project_id= the doc-id list is
            # ANDed onto the org predicate so the counts actually narrow to the
            # project instead of silently staying org-wide.
            source_document_ids=scope_doc_ids if project_id is not None else None,
            organization_id=org_id,
        )
        return analytics
    except Exception as e:
        _raise_kg_http_error(e, "getting graph analytics")


@router.get("/health", response_model=GraphHealthStatus)
def get_graph_health(current_user: User = Depends(get_current_user)):
    """Get health status of the graph database (counts scoped to caller's org)"""
    # An org-less caller is rejected up front. Never pass None here: that takes
    # get_health_status's global (unscoped) branch and re-leaks the whole
    # multi-tenant graph size.
    org_id = _require_org_id(current_user)
    try:
        health = knowledge_graph_service.get_health_status(organization_id=org_id)
        return health
    except Exception as e:
        logger.error(f"Error getting graph health: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


# Visualization Endpoints
@router.get("/visualization/{entity_id}", response_model=GraphVisualizationData)
def get_entity_visualization(
    entity_id: str,
    depth: int = Query(default=2, ge=1, le=3, description="Neighborhood depth"),
    max_nodes: int = Query(
        default=50, ge=1, le=200, description="Maximum nodes to include"
    ),
    current_user: User = Depends(get_current_user),
    db=Depends(get_db_sync),
):
    """Get graph data for visualizing an entity's neighborhood"""
    org_id = _require_org_id(current_user)
    try:
        # Get the central entity
        central_entity = knowledge_graph_service.get_entity(
            entity_id, organization_id=org_id
        )
        if not central_entity:
            raise HTTPException(status_code=404, detail="Entity not found")

        # Get related entities
        related_entities = knowledge_graph_service.find_related_entities(
            entity_id,
            max_depth=depth,
            limit=max_nodes - 1,
            organization_id=org_id,
        )

        # Get every relationship among the visualized set in ONE query
        # (was a get_relationships call PER node + a Python filter — N+1).
        all_entity_ids = [entity_id] + [e.id for e in related_entities]
        filtered_relationships = knowledge_graph_service.get_relationships_among(
            all_entity_ids, organization_id=org_id
        )

        # Convert to visualization format
        nodes = []
        edges = []

        # Add central node
        nodes.append(
            GraphVisualizationNode(
                id=central_entity.id,
                label=central_entity.name,
                type=central_entity.entity_type.value,
                properties=central_entity.dict(),
                size=20,
                color="#ff6b6b",  # Central node color
            )
        )

        # Add related nodes
        for entity in related_entities:
            # Choose color based on entity type
            type_colors = {
                "PERSON": "#4ecdc4",
                "ORGANIZATION": "#45b7d1",
                "LOCATION": "#96ceb4",
                "PRODUCT": "#ffeaa7",
                "EVENT": "#dfe6e9",
                "CONCEPT": "#a29bfe",
            }
            color = type_colors.get(entity.entity_type.value, "#74b9ff")

            nodes.append(
                GraphVisualizationNode(
                    id=entity.id,
                    label=entity.name,
                    type=entity.entity_type.value,
                    properties=entity.dict(),
                    size=10 + entity.confidence_score * 10,
                    color=color,
                )
            )

        # Add edges
        for rel in filtered_relationships:
            edges.append(
                GraphVisualizationEdge(
                    id=rel.id,
                    source=rel.source_entity_id,
                    target=rel.target_entity_id,
                    type=rel.relationship_type.value,
                    weight=rel.strength,
                    properties=rel.dict(),
                    width=rel.strength * 5,
                    color="#636e72",
                )
            )

        return GraphVisualizationData(
            nodes=nodes,
            edges=edges,
            layout="force",
            metadata={
                "central_entity_id": entity_id,
                "depth": depth,
                "total_nodes": len(nodes),
                "total_edges": len(edges),
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        _raise_kg_http_error(e, "generating visualization data")


# Entity Type and Relationship Management
@router.get("/entity-types", response_model=List[str])
def get_entity_types(current_user: User = Depends(get_current_user)):
    """Get all available entity types"""
    return [t.value for t in EntityType]


@router.get("/relationship-types", response_model=List[str])
def get_relationship_types(current_user: User = Depends(get_current_user)):
    """Get all available relationship types"""
    return [t.value for t in RelationshipType]


# Maintenance Endpoints
@router.post("/maintenance/fix-null-types")
def fix_null_entity_types(
    current_user: User = Depends(get_current_user),
):
    """
    Fix entities with NULL type by setting them to 'OTHER', scoped to the
    caller's organization.

    Requires admin privileges.
    """
    # Ensure only admins can perform maintenance operations
    if current_user.role != UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="Admin access required")

    # Org-scope the maintenance write. UserRole.ADMIN is a per-USER role with no
    # platform-vs-tenant distinction, so an unscoped SET over (e:Entity) let any
    # tenant admin mutate every other tenant's graph nodes. Restrict to this
    # org's entities.
    org_id = _require_org_id(current_user)

    try:
        with knowledge_graph_service.get_session() as session:
            # Count this org's entities with NULL type
            count_result = session.run(
                """
                MATCH (e:Entity)
                WHERE e.organization_id = $org_id
                  AND (e.type IS NULL OR e.entity_type IS NULL)
                RETURN count(e) as count
                """,
                {"org_id": org_id},
            )
            count = count_result.single()["count"]

            if count == 0:
                return {"message": "No entities with NULL type found", "updated": 0}

            # Fix entities with NULL type or entity_type properties in one query
            # Using COALESCE to avoid double-counting entities with both NULL
            result = session.run(
                """
                MATCH (e:Entity)
                WHERE e.organization_id = $org_id
                  AND (e.type IS NULL OR e.entity_type IS NULL)
                SET e.type = COALESCE(e.type, 'OTHER'),
                    e.entity_type = COALESCE(e.entity_type, 'OTHER')
                RETURN count(e) as updated
                """,
                {"org_id": org_id},
            )
            total_updated = result.single()["updated"]

            logger.info(
                f"Fixed {total_updated} entities with NULL type for org {org_id}"
            )

            return {
                "message": f"Successfully fixed {total_updated} entities with NULL type",
                "updated": total_updated,
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fixing NULL entity types: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


# Schema Management
@router.post("/schema/reset")
def reset_graph_schema(
    confirm: bool = Query(..., description="Confirmation to reset schema"),
    current_user: User = Depends(get_current_user),
):
    """Reset the CALLER'S organization graph (DESTRUCTIVE OPERATION).

    Deletes every Entity node owned by the caller's organization (and, via
    DETACH DELETE, their relationships). Deleting nodes does not drop the
    global constraints/indexes; those are owned by the startup bootstrap
    (``_connect`` → ``_maybe_ensure_schema``, retried from ``get_session``),
    so a tenant request must not re-run that global DDL.
    """
    # Admin-only AND org-scoped: previously this ran `MATCH (n) DETACH DELETE n`
    # — an unscoped wipe of ALL nodes/relationships across EVERY tenant, gated
    # only on the per-USER UserRole.ADMIN (no platform-vs-tenant distinction), so
    # any single tenant's admin could destroy every other tenant's graph. Scope
    # the delete to this org's entities. A true global wipe is a platform/ops
    # action, not a tenant-facing API.
    if current_user.role != UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="Admin access required")
    if not confirm:
        raise HTTPException(status_code=400, detail="Confirmation required")

    org_id = _require_org_id(current_user)

    try:
        with knowledge_graph_service.get_session() as session:
            # Delete only THIS org's entity nodes; DETACH removes their edges.
            result = session.run(
                """
                MATCH (e:Entity)
                WHERE e.organization_id = $org_id
                DETACH DELETE e
                RETURN count(e) as deleted
                """,
                {"org_id": org_id},
            )
            deleted = result.single()["deleted"]

        logger.info(f"Reset graph for org {org_id}: deleted {deleted} entities")
        return {
            "message": "Organization graph reset successfully",
            "deleted_entities": deleted,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error resetting graph schema: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")
