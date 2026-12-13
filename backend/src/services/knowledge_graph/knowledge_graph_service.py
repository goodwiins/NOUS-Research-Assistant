"""
Knowledge Graph Service for managing Neo4j graph database operations
"""

import json
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from neo4j import Driver, GraphDatabase, Query, Session
from neo4j.exceptions import (
    ConnectionAcquisitionTimeoutError,
    Neo4jError,
    ServiceUnavailable,
    SessionExpired,
)

from src.core.circuit_breaker import ServiceUnavailableError as CircuitBreakerError
from src.core.circuit_breaker import get_circuit_breaker
from src.core.config import settings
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
    Relationship,
    RelationshipResponse,
    RelationshipType,
    UpdateEntityRequest,
)
from src.services.knowledge_graph.mutation_access import (
    GraphMutationPermissionError,
    require_editable_graph_documents,
)

logger = logging.getLogger(__name__)


class RelationshipScopeError(RuntimeError):
    """Raised when a relationship write has no tenant scope (D2), or a scoped
    creation finds no in-scope endpoint pair."""


def _parse_metadata(metadata_val) -> Dict[str, Any]:
    """Parse metadata from Neo4j (may be JSON string, Python repr, or dict)."""
    if not metadata_val or metadata_val == "{}":
        return {}
    if isinstance(metadata_val, dict):
        return metadata_val
    try:
        parsed = json.loads(metadata_val)
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        pass
    # Fallback for legacy data stored via str() instead of json.dumps().
    # ast.literal_eval is safe here — it only handles Python literals
    # (strings, numbers, dicts, lists, tuples, booleans, None), NOT
    # arbitrary code execution. It is explicitly designed as a safe
    # alternative to eval() for parsing Python literal structures.
    try:
        import ast

        parsed = ast.literal_eval(metadata_val)  # noqa: S307 — safe, literal-only
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, SyntaxError):
        return {}


def _parse_evidence(evidence_val) -> List[str]:
    """Parse evidence from Neo4j (may be JSON string or native list)."""
    if not evidence_val or evidence_val == "[]":
        return []
    if isinstance(evidence_val, list):
        return evidence_val
    try:
        parsed = json.loads(evidence_val)
        return parsed if isinstance(parsed, list) else []
    except (ValueError, TypeError):
        return []


def _convert_datetime(dt) -> datetime:
    """Convert Neo4j datetime to Python datetime"""
    if dt is None:
        return datetime.utcnow()
    if isinstance(dt, datetime):
        return dt
    if isinstance(dt, str):
        # Handle ISO format strings from Neo4j
        return datetime.fromisoformat(dt.replace("Z", "+00:00"))
    if hasattr(dt, "to_native"):
        return dt.to_native()
    try:
        return datetime(dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)
    except (AttributeError, TypeError):
        return datetime.utcnow()


import re as _re

_LUCENE_SPECIAL = _re.compile(r'(&&|\|\||[+\-!(){}\[\]^"~*?:\\/])')


def _to_lucene_prefix(query: str) -> str:
    """Escape Lucene special chars in a plain-text query and prefix-match each
    token (token* ) for substring-like recall via the fulltext index."""
    tokens = []
    for tok in query.split():
        esc = _LUCENE_SPECIAL.sub(r"\\\1", tok)
        if esc:
            tokens.append(esc + "*")
    return " ".join(tokens) if tokens else query


# Cypher predicate for a call that arrived with no tenant scope at all (D2).
UNSCOPED_MATCHES_NOTHING = "false"
# Structured ``error_category`` on the fail-closed log line, so operators can
# alert on dropped tenant scopes (same ``extra=`` shape the research engine uses).
UNSCOPED_ERROR_CATEGORY = "kg_unscoped_fail_closed"


def _has_tenant_scope(
    source_document_ids: Optional[List[str]], organization_id: Optional[str]
) -> bool:
    """True when the caller supplied an org or a document list (D2)."""
    return organization_id is not None or source_document_ids is not None


def _log_unscoped_fail_closed(method: str) -> None:
    """Log a dropped tenant scope at ERROR with a structured category (D2).

    Every production caller passes an organization_id or a document list, so
    reaching this means a scope was dropped upstream; the call fails closed.
    """
    logger.error(
        "%s called with no organization_id or source_document_ids — "
        "failing closed (no unscoped query runs)",
        method,
        extra={"error_category": UNSCOPED_ERROR_CATEGORY, "kg_method": method},
    )


def _entity_scope_predicate(
    alias: str,
    source_document_ids: Optional[List[str]],
    organization_id: Optional[str],
    params: Dict[str, Any],
    document_scope: bool = False,
) -> str:
    """Scope an entity by its org, with document IDs only for legacy fallback.

    A stamped foreign-org node must not become visible merely because it carries
    one of the caller's document IDs. ``document_scope`` also requires membership
    for matching-org nodes (project/document reads); NULL-org legacy nodes remain
    visible only when they belong to an authorized document.
    """
    if document_scope and (organization_id is None or source_document_ids is None):
        logger.error(
            "document-scoped graph read missing organization or document ids",
            extra={"error_category": UNSCOPED_ERROR_CATEGORY},
        )
        return UNSCOPED_MATCHES_NOTHING
    if organization_id is not None:
        params["organization_id"] = organization_id
        org_pred = f"{alias}.organization_id = $organization_id"
        if source_document_ids is not None:
            params["source_document_ids"] = source_document_ids
            doc_pred = _entity_in_documents_predicate(alias)
            if document_scope:
                return (
                    f"(({org_pred} OR {alias}.organization_id IS NULL)"
                    f" AND {doc_pred})"
                )
            return (
                f"({org_pred} OR ({alias}.organization_id IS NULL" f" AND {doc_pred}))"
            )
        return f"({org_pred})"
    if source_document_ids is not None:
        params["source_document_ids"] = source_document_ids
        return f"({_entity_in_documents_predicate(alias)})"
    else:
        # Both scopes None → a dropped tenant scope. Fail closed: match nothing
        # rather than every organization's entities (D2).
        _log_unscoped_fail_closed(f"_entity_scope_predicate({alias})")
        return UNSCOPED_MATCHES_NOTHING


def _entity_search_filters(
    source_document_ids: Optional[List[str]],
    organization_id: Optional[str],
    entity_types: Optional[List[EntityType]],
    require_source_document: bool,
    params: Dict[str, Any],
    document_scope: bool = False,
) -> List[str]:
    """Scope/type filters (alias ``e``) shared by ``search_entities`` and
    ``count_search_entities``, so a page and its total always agree.
    Mutates ``params`` with the bind vars it uses."""
    filters: List[str] = []
    scope = _entity_scope_predicate(
        "e", source_document_ids, organization_id, params, document_scope
    )
    if scope:
        filters.append(scope)
    if entity_types:
        filters.append("e.type IN $entity_types")
        params["entity_types"] = [t.value for t in entity_types]
    if require_source_document:
        filters.append(
            "e.source_document_id IS NOT NULL AND e.source_document_id <> ''"
        )
    return filters


def _two_endpoint_scope(
    alias_a: str,
    alias_b: str,
    source_document_ids: Optional[List[str]],
    organization_id: Optional[str],
    document_scope: bool = False,
) -> tuple[str, Dict[str, Any]]:
    """Scope a relationship/traversal query by BOTH endpoint Entity aliases (#50).

    Each endpoint follows ``_entity_scope_predicate``: a document ID may admit
    a NULL-org legacy node, never a node stamped with a different org.

    Returns a fragment with a LEADING "\\n  AND ..." plus the bind params to
    merge in. With neither scope the fragment is ``AND false`` (fail closed).
    """
    if not _has_tenant_scope(source_document_ids, organization_id) or (
        document_scope and (organization_id is None or source_document_ids is None)
    ):
        _log_unscoped_fail_closed(f"_two_endpoint_scope({alias_a}/{alias_b})")
        return f"\n  AND {UNSCOPED_MATCHES_NOTHING}", {}
    params: Dict[str, Any] = {}
    first = _entity_scope_predicate(
        alias_a, source_document_ids, organization_id, params, document_scope
    )
    second = _entity_scope_predicate(
        alias_b, source_document_ids, organization_id, params, document_scope
    )
    return f"\n  AND {first}\n  AND {second}", params


def _entity_document_ids_expr(alias: str) -> str:
    """Cypher for the *effective* per-document membership list of an Entity.

    :Entity nodes are shared by every document in an org that names the entity
    (the MERGE key has no document component), so ``source_document_id`` (set
    only ON CREATE) records merely the FIRST creator. ``document_ids`` is the
    reference-count list every entity write path appends to (KN2) and
    ``delete_document_graph`` subtracts from.

    Legacy nodes written before the property existed have no ``document_ids``;
    they are read as ``[source_document_id]`` — exactly the pre-KN2 semantics —
    or ``[]`` when that is also null (Cypher cannot store a list containing
    null, and a null-doc node never matched the old creator anchor either).
    """
    return (
        f"coalesce({alias}.document_ids, "
        f"CASE WHEN {alias}.source_document_id IS NULL THEN [] "
        f"ELSE [{alias}.source_document_id] END)"
    )


def _editable_entity_predicate(alias: str) -> str:
    """Require every effective document on a shared node to be editable."""
    document_ids = _entity_document_ids_expr(alias)
    return (
        f"(size({document_ids}) > 0 AND "
        f"all(doc_id IN {document_ids} WHERE doc_id IN $editable_document_ids))"
    )


def _entity_in_documents_predicate(alias: str) -> str:
    """Cypher: the Entity ``alias`` belongs to any document in
    ``$source_document_ids`` (GOO-495).

    Membership is the per-document ``document_ids`` list (KN2), not only the
    ``source_document_id`` creator stamp: an entity first extracted from
    document A is shared by document B, and a scope on B (a project that holds
    B but not A) must still see it. The creator-stamp disjunct keeps legacy
    nodes with no ``document_ids`` matching exactly as before (the same
    fallback as ``_entity_document_ids_expr``). Ids are bound parameters;
    ``alias`` may be the ``"{alias}"`` template placeholder that callers
    ``.format`` later. List containment is not index-backed.
    """
    return (
        f"({alias}.source_document_id IN $source_document_ids"
        f" OR any(doc_id IN coalesce({alias}.document_ids, [])"
        " WHERE doc_id IN $source_document_ids))"
    )


def _append_entity_document_id_clause(
    alias: str, docs_expr: str, carry: Tuple[str, ...] = ()
) -> str:
    """``WITH … SET`` that idempotently appends the ids in ``docs_expr`` to the
    entity's ``document_ids`` (KN2 reference count).

    ``docs_expr`` is a Cypher list built from bound parameters or row fields
    (never interpolated user text). Null ids are skipped, leaving the list
    unchanged (but still materialised from the legacy fallback); ids already
    present are not duplicated. Appending a whole list rather than one id makes
    the result independent of write order, so batch rows that merge into the
    same node can each carry every document that names it. ``carry`` names
    extra variables the WITH must keep in scope (e.g. the UNWIND row). Callers
    append their own RETURN.
    """
    kept = ", ".join((*carry, alias))
    links = _entity_document_links_expr(alias, "existing_document_ids")
    return (
        f"WITH {kept}, {_entity_document_ids_expr(alias)} AS existing_document_ids\n"
        f"WITH {kept}, existing_document_ids, {links} AS existing_document_links\n"
        f"SET {alias}.document_ids = existing_document_ids + [\n"
        f"    d IN {docs_expr}\n"
        f"    WHERE d IS NOT NULL AND NOT d IN existing_document_ids],\n"
        f"    {alias}.document_links = existing_document_links + [\n"
        f"    d IN {docs_expr}\n"
        f"    WHERE d IS NOT NULL\n"
        f"      AND NOT ($document_extractor + ':' + d) IN existing_document_links\n"
        f"    | $document_extractor + ':' + d]"
    )


class GraphExtractor(str, Enum):
    """Which extraction pipeline wrote a document's link to an entity or edge.

    Re-extraction reconciles per extractor: a spaCy re-run removes only links
    spaCy wrote, never the LLM job's, and vice versa. ``UNKNOWN`` covers
    writes with no extractor (``POST /entities``, ``/batch``, arXiv,
    multimodal) and every link written before extractors were recorded; it is
    never reconciled away — only a document delete removes it.
    """

    SPACY = "spacy"
    LLM = "llm"
    UNKNOWN = "unknown"


def _entity_document_links_expr(alias: str, members_expr: str) -> str:
    """Cypher for an Entity's per-extractor document links.

    ``document_links`` holds one ``"<extractor>:<document_id>"`` string per
    (extractor, document) pair that wrote the node (Neo4j properties cannot
    hold maps; document ids are UUIDs, so ``:`` never occurs in them).
    ``document_ids`` stays the plain union every reader and
    ``delete_document_graph`` already use: a document is a member while any of
    its links remains. New nodes start with ``[]`` (ON CREATE). A node written
    before links existed has none, so its current members (``members_expr``)
    are read as ``unknown:`` links — kept by every reconcile.
    """
    return (
        f"coalesce({alias}.document_links, "
        f"[d IN {members_expr} | '{GraphExtractor.UNKNOWN.value}:' + d])"
    )


def _append_relationship_extractor_clause(carry: Tuple[str, ...]) -> str:
    """``WITH … SET`` that records ``$document_extractor`` on edge ``r``.

    A RELATED_TO edge is already per-document (``source_document_id`` is in
    its MERGE key), so it only needs the set of extractors that asserted it.
    New edges start with ``[]`` (ON CREATE); an edge written before this has
    no list and reads as ``['unknown']``, which no reconcile removes.
    """
    kept = ", ".join((*carry, "r"))
    return (
        f"WITH {kept}, coalesce(r.extractors, "
        f"['{GraphExtractor.UNKNOWN.value}']) AS existing_extractors\n"
        f"SET r.extractors = existing_extractors + CASE\n"
        f"    WHEN $document_extractor IN existing_extractors THEN []\n"
        f"    ELSE [$document_extractor] END"
    )


def _document_graph_queries(
    document_id: str,
    organization_id: Optional[str],
    extractor: Optional[GraphExtractor] = None,
    kept_entities: Optional[List[List[str]]] = None,
    kept_relationships: Optional[List[List[str]]] = None,
) -> Tuple[str, str, Dict[str, Any]]:
    """The two statements that remove a document from the graph.

    Without ``extractor`` (``delete_document_graph``) everything of the
    document goes: all its edges, every link to it, then its membership. With
    ``extractor`` (``reconcile_document_graph``) only that extractor's links
    and edge assertions for entities/edges NOT in ``kept_*`` go, and the
    document stays a member while another extractor's (or an ``unknown``)
    link to it remains. Both kept lists are bound parameters, never
    interpolated. Returns ``(rel_query, node_query, params)``.
    """
    params: Dict[str, Any] = {
        "source_document_id": str(document_id),
        "document_link_suffix": f":{document_id}",
    }
    rel_org_filter = ""
    node_org_filter = ""
    if organization_id is not None:
        params["organization_id"] = str(organization_id)
        rel_org_filter = (
            "\n                    WHERE (r.organization_id = $organization_id"
            "\n                        OR r.organization_id IS NULL)"
        )
        node_org_filter = (
            "\n                          (e.organization_id = $organization_id"
            "\n                        OR e.organization_id IS NULL)"
            "\n                      AND"
        )
    member_ids = _entity_document_ids_expr("e")
    if extractor is None:
        # Step 1: this document's relationships (per-document provenance edges).
        rel_query = f"""
                    MATCH ()-[r:RELATED_TO {{source_document_id: $source_document_id}}]->(){rel_org_filter}
                    DELETE r
                    RETURN count(r) as deleted_count
                    """
        # Step 2 head: every member node loses the doc and all of its links.
        # A comprehension over a null list is null, so legacy nodes (no
        # document_links) keep reading their members as unknown links.
        node_head = f"""
                    MATCH (e:Entity)
                    WHERE{node_org_filter} $source_document_id IN {member_ids}
                    WITH e, [d IN {member_ids} WHERE d <> $source_document_id] AS remaining_document_ids
                    SET e.document_ids = remaining_document_ids,
                        e.document_links = [l IN e.document_links WHERE NOT l ENDS WITH $document_link_suffix],"""
    else:
        if extractor == GraphExtractor.UNKNOWN:
            raise ValueError("unknown-extractor links are never reconciled")
        params["document_extractor"] = extractor.value
        params["document_link"] = f"{extractor.value}:{document_id}"
        params["kept_entities"] = kept_entities or []
        params["kept_relationships"] = kept_relationships or []
        rel_kept_filter = (
            "\n                      AND"
            if rel_org_filter
            else "\n                    WHERE"
        )
        # Step 1: withdraw this extractor's assertion from the doc's edges it
        # no longer emits; delete an edge only when no extractor asserts it.
        # Legacy edges (no extractors list) never match.
        rel_query = f"""
                    MATCH (source)-[r:RELATED_TO {{source_document_id: $source_document_id}}]->(target){rel_org_filter}{rel_kept_filter} $document_extractor IN r.extractors
                      AND NOT [source.id, target.id, r.type] IN $kept_relationships
                    SET r.extractors = [x IN r.extractors WHERE x <> $document_extractor],
                        r.updated_at = datetime()
                    WITH r
                    WHERE size(r.extractors) = 0
                    DELETE r
                    RETURN count(r) as deleted_count
                    """
        # Step 2 head: drop this extractor's link from entities it no longer
        # emits; the doc leaves document_ids only when no link to it remains.
        # Legacy nodes (no document_links) never match.
        node_head = f"""
                    MATCH (e:Entity)
                    WHERE{node_org_filter} $document_link IN e.document_links
                      AND NOT [e.type, e.canonical_key] IN $kept_entities
                    WITH e, [l IN e.document_links WHERE l <> $document_link] AS remaining_document_links
                    WITH e, remaining_document_links, CASE
                        WHEN any(l IN remaining_document_links WHERE l ENDS WITH $document_link_suffix)
                        THEN {member_ids}
                        ELSE [d IN {member_ids} WHERE d <> $source_document_id] END AS remaining_document_ids
                    SET e.document_ids = remaining_document_ids,
                        e.document_links = remaining_document_links,"""
    # Step 2 tail: re-point the creator stamp if the doc left, then delete
    # only nodes left with NO document AND no relationships. All three guards
    # are load-bearing: the membership guard keeps nodes other docs still
    # mention (KN2); the non-null source_document_id guard keeps nodes that
    # were created without any document; the COUNT { (e)--() } = 0 orphan
    # guard keeps nodes other docs' edges still touch.
    node_query = node_head + """
                        e.source_document_id = CASE
                            WHEN e.source_document_id = $source_document_id
                                 AND NOT $source_document_id IN remaining_document_ids
                                 AND size(remaining_document_ids) > 0
                            THEN remaining_document_ids[0]
                            ELSE e.source_document_id END,
                        e.updated_at = datetime()
                    WITH e, remaining_document_ids
                    WHERE size(remaining_document_ids) = 0
                      AND e.source_document_id IS NOT NULL
                      AND COUNT { (e)--() } = 0
                    DELETE e
                    RETURN count(e) as deleted_count
                    """
    return rel_query, node_query, params


def _safe_relationship_type(value: Optional[str]) -> RelationshipType:
    """Safely convert string to RelationshipType, falling back to RELATED_TO"""
    if not value:
        return RelationshipType.RELATED_TO
    try:
        return RelationshipType(value)
    except ValueError:
        logger.debug(f"Unknown RelationshipType '{value}', using RELATED_TO")
        return RelationshipType.RELATED_TO


def _safe_entity_type(value: Optional[str]) -> EntityType:
    """Safely convert string to EntityType, falling back to OTHER for unknown values"""
    if not value:
        return EntityType.OTHER
    try:
        return EntityType(value)
    except ValueError:
        logger.debug(f"Unknown EntityType '{value}', using OTHER")
        return EntityType.OTHER


def _safe_extraction_method(value: Optional[str]) -> ExtractionMethod:
    """Safely convert string to ExtractionMethod, falling back to UNKNOWN for None/unknown values"""
    if not value:
        return ExtractionMethod.UNKNOWN

    # Map common aliases
    alias_map = {
        "llm": "llm_extraction",
        "spacy": "spacy_ner",
        "pattern": "pattern_matching",
        "rules": "rule_based",
    }
    normalized = alias_map.get(value.lower(), value)

    try:
        return ExtractionMethod(normalized)
    except ValueError:
        logger.debug(f"Unknown ExtractionMethod '{value}', using UNKNOWN")
        return ExtractionMethod.UNKNOWN


def _counts_toward_breaker(error: BaseException) -> bool:
    """True for errors that mean Neo4j is down or hung (GOO-459).

    Connection loss and every kind of timeout count; query bugs (syntax,
    constraint, type errors) do not, so a bad query cannot open the breaker.
    """
    if isinstance(
        error,
        (
            ServiceUnavailable,
            SessionExpired,
            ConnectionAcquisitionTimeoutError,
            TimeoutError,
        ),
    ):
        return True
    return isinstance(error, Neo4jError) and "TransactionTimedOut" in (error.code or "")


class _TimeoutSession:
    """Session wrapper that puts a server-enforced timeout on every query.

    The driver has no default transaction timeout, so without this a hung
    query held its threadpool worker indefinitely (GOO-459). Plain-string
    queries become ``Query(text, timeout=...)``; explicit transactions get the
    same default. A caller-built ``Query`` or explicit ``timeout`` wins.
    Everything else is delegated to the wrapped session unchanged.
    """

    def __init__(self, session: Session, timeout: float):
        self._session = session
        self._timeout = timeout

    def run(self, query: Any, parameters: Any = None, **kwargs: Any) -> Any:
        if isinstance(query, str):
            query = Query(query, timeout=self._timeout)
        return self._session.run(query, parameters, **kwargs)

    def begin_transaction(
        self, metadata: Any = None, timeout: Optional[float] = None
    ) -> Any:
        return self._session.begin_transaction(
            metadata=metadata,
            timeout=self._timeout if timeout is None else timeout,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)


class KnowledgeGraphService:
    """Service for managing knowledge graph operations using Neo4j"""

    _driver_instance: Optional[Driver] = None
    _driver_lock = threading.Lock()
    # Process-wide latch: flips True only after _ensure_schema succeeds. Stays
    # False if the first attempt was blocked (e.g. the neo4j circuit breaker was
    # open at startup), so a later call retries instead of leaving the pod
    # permanently on the unindexed CONTAINS fallback.
    _schema_ensured: bool = False

    def __init__(self):
        self.driver: Optional[Driver] = None
        self.uri = settings.NEO4J_URI
        self.user = settings.NEO4J_USER
        self.password = settings.NEO4J_PASSWORD
        # Explicit database name for queries that need it (dbms.database.details)
        # — never read the private per-session database attribute.
        self.database = getattr(settings, "NEO4J_DATABASE", "neo4j") or "neo4j"
        # Re-entrancy guard: _maybe_ensure_schema -> _ensure_schema -> get_session
        # would otherwise recurse back into _maybe_ensure_schema on the same
        # instance. Per-instance flag keeps that nested call a no-op.
        self._ensuring_schema = False
        # Do not connect immediately to avoid import-time side effects
        # self._connect()

    async def __aenter__(self):
        self._connect()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        # We don't close the shared driver here anymore
        pass

    @classmethod
    def close_driver(cls):
        """Close the shared driver instance"""
        with cls._driver_lock:
            if cls._driver_instance:
                cls._driver_instance.close()
                cls._driver_instance = None
                logger.info("Closed shared Neo4j driver")

    def _connect(self):
        """Establish connection to Neo4j database (using shared driver)"""
        # Fast path: driver already exists
        if KnowledgeGraphService._driver_instance:
            self.driver = KnowledgeGraphService._driver_instance
            return

        # Slow path: create driver with lock to prevent race conditions
        with KnowledgeGraphService._driver_lock:
            # Double-checked locking
            if KnowledgeGraphService._driver_instance:
                self.driver = KnowledgeGraphService._driver_instance
                return

            try:
                KnowledgeGraphService._driver_instance = GraphDatabase.driver(
                    self.uri,
                    auth=(self.user, self.password),
                    max_connection_lifetime=3600,
                    max_connection_pool_size=50,
                    connection_timeout=settings.NEO4J_CONNECTION_TIMEOUT_SECONDS,
                    connection_acquisition_timeout=(
                        settings.NEO4J_CONNECTION_ACQUISITION_TIMEOUT_SECONDS
                    ),
                )
                self.driver = KnowledgeGraphService._driver_instance

                # Test connection
                with self.driver.session() as session:
                    session.run("RETURN 1")
                logger.info(f"Connected to Neo4j at {self.uri}")

                # Ensure constraints + indexes (incl. the entity_fulltext_idx
                # backing search_entities) exist now that the driver is up.
                # Nothing else calls _ensure_schema on the hot path, so on a
                # fresh Neo4j the fulltext index was never created and every
                # search silently fell back to an unindexed CONTAINS scan.
                # Idempotent (IF NOT EXISTS). Goes through _maybe_ensure_schema
                # so that if the breaker is open right now the latch stays unset
                # and get_session retries it once the breaker recovers.
                self._maybe_ensure_schema()
            except Exception as e:
                logger.error(f"Failed to connect to Neo4j: {e}")
                # Don't raise here, let the caller handle it or retry later
                self.driver = None
                KnowledgeGraphService._driver_instance = None

    @contextmanager
    def get_session(self, database: str = "neo4j") -> Session:
        """Context manager for database sessions with circuit breaker protection"""
        # Check circuit breaker before attempting connection
        breaker = get_circuit_breaker("neo4j")
        if breaker and not breaker.can_execute():
            raise CircuitBreakerError(
                "neo4j", "Neo4j circuit breaker is open - service unavailable"
            )

        if not self.driver:
            self._connect()

        if not self.driver:
            if breaker:
                breaker.record_failure()
            raise RuntimeError("Neo4j driver not initialized")

        # Retry the one-time schema bootstrap if a prior attempt was blocked
        # (e.g. breaker open at first connect). No-op once the latch is set or
        # while a schema-ensure is already in flight on this instance.
        self._maybe_ensure_schema()

        session = self.driver.session(database=database)
        try:
            yield _TimeoutSession(session, settings.NEO4J_QUERY_TIMEOUT_SECONDS)
            # Record success on clean exit
            if breaker:
                breaker.record_success()
        except Exception as e:
            # Record failure for connection-related errors and timeouts (a
            # hung Neo4j must open the breaker); query bugs do not count.
            if breaker and _counts_toward_breaker(e):
                breaker.record_failure(e)
            raise
        finally:
            session.close()

    def _maybe_ensure_schema(self):
        """Run the one-time schema bootstrap, retrying until it actually lands.

        ``_connect`` caches the shared driver as soon as its ``RETURN 1`` probe
        succeeds — and that probe bypasses the circuit breaker. ``_ensure_schema``
        does not: it goes through ``get_session``, which raises
        ``CircuitBreakerError`` while the neo4j breaker is open. So if the breaker
        is open at first connect (Neo4j briefly flaky, then recovers), the driver
        is cached but schema creation is skipped — and the ``_connect`` fast path
        never re-runs it, leaving the pod permanently on the unindexed CONTAINS
        fallback. Calling this from ``get_session`` retries the bootstrap on a
        later request once the breaker closes.

        Lock-free by design: the DDL is idempotent (``IF NOT EXISTS``) and Neo4j
        serializes schema changes, so a rare concurrent double-run is harmless —
        cheaper than ordering a new lock against ``_driver_lock``. The per-instance
        ``_ensuring_schema`` guard stops the nested ``get_session`` call inside
        ``_ensure_schema`` from recursing back in.
        """
        if KnowledgeGraphService._schema_ensured or self._ensuring_schema:
            return
        # Don't attempt (and don't latch) while the breaker is open — retry later.
        breaker = get_circuit_breaker("neo4j")
        if breaker and not breaker.can_execute():
            return

        self._ensuring_schema = True
        try:
            self._ensure_schema()
            KnowledgeGraphService._schema_ensured = True
        except Exception as schema_err:  # noqa: BLE001
            # Best-effort: a schema hiccup must not break callers — queries still
            # work via the CONTAINS fallback, and the latch stays unset so a
            # later call retries.
            logger.warning("Neo4j schema init deferred: %s", schema_err)
        finally:
            self._ensuring_schema = False

    def _ensure_schema(self):
        """Ensure database schema constraints and indexes exist"""
        if not self.driver:
            self._connect()

        if not self.driver:
            logger.warning("Skipping schema initialization - no connection to Neo4j")
            return

        try:
            with self.get_session() as session:
                # Create constraints
                constraints = [
                    "CREATE CONSTRAINT entity_id_unique IF NOT EXISTS FOR (e:Entity) REQUIRE e.id IS UNIQUE",
                    # Identity for idempotent MERGE: one node per
                    # (canonical_key, type, organization_id) so re-ingest dedups
                    # WITHOUT collapsing two orgs' same name+type entities onto
                    # one shared node (tenant isolation). Migrate from the old
                    # (canonical_key, type) constraint: drop it, then create the
                    # composite. The new key is a strict superset so existing
                    # nodes stay unique; the tolerant loop below swallows a
                    # missing-drop / already-exists on either statement, and a
                    # failed migration cannot crash the schema bootstrap.
                    "DROP CONSTRAINT entity_canonical_unique IF EXISTS",
                    "CREATE CONSTRAINT entity_canonical_org_unique IF NOT EXISTS FOR (e:Entity) REQUIRE (e.canonical_key, e.type, e.organization_id) IS UNIQUE",
                    "CREATE CONSTRAINT document_id_unique IF NOT EXISTS FOR (d:Document) REQUIRE d.id IS UNIQUE",
                    "CREATE INDEX entity_name_index IF NOT EXISTS FOR (e:Entity) ON (e.name)",
                    "CREATE INDEX entity_type_index IF NOT EXISTS FOR (e:Entity) ON (e.type)",
                    # Hottest filter in the service (org/tenant scoping). Without this the
                    # `source_document_id IN [...]` predicate is a full label scan.
                    "CREATE INDEX entity_source_doc_index IF NOT EXISTS FOR (e:Entity) ON (e.source_document_id)",
                    "CREATE INDEX document_title_index IF NOT EXISTS FOR (d:Document) ON (d.title)",
                    "CREATE INDEX relationship_strength_index IF NOT EXISTS FOR ()-[r:RELATED_TO]-() ON (r.strength)",
                    # get_all_relationships orders by r.created_at for pagination.
                    "CREATE INDEX relationship_created_at_index IF NOT EXISTS FOR ()-[r:RELATED_TO]-() ON (r.created_at)",
                    # Fulltext index backs search_entities (replaces the unindexed CONTAINS scan).
                    "CREATE FULLTEXT INDEX entity_fulltext_idx IF NOT EXISTS FOR (e:Entity) ON EACH [e.name]",
                    # Direct tenant scoping (replaces the org-doc-id IN-list once backfilled).
                    "CREATE INDEX entity_organization_index IF NOT EXISTS FOR (e:Entity) ON (e.organization_id)",
                ]

                # The tenant-isolation constraint is critical: if it can't be
                # created we must NOT latch _schema_ensured (else the failure is
                # permanently masked and the constraint never retried). Other
                # constraints/indexes stay best-effort.
                _CRITICAL = "entity_canonical_org_unique"
                critical_failed = False
                for constraint in constraints:
                    try:
                        session.run(constraint)
                        logger.debug(f"Applied schema: {constraint}")
                    except Exception as e:
                        if "already exists" not in str(e).lower():
                            logger.warning(f"Failed to apply constraint: {e}")
                            if _CRITICAL in constraint:
                                critical_failed = True

                if critical_failed:
                    # Raise so _maybe_ensure_schema leaves the latch unset and a
                    # later connect retries the migration.
                    raise RuntimeError(
                        "tenant-isolation constraint "
                        f"{_CRITICAL} not created; will retry on next connect"
                    )

                logger.info("Database schema ensured")
        except Exception as e:
            logger.error(f"Failed to ensure database schema: {e}")
            raise

    def close(self):
        """
        Close Neo4j driver connection.

        NOTE: With Singleton pattern, we DO NOT close the shared driver here.
        The driver should remain open for the application lifetime.
        Use close_driver() class method for explicit shutdown.
        """
        # if self.driver:
        #     self.driver.close()
        #     logger.info("Neo4j connection closed")
        pass

    # Entity Management
    def create_entity(
        self,
        request: CreateEntityRequest,
        *,
        extractor: GraphExtractor = GraphExtractor.UNKNOWN,
        editable_document_ids: Optional[List[str]] = None,
    ) -> EntityResponse:
        """Create a new entity in the knowledge graph.

        ``extractor`` records which pipeline wrote the document link (see
        :class:`GraphExtractor`); callers without one keep ``UNKNOWN``.
        """
        if not request.name or not request.name.strip():
            raise ValueError("Entity name cannot be blank or whitespace-only")
        require_editable_graph_documents(
            [request.source_document_id], editable_document_ids
        )
        request.name = request.name.strip()

        start_time = time.time()
        entity_id = str(uuid.uuid4())
        # Stable identity for dedup. Re-ingesting the same name+type, or two
        # documents naming the same entity, MERGE onto one node instead of
        # CREATEing a fresh UUID each time (the old behavior duplicated nodes
        # endlessly and broke cross-document linking).
        canonical_key = request.name.strip().lower()

        try:
            with self.get_session() as session:
                # organization_id is part of the MERGE identity so two orgs'
                # same name+type entities get separate nodes (tenant isolation).
                # Coalesced to "" because Cypher cannot MERGE on a null key; the
                # stored property therefore equals the key (never re-set to null
                # in ON CREATE/ON MATCH, which would desync key and property and
                # cause duplicate nodes on the next MERGE).
                # source_document_id stays the ON CREATE creator stamp (reads
                # key on it); document_ids is the per-document reference count
                # that every write — create or match — appends to (KN2).
                guard = ""
                if editable_document_ids is not None:
                    guard = f"""
                OPTIONAL MATCH (existing:Entity:{request.entity_type.value} {{canonical_key: $canonical_key, type: $entity_type, organization_id: $org_key}})
                WITH collect(existing) AS matches
                WHERE all(existing IN matches WHERE {_editable_entity_predicate('existing')})
                    """
                query = f"""
                {guard}
                MERGE (e:Entity:{request.entity_type.value} {{canonical_key: $canonical_key, type: $entity_type, organization_id: $org_key}})
                ON CREATE SET
                    e.id = $id,
                    e.name = $name,
                    e.confidence_score = $confidence_score,
                    e.extraction_method = $extraction_method,
                    e.position = $position,
                    e.context = $context,
                    e.metadata = $metadata,
                    e.source_document_id = $source_document_id,
                    e.document_links = [],
                    e.created_at = datetime(),
                    e.updated_at = datetime()
                ON MATCH SET
                    e.name = $name,
                    e.updated_at = datetime(),
                    e.confidence_score = CASE
                        WHEN $confidence_score > e.confidence_score THEN $confidence_score
                        ELSE e.confidence_score END
                {_append_entity_document_id_clause("e", "[$source_document_id]")}
                RETURN e.id AS resolved_id, e.created_at AS created_at, e.updated_at AS updated_at
                """

                params = {
                    "id": entity_id,
                    "canonical_key": canonical_key,
                    "name": request.name,
                    "entity_type": request.entity_type.value,
                    "confidence_score": request.confidence_score,
                    "extraction_method": request.extraction_method.value,
                    "position": request.position,
                    "context": request.context,
                    "metadata": (
                        json.dumps(request.metadata) if request.metadata else "{}"
                    ),
                    "source_document_id": request.source_document_id,
                    "org_key": getattr(request, "organization_id", None) or "",
                    "document_extractor": extractor.value,
                }
                if editable_document_ids is not None:
                    params["editable_document_ids"] = editable_document_ids
                result = session.run(query, params)

                node = result.single()
                if not node:
                    if editable_document_ids is not None:
                        raise GraphMutationPermissionError(
                            "Graph mutation is not permitted"
                        )
                    raise RuntimeError("Failed to create entity")

                # Use the node's resolved id (existing on MATCH, new on CREATE) —
                # never assume the freshly generated UUID was persisted.
                resolved_id = node["resolved_id"]
                processing_time = time.time() - start_time
                logger.info(
                    "Upserted entity %s (%s) in %.3fs",
                    resolved_id,
                    request.entity_type.value,
                    processing_time,
                )

                return EntityResponse(
                    id=resolved_id,
                    name=request.name,
                    entity_type=request.entity_type,
                    confidence_score=request.confidence_score,
                    extraction_method=request.extraction_method,
                    position=request.position,
                    context=request.context,
                    metadata=request.metadata,
                    source_document_id=request.source_document_id,
                    created_at=datetime.utcnow(),
                    updated_at=datetime.utcnow(),
                )

        except Exception as e:
            logger.error(
                "Error creating entity %s (%s): %s",
                entity_id,
                request.entity_type.value,
                type(e).__name__,
            )
            raise

    def get_entity(
        self,
        entity_id: str,
        source_document_ids: Optional[List[str]] = None,
        organization_id: Optional[str] = None,
    ) -> Optional[EntityResponse]:
        """Retrieve an entity by ID, optionally scoped to organization documents"""
        try:
            with self.get_session() as session:
                params: Dict[str, Any] = {"entity_id": entity_id}
                scope = _entity_scope_predicate(
                    "e", source_document_ids, organization_id, params
                )
                where = f"\n                    WHERE {scope}" if scope else ""
                query = f"""
                    MATCH (e:Entity {{id: $entity_id}}){where}
                    RETURN e
                    """

                result = session.run(query, params)
                node = result.single()

                if not node:
                    return None

                e = node["e"]
                return EntityResponse(
                    id=e["id"],
                    name=e["name"],
                    entity_type=_safe_entity_type(e["type"]),
                    confidence_score=e["confidence_score"],
                    extraction_method=_safe_extraction_method(e["extraction_method"]),
                    position=e.get("position"),
                    context=e.get("context"),
                    metadata=_parse_metadata(e.get("metadata", "{}")),
                    source_document_id=e.get("source_document_id"),
                    created_at=_convert_datetime(e["created_at"]),
                    updated_at=(
                        _convert_datetime(e["updated_at"])
                        if e.get("updated_at")
                        else None
                    ),
                )
        except Exception as e:
            # Re-raise: a driver/breaker/query failure must not read as "not
            # found" (audit #2123 item 4). Routes map it to 503.
            logger.error(f"Error retrieving entity {entity_id}: {e}")
            raise

    def can_mutate_entity(
        self,
        entity_id: str,
        organization_id: str,
        editable_document_ids: Optional[List[str]],
    ) -> bool:
        """Check a queued merge participant before touching its relationships.

        The mutating Cypher repeats this predicate, so a membership change
        between preflight and the write cannot make the final write succeed.
        """
        if not organization_id:
            return False
        params: Dict[str, Any] = {"entity_id": entity_id}
        scope = _entity_scope_predicate("e", None, organization_id, params)
        if editable_document_ids is not None:
            params["editable_document_ids"] = editable_document_ids
            scope += f" AND {_editable_entity_predicate('e')}"
        with self.get_session() as session:
            record = session.run(
                f"MATCH (e:Entity {{id: $entity_id}}) WHERE {scope} "
                "RETURN count(e) AS permitted",
                params,
            ).single()
            return bool(record and record["permitted"])

    def update_entity(
        self,
        entity_id: str,
        request: UpdateEntityRequest,
        source_document_ids: Optional[List[str]] = None,
        organization_id: Optional[str] = None,
        editable_document_ids: Optional[List[str]] = None,
    ) -> Optional[EntityResponse]:
        """Update a scoped entity only if all its documents are editable."""
        try:
            with self.get_session() as session:
                # Build update parameters dynamically
                update_fields = []
                params = {"entity_id": entity_id, "updated_at": datetime.utcnow()}
                scope = _entity_scope_predicate(
                    "e", source_document_ids, organization_id, params
                )
                if editable_document_ids is not None:
                    params["editable_document_ids"] = editable_document_ids
                    scope += f" AND {_editable_entity_predicate('e')}"

                if request.name is not None:
                    update_fields.append("e.name = $name")
                    params["name"] = request.name

                if request.confidence_score is not None:
                    update_fields.append("e.confidence_score = $confidence_score")
                    params["confidence_score"] = request.confidence_score

                if request.metadata is not None:
                    update_fields.append("e.metadata = $metadata")
                    params["metadata"] = (
                        json.dumps(request.metadata) if request.metadata else "{}"
                    )

                if update_fields:
                    update_fields.append("e.updated_at = $updated_at")
                set_clause = f"SET {', '.join(update_fields)}" if update_fields else ""

                tenant_filter = f"\nWHERE {scope}" if scope else ""
                query = f"""
                MATCH (e:Entity {{id: $entity_id}}){tenant_filter}
                {set_clause}
                RETURN e
                """

                result = session.run(query, params)
                node = result.single()

                if not node:
                    return None

                e = node["e"]
                return EntityResponse(
                    id=e["id"],
                    name=e["name"],
                    entity_type=_safe_entity_type(e["type"]),
                    confidence_score=e["confidence_score"],
                    extraction_method=_safe_extraction_method(e["extraction_method"]),
                    position=e.get("position"),
                    context=e.get("context"),
                    metadata=_parse_metadata(e.get("metadata", "{}")),
                    source_document_id=e.get("source_document_id"),
                    created_at=_convert_datetime(e["created_at"]),
                    updated_at=(
                        _convert_datetime(e["updated_at"])
                        if e.get("updated_at")
                        else None
                    ),
                )
        except Exception as e:
            logger.error(f"Error updating entity {entity_id}: {e}")
            raise

    def delete_entity(
        self,
        entity_id: str,
        source_document_ids: Optional[List[str]] = None,
        organization_id: Optional[str] = None,
        editable_document_ids: Optional[List[str]] = None,
    ) -> bool:
        """Delete a scoped entity only if all its documents are editable."""
        if editable_document_ids is not None and not organization_id:
            raise GraphMutationPermissionError("Graph mutation is not permitted")
        try:
            with self.get_session() as session:
                params: Dict[str, Any] = {"entity_id": entity_id}
                scope = _entity_scope_predicate(
                    "e", source_document_ids, organization_id, params
                )
                if editable_document_ids is not None:
                    params["editable_document_ids"] = editable_document_ids
                    scope += f" AND {_editable_entity_predicate('e')}"
                    # DETACH DELETE destroys every incident edge. A shared
                    # node can have an edge asserted by a different document
                    # even when all of the node's own members are editable.
                    # Check each edge and its opposite endpoint in the same
                    # Neo4j write query, so a concurrent link cannot bypass a
                    # route/worker preflight.
                    scope += f""" AND NOT EXISTS {{
                        MATCH (e)-[incident]-(other)
                        WHERE incident.source_document_id IS NULL
                           OR NOT (incident.source_document_id IN $editable_document_ids)
                           OR other.organization_id IS NULL
                           OR other.organization_id <> $organization_id
                           OR NOT {_editable_entity_predicate('other')}
                    }}"""
                where = f"\n                    WHERE {scope}" if scope else ""
                query = f"""
                    MATCH (e:Entity {{id: $entity_id}}){where}
                    DETACH DELETE e
                    RETURN count(e) as deleted_count
                    """

                result = session.run(query, params)
                deleted_count = result.single()["deleted_count"]

                if deleted_count > 0:
                    logger.info(f"Deleted entity {entity_id}")
                    return True
                else:
                    logger.warning(f"Entity {entity_id} not found for deletion")
                    return False
        except Exception as e:
            logger.error(f"Error deleting entity {entity_id}: {e}")
            raise

    def delete_document_graph(
        self,
        document_id: str,
        organization_id: Optional[str] = None,
    ) -> Tuple[int, int]:
        """Best-effort reference-count deletion of a document's graph (audit D2).

        Deleting a document soft-deletes its Postgres ``Entity`` rows but
        historically left the mirrored Neo4j graph untouched, so a deleted
        document's graph data orphaned forever.

        :Entity nodes are NOT per-document: both creation paths MERGE on
        ``(canonical_key, type, organization_id)`` — no document component — so
        one node is *shared* by every document in the org that names the entity,
        and ``e.source_document_id`` (set only ON CREATE) records merely the
        FIRST creator. A node-anchored ``DETACH DELETE`` would therefore destroy
        other documents' relationships whenever the deleted doc happened to be
        the node's creator. Only RELATED_TO relationships carry true per-document
        provenance (``r.source_document_id`` is part of their MERGE key).

        Since the spaCy ingestion fan-out writes nodes only (never edges), the
        creator stamp alone was not enough: with docs A and B both naming
        "BERT" and A ingested first, deleting A deleted the shared node and B
        silently lost the entity while its ``neo4j_index_status`` stayed
        ``completed`` (audit KN2). Every entity write path therefore also
        appends the writing document to ``e.document_ids`` — a per-document
        reference count — and this method subtracts from it.

        So this deletes in two steps, inside one transaction:

        1. DELETE this document's *relationships* (``r.source_document_id`` =
           the doc id) — the per-document part of the graph.
        2. For every entity node whose effective membership list
           (``_entity_document_ids_expr``: ``document_ids``, or
           ``[source_document_id]`` on legacy nodes) contains this doc, remove
           the doc id from ``document_ids``. If the node's creator stamp was
           this doc and other documents remain, re-point
           ``source_document_id`` to one of them so doc-scoped reads keep
           finding it. Then DELETE only the nodes with NO remaining document
           AND no relationships (``COUNT { (e)--() } = 0`` — Neo4j 5.x syntax,
           dev runs 5.26). Plain ``DELETE`` (not ``DETACH``) so if the orphan
           guard ever regresses, Neo4j raises on a still-connected node instead
           of silently destroying shared data.

        A node still referenced by another document survives (its membership
        list is non-empty). A node with no remaining document but still
        connected via another doc's edges survives too; its
        ``source_document_id`` may then point at a deleted document — harmless
        for reads. Legacy nodes (no ``document_ids``) behave exactly as before
        this change: they die only when this doc created them and they are
        orphaned. A node created without any document (``POST /entities`` with
        no source, the arXiv path) has a null ``source_document_id`` and is never
        deleted here, even after a document later named it and was deleted —
        the same protection the old creator-anchored match gave it. No data
        migration is attempted here.

        ``source_document_id`` is globally unique to one document in one org, so
        both steps are already tenant-isolated; the ``organization_id``
        predicates are defense-in-depth for property-based graph tenancy, kept
        broad on legacy NULL-org nodes/edges so pre-backfill data for this doc
        is still reaped. They are AND'd with the doc anchor (never OR — that
        would widen the delete to the whole org's graph); this deliberately does
        NOT reuse ``_entity_scope_predicate``, whose OR semantics are for read
        breadth. List containment is not index-backed, so step 2 is an
        org-index-narrowed scan (a label scan when ``organization_id`` is
        None); document deletes are rare enough for that.

        Returns ``(deleted_relationships, deleted_nodes)``. Raises on driver /
        circuit breaker failure; callers isolate it (best-effort at the delete
        endpoint).
        """
        rel_query, node_query, params = _document_graph_queries(
            document_id, organization_id
        )
        deleted_relationships, deleted_nodes = self._run_document_graph_queries(
            rel_query, node_query, params
        )
        logger.info(
            "Deleted %d graph relationships and %d orphaned entities "
            "for document %s (org=%s)",
            deleted_relationships,
            deleted_nodes,
            document_id,
            organization_id,
        )
        return deleted_relationships, deleted_nodes

    def reconcile_document_graph(
        self,
        document_id: str,
        organization_id: Optional[str],
        *,
        extractor: GraphExtractor,
        entities: Sequence[CreateEntityRequest],
        relationships: Sequence[CreateRelationshipRequest],
    ) -> Tuple[int, int]:
        """Drop the graph links ``extractor`` no longer emits for a document.

        Entity writes only append to ``e.document_ids`` (KN2), so re-extracting
        a document that stopped naming X left the document in X's membership
        and its per-document X edges in place: X stayed alive and, when this
        document created it, visible in the document's scoped graph. Call this
        after a *complete, error-free* re-extraction has been written, passing
        the requests that were written. It diffs instead of replacing, so
        entities still emitted keep their ids and creator stamps, and it is
        scoped to ``extractor`` (see :class:`GraphExtractor`): a spaCy re-run
        never removes what the LLM job wrote for the same document, or the
        reverse. In one transaction it:

        1. withdraws ``extractor`` from this document's RELATED_TO edges whose
           ``[source.id, target.id, type]`` is not among ``relationships``,
           deleting an edge only when no extractor asserts it any more;
        2. removes the ``extractor:document`` link from entities whose
           ``[type, canonical_key]`` is not among ``entities``. The document
           leaves ``document_ids`` only when no other link to it remains; then
           ``delete_document_graph``'s step 2 applies (re-point the creator
           stamp, delete only nodes with no document, a non-null stamp and no
           edges).

        ``unknown`` links and extractor lists — writes without an extractor and
        everything written before links were recorded — never match, so they
        are kept. Legacy nodes/edges missing a key compare as null and are kept
        too. ``extractor`` must not be ``UNKNOWN`` (ValueError). An empty
        ``entities`` list is a no-op: an extraction that found nothing is far
        more likely an extractor fault than a document that names nothing, and
        reconciling it would strip the whole document.

        Returns ``(deleted_relationships, deleted_nodes)``. Raises on driver /
        circuit breaker failure; callers isolate it (the document then keeps
        its stale membership, i.e. the pre-reconcile behaviour).
        """
        if extractor == GraphExtractor.UNKNOWN:
            raise ValueError("unknown-extractor links are never reconciled")
        kept_entities: List[List[str]] = []
        for entity in entities:
            key = [entity.entity_type.value, (entity.name or "").strip().lower()]
            if key[1] and key not in kept_entities:
                kept_entities.append(key)
        if not kept_entities:
            logger.info(
                "Skipping graph reconcile for document %s: extraction emitted "
                "no entities",
                document_id,
            )
            return 0, 0
        kept_relationships = [
            [rel.source_entity_id, rel.target_entity_id, rel.relationship_type.value]
            for rel in relationships
        ]
        rel_query, node_query, params = _document_graph_queries(
            document_id,
            organization_id,
            extractor=extractor,
            kept_entities=kept_entities,
            kept_relationships=kept_relationships,
        )
        deleted_relationships, deleted_nodes = self._run_document_graph_queries(
            rel_query, node_query, params
        )
        logger.info(
            "Reconciled document %s graph (org=%s, extractor=%s): removed %d "
            "stale relationships and %d orphaned entities",
            document_id,
            organization_id,
            extractor.value,
            deleted_relationships,
            deleted_nodes,
        )
        return deleted_relationships, deleted_nodes

    def _run_document_graph_queries(
        self, rel_query: str, node_query: str, params: Dict[str, Any]
    ) -> Tuple[int, int]:
        with self.get_session() as session:
            # One explicit transaction: step 2's orphan check must observe
            # step 1's deletions, and a failure between steps must not strand
            # a half-cleaned graph (the Transaction context manager commits on
            # clean exit, rolls back on error).
            with session.begin_transaction() as tx:
                rel_record = tx.run(rel_query, params).single()
                deleted_relationships = rel_record["deleted_count"] if rel_record else 0
                node_record = tx.run(node_query, params).single()
                deleted_nodes = node_record["deleted_count"] if node_record else 0
        return deleted_relationships, deleted_nodes

    def search_entities(
        self,
        query: str,
        entity_types: Optional[List[EntityType]] = None,
        limit: int = 50,
        source_document_ids: Optional[List[str]] = None,
        organization_id: Optional[str] = None,
        require_source_document: bool = False,
        offset: int = 0,
        document_scope: bool = False,
    ) -> List[EntityResponse]:
        """Search for entities by name or properties, optionally scoped to organization documents

        ``require_source_document`` keeps only entities that carry a
        ``source_document_id``, applied in the query so ``limit`` counts only
        those (callers that map entities to documents need it). ``offset``
        skips that many matches (GOO-497); ``e.id`` breaks ordering ties so
        pages are stable.
        """
        try:
            with self.get_session() as session:
                query_str = (query or "").strip()
                params: Dict[str, Any] = {"limit": limit, "offset": offset}
                filters = _entity_search_filters(
                    source_document_ids,
                    organization_id,
                    entity_types,
                    require_source_document,
                    params,
                    document_scope,
                )

                result = None
                if query_str:
                    # Use the fulltext index instead of an unindexed `CONTAINS`
                    # full label scan. Escape Lucene specials and prefix-match
                    # for substring-like recall. Falls back to CONTAINS on error.
                    lucene = _to_lucene_prefix(query_str)
                    ft_where = (" WHERE " + " AND ".join(filters)) if filters else ""
                    ft_query = f"""
                    CALL db.index.fulltext.queryNodes('entity_fulltext_idx', $lucene)
                    YIELD node AS e, score
                    {ft_where}
                    RETURN e
                    ORDER BY score DESC, e.id
                    SKIP $offset
                    LIMIT $limit
                    """
                    try:
                        result = list(
                            session.run(ft_query, {**params, "lucene": lucene})
                        )
                    except Exception as ft_err:
                        logger.warning(
                            "Fulltext search failed, falling back to CONTAINS: %s",
                            ft_err,
                        )
                        result = None

                if result is None:
                    # Empty query (list mode) or fulltext fallback.
                    conditions = list(filters)
                    if query_str:
                        conditions.insert(0, "e.name CONTAINS $query")
                        params["query"] = query_str
                    where_clause = (
                        (" WHERE " + " AND ".join(conditions)) if conditions else ""
                    )
                    search_query = f"""
                    MATCH (e:Entity)
                    {where_clause}
                    RETURN e
                    ORDER BY e.confidence_score DESC, e.id
                    SKIP $offset
                    LIMIT $limit
                    """
                    result = session.run(search_query, params)

                entities = []

                for node in result:
                    e = node["e"]
                    entities.append(
                        EntityResponse(
                            id=e["id"],
                            name=e["name"],
                            entity_type=_safe_entity_type(e["type"]),
                            confidence_score=e["confidence_score"],
                            extraction_method=_safe_extraction_method(
                                e["extraction_method"]
                            ),
                            position=e.get("position"),
                            context=e.get("context"),
                            metadata=_parse_metadata(e.get("metadata", "{}")),
                            source_document_id=e.get("source_document_id"),
                            created_at=_convert_datetime(e["created_at"]),
                            updated_at=(
                                _convert_datetime(e["updated_at"])
                                if e.get("updated_at")
                                else None
                            ),
                        )
                    )

                return entities
        except Exception as e:
            # Re-raise like get_all_entities: an outage is not an empty graph.
            logger.error(f"Error searching entities: {e}")
            raise

    def count_search_entities(
        self,
        query: str,
        entity_types: Optional[List[EntityType]] = None,
        source_document_ids: Optional[List[str]] = None,
        organization_id: Optional[str] = None,
        require_source_document: bool = False,
        document_scope: bool = False,
    ) -> int:
        """Count every match ``search_entities`` would page over (GOO-497).

        Same scope, filters and fulltext-then-CONTAINS fallback, without
        SKIP/LIMIT. Raises on driver / breaker failure.
        """
        try:
            with self.get_session() as session:
                query_str = (query or "").strip()
                params: Dict[str, Any] = {}
                filters = _entity_search_filters(
                    source_document_ids,
                    organization_id,
                    entity_types,
                    require_source_document,
                    params,
                    document_scope,
                )
                if query_str:
                    ft_where = (" WHERE " + " AND ".join(filters)) if filters else ""
                    ft_query = f"""
                    CALL db.index.fulltext.queryNodes('entity_fulltext_idx', $lucene)
                    YIELD node AS e, score
                    {ft_where}
                    RETURN count(e) AS total
                    """
                    try:
                        rows = list(
                            session.run(
                                ft_query,
                                {**params, "lucene": _to_lucene_prefix(query_str)},
                            )
                        )
                        return int(rows[0]["total"]) if rows else 0
                    except Exception as ft_err:
                        logger.warning(
                            "Fulltext count failed, falling back to CONTAINS: %s",
                            ft_err,
                        )

                conditions = list(filters)
                if query_str:
                    conditions.insert(0, "e.name CONTAINS $query")
                    params["query"] = query_str
                where_clause = (
                    (" WHERE " + " AND ".join(conditions)) if conditions else ""
                )
                rows = list(
                    session.run(
                        f"MATCH (e:Entity){where_clause} RETURN count(e) AS total",
                        params,
                    )
                )
                return int(rows[0]["total"]) if rows else 0
        except Exception as e:
            logger.error(f"Error counting entity search matches: {e}")
            raise

    def get_all_entities(
        self,
        limit: int = 100,
        offset: int = 0,
        entity_types: Optional[List[EntityType]] = None,
        source_document_ids: Optional[List[str]] = None,
        connected_only: bool = False,
        organization_id: Optional[str] = None,
        document_scope: bool = False,
    ) -> List[EntityResponse]:
        """Get all entities with pagination and optional filtering"""
        try:
            with self.get_session() as session:
                # Build query conditions
                conditions = []
                params = {"limit": limit, "offset": offset}

                if entity_types:
                    # Filter by entity type property
                    type_values = [t.value for t in entity_types]
                    conditions.append("e.type IN $entity_types")
                    params["entity_types"] = type_values

                scope = _entity_scope_predicate(
                    "e", source_document_ids, organization_id, params, document_scope
                )
                if scope:
                    conditions.append(scope)

                where_clause = "WHERE " + " AND ".join(conditions) if conditions else ""

                # When connected_only, only return entities involved in relationships
                if connected_only:
                    match_clause = "MATCH (e:Entity)-[:RELATED_TO]-()"
                    return_distinct = "RETURN DISTINCT e"
                else:
                    match_clause = "MATCH (e:Entity)"
                    return_distinct = "RETURN e"

                query = f"""
                {match_clause}
                {where_clause}
                {return_distinct}
                ORDER BY e.created_at DESC, e.id
                SKIP $offset
                LIMIT $limit
                """

                result = session.run(query, params)
                entities = []

                for node in result:
                    e = node["e"]
                    # Handle legacy nodes that might not have all properties
                    labels = e.labels if hasattr(e, "labels") else []
                    entity_type = EntityType.PERSON  # Default

                    # Determine entity type from labels or properties
                    if "type" in e:
                        entity_type = _safe_entity_type(e["type"])
                    elif labels:
                        # Map label to entity type
                        label_map = {
                            "Person": EntityType.PERSON,
                            "Organization": EntityType.ORGANIZATION,
                            "Location": EntityType.LOCATION,
                            "Concept": EntityType.CONCEPT,
                            "Event": EntityType.EVENT,
                            "Product": EntityType.PRODUCT,
                            "Date": EntityType.DATE,
                            "Technology": EntityType.TECHNOLOGY,
                            "Document": EntityType.DOCUMENT,
                        }
                        for label in labels:
                            if label in label_map:
                                entity_type = label_map[label]
                                break

                    entities.append(
                        EntityResponse(
                            id=e.get("id", str(uuid.uuid4())),
                            name=e.get("name", "Unknown"),
                            entity_type=entity_type,
                            confidence_score=e.get("confidence_score", 0.8),
                            extraction_method=_safe_extraction_method(
                                e.get("extraction_method")
                            ),
                            position=e.get("position"),
                            context=e.get("context"),
                            metadata=_parse_metadata(e.get("metadata", "{}")),
                            source_document_id=e.get("source_document_id"),
                            created_at=_convert_datetime(
                                e.get("created_at", datetime.utcnow())
                            ),
                            updated_at=(
                                _convert_datetime(e["updated_at"])
                                if e.get("updated_at")
                                else None
                            ),
                        )
                    )

                return entities
        except Exception as e:
            logger.error(f"Error getting all entities: {e}")
            raise  # Re-raise to see actual error, don't silently return empty

    def count_entities(
        self,
        entity_types: Optional[List[EntityType]] = None,
        source_document_ids: Optional[List[str]] = None,
        connected_only: bool = False,
        organization_id: Optional[str] = None,
        document_scope: bool = False,
    ) -> int:
        """Count total entities with optional filtering"""
        try:
            with self.get_session() as session:
                conditions = []
                params: Dict[str, Any] = {}

                if entity_types:
                    type_values = [t.value for t in entity_types]
                    conditions.append("e.type IN $entity_types")
                    params["entity_types"] = type_values

                scope = _entity_scope_predicate(
                    "e", source_document_ids, organization_id, params, document_scope
                )
                if scope:
                    conditions.append(scope)

                where_clause = "WHERE " + " AND ".join(conditions) if conditions else ""

                if connected_only:
                    match_clause = "MATCH (e:Entity)-[:RELATED_TO]-()"
                    count_expr = "count(DISTINCT e)"
                else:
                    match_clause = "MATCH (e:Entity)"
                    count_expr = "count(e)"

                query = f"""
                {match_clause}
                {where_clause}
                RETURN {count_expr} as total
                """

                result = session.run(query, params)
                record = result.single()
                return record["total"] if record else 0
        except Exception as e:
            logger.error(f"Error counting entities: {e}")
            raise

    def get_all_relationships(
        self,
        limit: int = 500,
        offset: int = 0,
        relationship_types: Optional[List[RelationshipType]] = None,
        source_document_ids: Optional[List[str]] = None,
        organization_id: Optional[str] = None,
        document_scope: bool = False,
    ) -> List[RelationshipResponse]:
        """Get all relationships with pagination, scoped to the caller's tenant.

        With neither organization_id nor source_document_ids this returns
        ``[]`` without querying (D2): an unscoped listing spans every tenant.
        """
        if not _has_tenant_scope(source_document_ids, organization_id):
            _log_unscoped_fail_closed("get_all_relationships")
            return []
        if document_scope and (organization_id is None or source_document_ids is None):
            _log_unscoped_fail_closed("get_all_relationships(document_scope)")
            return []
        # Cap limit to prevent OOM on large graphs
        limit = min(limit, 200)
        try:
            with self.get_session() as session:
                conditions = []
                params = {"limit": limit, "offset": offset}

                if relationship_types:
                    type_values = [t.value for t in relationship_types]
                    conditions.append("r.type IN $relationship_types")
                    params["relationship_types"] = type_values

                if document_scope:
                    # The edge must belong to the requested project document.
                    # Both endpoints must also be in this org; a NULL-org legacy
                    # endpoint is allowed only if it belongs to one of its docs.
                    conditions.append("r.source_document_id IN $source_document_ids")
                    conditions.append(
                        "(r.organization_id = $organization_id"
                        " OR r.organization_id IS NULL)"
                    )
                    conditions.append(
                        _entity_scope_predicate(
                            "source",
                            source_document_ids,
                            organization_id,
                            params,
                            document_scope=True,
                        )
                    )
                    conditions.append(
                        _entity_scope_predicate(
                            "target",
                            source_document_ids,
                            organization_id,
                            params,
                            document_scope=True,
                        )
                    )
                    params["source_document_ids"] = source_document_ids
                    params["organization_id"] = organization_id
                elif organization_id is not None:
                    # Scope by ENDPOINT org (not edge org) so legacy edges that
                    # predate edge-org stamping but connect correctly-stamped
                    # entities still surface for the owning tenant.
                    conditions.append(
                        "source.organization_id = $organization_id"
                        " AND target.organization_id = $organization_id"
                    )
                    params["organization_id"] = organization_id
                elif source_document_ids is not None:
                    # Use relationship-level source_document_id for filtering
                    # (more reliable than entity node property for scoping)
                    conditions.append("r.source_document_id IN $source_document_ids")
                    params["source_document_ids"] = source_document_ids

                where_clause = "WHERE " + " AND ".join(conditions) if conditions else ""

                query = f"""
                MATCH (source:Entity)-[r:RELATED_TO]->(target:Entity)
                {where_clause}
                RETURN r.id AS rid,
                       source.id AS source_id,
                       target.id AS target_id,
                       r.type AS rel_type,
                       r.strength AS strength,
                       r.confidence_score AS confidence,
                       r.source_document_id AS doc_id,
                       r.created_at AS created_at
                ORDER BY r.created_at DESC, rid
                SKIP $offset
                LIMIT $limit
                """

                result = session.run(query, params)
                relationships = []

                for record in result:
                    source_id = record["source_id"]
                    target_id = record["target_id"]

                    if not source_id or not target_id:
                        continue

                    relationships.append(
                        RelationshipResponse(
                            id=record["rid"] or str(uuid.uuid4()),
                            source_entity_id=source_id,
                            target_entity_id=target_id,
                            relationship_type=_safe_relationship_type(
                                record["rel_type"] or "RELATED_TO"
                            ),
                            strength=record["strength"] or 0.5,
                            confidence_score=record["confidence"] or 0.8,
                            context=None,
                            evidence=[],
                            metadata={},
                            source_document_id=record["doc_id"],
                            created_at=_convert_datetime(record["created_at"]),
                            updated_at=None,
                        )
                    )

                return relationships
        except Exception as e:
            logger.error(f"Error getting all relationships: {e}", exc_info=True)
            return []

    # Relationship Management
    def create_relationship(
        self,
        request: CreateRelationshipRequest,
        source_document_ids: Optional[List[str]] = None,
        *,
        extractor: GraphExtractor = GraphExtractor.UNKNOWN,
        editable_document_ids: Optional[List[str]] = None,
    ) -> RelationshipResponse:
        """Create a relationship between two entities in the caller's tenant.

        Requires ``request.organization_id`` or ``source_document_ids``. With
        neither it raises :class:`RelationshipScopeError` before any write (D2):
        an unscoped MERGE could bind entities from two different tenants.
        """
        if not request.organization_id and source_document_ids is None:
            _log_unscoped_fail_closed("create_relationship")
            raise RelationshipScopeError(
                "create_relationship refused: no organization_id or "
                "source_document_ids"
            )
        require_editable_graph_documents(
            [request.source_document_id], editable_document_ids
        )
        start_time = time.time()
        relationship_id = str(uuid.uuid4())

        try:
            with self.get_session() as session:
                # Scope BOTH endpoints to the caller's org so a relationship can
                # never bind a cross-tenant entity. Prefer the indexed
                # organization_id; fall back to the source_document_id IN-list
                # for callers that still pass doc ids.
                if request.organization_id:
                    tenant_filter = (
                        "\nWHERE source.organization_id = $organization_id"
                        " AND target.organization_id = $organization_id"
                    )
                else:
                    tenant_filter = (
                        "\nWHERE source.source_document_id IN $source_document_ids"
                        " AND target.source_document_id IN $source_document_ids"
                    )
                if editable_document_ids is not None:
                    tenant_filter += (
                        f" AND {_editable_entity_predicate('source')}"
                        f" AND {_editable_entity_predicate('target')}"
                    )
                # MERGE (not CREATE) so re-ingesting the SAME document does not
                # pile up duplicate RELATED_TO edges. The dedupe key is
                # (source, target, type, source_document_id): source_document_id
                # is part of the key so two DIFFERENT documents asserting the
                # same pair keep their own provenance edges (a doc-scoped read
                # filtering r.source_document_id still finds them) rather than
                # one overwriting the other. source_document_id is coalesced to
                # "" in params because Cypher cannot MERGE on a null key value.
                # LIMIT 1 keeps the read to one row; it does NOT consolidate any
                # legacy duplicate edges left by the old CREATE path (that is a
                # separate one-time data cleanup, out of scope here).
                query = f"""
                MATCH (source:Entity {{id: $source_entity_id}})
                MATCH (target:Entity {{id: $target_entity_id}}){tenant_filter}
                MERGE (source)-[r:RELATED_TO {{
                    type: $relationship_type,
                    source_document_id: $source_document_id
                }}]->(target)
                ON CREATE SET
                    r.id = $id,
                    r.strength = $strength,
                    r.confidence_score = $confidence_score,
                    r.context = $context,
                    r.evidence = $evidence,
                    r.metadata = $metadata,
                    r.organization_id = $organization_id,
                    r.extractors = [],
                    r.created_at = datetime(),
                    r.updated_at = datetime()
                ON MATCH SET
                    r.strength = $strength,
                    r.confidence_score = $confidence_score,
                    r.context = $context,
                    r.evidence = $evidence,
                    r.metadata = $metadata,
                    r.organization_id = coalesce(r.organization_id, $organization_id),
                    r.updated_at = datetime()
                {_append_relationship_extractor_clause(("source", "target"))}
                RETURN r, source, target
                LIMIT 1
                """

                # Serialize evidence and metadata to JSON strings (Neo4j only accepts primitives)
                evidence_str = (
                    json.dumps(request.evidence) if request.evidence else "[]"
                )
                metadata_str = (
                    json.dumps(request.metadata) if request.metadata else "{}"
                )

                params: Dict[str, Any] = {
                    "id": relationship_id,
                    "source_entity_id": request.source_entity_id,
                    "target_entity_id": request.target_entity_id,
                    "relationship_type": request.relationship_type.value,
                    "strength": request.strength,
                    "confidence_score": request.confidence_score,
                    "context": request.context,
                    "evidence": evidence_str,
                    "metadata": metadata_str,
                    # Coalesced to "" so it can serve as a MERGE key (Cypher
                    # rejects a null key value).
                    "source_document_id": request.source_document_id or "",
                    # Edge org (non-key property; null allowed for org-less edges).
                    "organization_id": request.organization_id,
                    "document_extractor": extractor.value,
                }
                if source_document_ids is not None:
                    params["source_document_ids"] = source_document_ids
                if editable_document_ids is not None:
                    params["editable_document_ids"] = editable_document_ids

                result = session.run(query, params)

                record = result.single()
                if not record:
                    raise RelationshipScopeError(
                        "create_relationship matched no in-scope endpoint pair"
                    )

                # On MATCH the existing edge keeps its original id, so read it
                # back from the result rather than returning the freshly minted
                # uuid (which is only applied ON CREATE).
                resolved_rel = record["r"]
                resolved_id = resolved_rel.get("id", relationship_id)

                processing_time = time.time() - start_time
                logger.info(
                    f"Upserted relationship: {request.source_entity_id} -> {request.target_entity_id} ({resolved_id}) in {processing_time:.3f}s"
                )

                return RelationshipResponse(
                    id=resolved_id,
                    source_entity_id=request.source_entity_id,
                    target_entity_id=request.target_entity_id,
                    relationship_type=request.relationship_type,
                    strength=request.strength,
                    confidence_score=request.confidence_score,
                    context=request.context,
                    evidence=request.evidence,
                    metadata=request.metadata,
                    source_document_id=request.source_document_id,
                    created_at=datetime.utcnow(),
                    updated_at=datetime.utcnow(),
                )
        except Exception as e:
            logger.error("Error creating relationship: %s", type(e).__name__)
            raise

    def get_relationships(
        self,
        entity_id: str,
        relationship_types: Optional[List[RelationshipType]] = None,
        source_document_ids: Optional[List[str]] = None,
        organization_id: Optional[str] = None,
        strict: bool = False,
    ) -> List[RelationshipResponse]:
        """Get all relationships for an entity, optionally scoped to organization documents

        Read errors are swallowed into ``[]`` by default. Pass ``strict=True``
        when an empty list would be acted on as "no relationships" (entity
        merge deletes the duplicate) so an outage raises instead.

        With neither organization_id nor source_document_ids no query runs
        (D2): it returns ``[]``, or raises :class:`RelationshipScopeError` when
        ``strict`` (an empty list there would read as "no edges").
        """
        if not _has_tenant_scope(source_document_ids, organization_id):
            _log_unscoped_fail_closed("get_relationships")
            if strict:
                raise RelationshipScopeError(
                    "get_relationships refused: no organization_id or "
                    "source_document_ids"
                )
            return []
        try:
            with self.get_session() as session:
                conditions = ["(source.id = $entity_id OR target.id = $entity_id)"]
                params: Dict[str, Any] = {"entity_id": entity_id}

                if organization_id is not None:
                    conditions.append("source.organization_id = $organization_id")
                    conditions.append("target.organization_id = $organization_id")
                    params["organization_id"] = organization_id
                elif source_document_ids is not None:
                    conditions.append(_entity_in_documents_predicate("source"))
                    conditions.append(_entity_in_documents_predicate("target"))
                    params["source_document_ids"] = source_document_ids

                if relationship_types:
                    type_values = [t.value for t in relationship_types]
                    # Filter by Neo4j label OR by the type property
                    type_condition = " OR ".join(
                        [f"type(r) = '{t}' OR r.type = '{t}'" for t in type_values]
                    )
                    conditions.append(f"({type_condition})")

                where_clause = " AND ".join(conditions)

                query = f"""
                MATCH (source:Entity)-[r]-(target:Entity)
                WHERE {where_clause}
                RETURN r, type(r) AS rel_label,
                       source.id AS source_id, target.id AS target_id
                """

                result = session.run(query, params)
                relationships = []

                for record in result:
                    r = record["r"]
                    rel_label = record["rel_label"]

                    # Determine relationship type: prefer r.type property,
                    # fall back to the Neo4j relationship label
                    raw_type = r.get("type") or rel_label
                    try:
                        rel_type = RelationshipType(raw_type)
                    except ValueError:
                        rel_type = RelationshipType.RELATED_TO

                    relationships.append(
                        RelationshipResponse(
                            id=r.get(
                                "id",
                                f"{record['source_id']}-{rel_label}-{record['target_id']}",
                            ),
                            source_entity_id=record["source_id"],
                            target_entity_id=record["target_id"],
                            relationship_type=rel_type,
                            strength=r.get("strength", r.get("confidence", 0.5)),
                            confidence_score=r.get(
                                "confidence_score", r.get("confidence", 0.5)
                            ),
                            context=r.get("context"),
                            evidence=_parse_evidence(r.get("evidence", [])),
                            metadata=_parse_metadata(r.get("metadata", "{}")),
                            source_document_id=r.get("source_document_id"),
                            created_at=_convert_datetime(r.get("created_at")),
                            updated_at=(
                                _convert_datetime(r.get("updated_at"))
                                if r.get("updated_at") is not None
                                else None
                            ),
                        )
                    )

                return relationships
        except Exception as e:
            logger.error(f"Error retrieving relationships for {entity_id}: {e}")
            if strict:
                raise
            return []

    @staticmethod
    def _to_native_dt(value):
        """Convert a neo4j.time.DateTime to a native datetime (pydantic rejects
        the neo4j type). Pass through None / already-native values."""
        return value.to_native() if hasattr(value, "to_native") else value

    def _record_to_relationship(self, record) -> "RelationshipResponse":
        """Build a RelationshipResponse from a (r, rel_label, source_id, target_id) row."""
        r = record["r"]
        rel_label = record["rel_label"]
        raw_type = r.get("type") or rel_label
        try:
            rel_type = RelationshipType(raw_type)
        except ValueError:
            rel_type = RelationshipType.RELATED_TO
        return RelationshipResponse(
            id=r.get("id", f"{record['source_id']}-{rel_label}-{record['target_id']}"),
            source_entity_id=record["source_id"],
            target_entity_id=record["target_id"],
            relationship_type=rel_type,
            strength=r.get("strength", r.get("confidence", 0.5)),
            confidence_score=r.get("confidence_score", r.get("confidence", 0.5)),
            context=r.get("context"),
            evidence=_parse_evidence(r.get("evidence", [])),
            metadata=_parse_metadata(r.get("metadata", "{}")),
            source_document_id=r.get("source_document_id"),
            created_at=self._to_native_dt(r.get("created_at")) or datetime.utcnow(),
            updated_at=self._to_native_dt(r.get("updated_at")),
        )

    def get_relationships_among(
        self,
        entity_ids: List[str],
        source_document_ids: Optional[List[str]] = None,
        organization_id: Optional[str] = None,
    ) -> List[RelationshipResponse]:
        """Return every relationship whose BOTH endpoints are in entity_ids — in a
        SINGLE query. Replaces the per-entity get_relationships loop + Python
        filter (N+1) used by visualization/search endpoints. Returns ``[]``
        without querying when no tenant scope is given (D2)."""
        if not entity_ids:
            return []
        if not _has_tenant_scope(source_document_ids, organization_id):
            _log_unscoped_fail_closed("get_relationships_among")
            return []
        try:
            with self.get_session() as session:
                conditions = ["source.id IN $entity_ids", "target.id IN $entity_ids"]
                params: Dict[str, Any] = {"entity_ids": list(entity_ids)}
                if organization_id is not None:
                    conditions.append("source.organization_id = $organization_id")
                    conditions.append("target.organization_id = $organization_id")
                    params["organization_id"] = organization_id
                elif source_document_ids is not None:
                    conditions.append(_entity_in_documents_predicate("source"))
                    conditions.append(_entity_in_documents_predicate("target"))
                    params["source_document_ids"] = source_document_ids
                where_clause = " AND ".join(conditions)
                query = f"""
                MATCH (source:Entity)-[r]-(target:Entity)
                WHERE {where_clause}
                RETURN DISTINCT r, type(r) AS rel_label,
                       source.id AS source_id, target.id AS target_id
                """
                return [
                    self._record_to_relationship(rec)
                    for rec in session.run(query, params)
                ]
        except Exception as e:
            logger.error(f"Error retrieving relationships among entities: {e}")
            return []

    def get_relationships_for_entities(
        self,
        entity_ids: List[str],
        source_document_ids: Optional[List[str]] = None,
        organization_id: Optional[str] = None,
    ) -> List[RelationshipResponse]:
        """Return every relationship INCIDENT to any entity in entity_ids (either
        endpoint), in a SINGLE query — replaces the per-entity get_relationships
        loop (N+1) in search_graph. Unlike get_relationships_among, the other
        endpoint may be outside the set. Returns ``[]`` without querying when no
        tenant scope is given (D2)."""
        if not entity_ids:
            return []
        if not _has_tenant_scope(source_document_ids, organization_id):
            _log_unscoped_fail_closed("get_relationships_for_entities")
            return []
        try:
            with self.get_session() as session:
                conditions = ["(source.id IN $entity_ids OR target.id IN $entity_ids)"]
                params: Dict[str, Any] = {"entity_ids": list(entity_ids)}
                if organization_id is not None:
                    conditions.append("source.organization_id = $organization_id")
                    conditions.append("target.organization_id = $organization_id")
                    params["organization_id"] = organization_id
                elif source_document_ids is not None:
                    conditions.append(_entity_in_documents_predicate("source"))
                    conditions.append(_entity_in_documents_predicate("target"))
                    params["source_document_ids"] = source_document_ids
                where_clause = " AND ".join(conditions)
                query = f"""
                MATCH (source:Entity)-[r]-(target:Entity)
                WHERE {where_clause}
                RETURN DISTINCT r, type(r) AS rel_label,
                       source.id AS source_id, target.id AS target_id
                """
                return [
                    self._record_to_relationship(rec)
                    for rec in session.run(query, params)
                ]
        except Exception as e:
            logger.error(f"Error retrieving relationships for entities: {e}")
            return []

    def get_relationship(
        self,
        relationship_id: str,
        source_document_ids: Optional[List[str]] = None,
        organization_id: Optional[str] = None,
    ) -> Optional[RelationshipResponse]:
        """Get a single relationship by ID, optionally scoped to organization documents"""
        try:
            with self.get_session() as session:
                params: Dict[str, Any] = {"relationship_id": relationship_id}
                scope_frag, scope_params = _two_endpoint_scope(
                    "source", "target", source_document_ids, organization_id
                )
                params.update(scope_params)
                where = (
                    f"\n                    WHERE true{scope_frag}"
                    if scope_frag
                    else ""
                )
                query = f"""
                    MATCH (source:Entity)-[r:RELATED_TO {{id: $relationship_id}}]->(target:Entity){where}
                    RETURN r, source.id AS source_id, target.id AS target_id
                    """

                result = session.run(query, params)
                record = result.single()

                if not record:
                    return None

                r = record["r"]
                return RelationshipResponse(
                    id=r["id"],
                    source_entity_id=record["source_id"],
                    target_entity_id=record["target_id"],
                    relationship_type=RelationshipType(r["type"]),
                    strength=r["strength"],
                    confidence_score=r["confidence_score"],
                    context=r.get("context"),
                    evidence=_parse_evidence(r.get("evidence", [])),
                    metadata=_parse_metadata(r.get("metadata", "{}")),
                    source_document_id=r.get("source_document_id"),
                    created_at=_convert_datetime(r.get("created_at")),
                    updated_at=(
                        _convert_datetime(r.get("updated_at"))
                        if r.get("updated_at") is not None
                        else None
                    ),
                )
        except Exception as e:
            logger.error(f"Error retrieving relationship {relationship_id}: {e}")
            return None

    def delete_relationship(
        self,
        relationship_id: str,
        source_document_ids: Optional[List[str]] = None,
        organization_id: Optional[str] = None,
        editable_document_ids: Optional[List[str]] = None,
    ) -> bool:
        """Delete a relationship by ID, scoped to the caller's tenant.

        organization_id is the preferred scope (indexed, org-wide);
        source_document_ids remains for legacy project-scoped callers.
        Read and delete now honor the same partition so a relationship
        listed inside an org can always be deleted by it (#R5-M7).
        """
        try:
            with self.get_session() as session:
                params: Dict[str, Any] = {"relationship_id": relationship_id}
                tenant_filter, scope_params = _two_endpoint_scope(
                    "source", "target", source_document_ids, organization_id
                )
                params.update(scope_params)
                if editable_document_ids is not None:
                    params["editable_document_ids"] = editable_document_ids
                    tenant_filter += (
                        "\n  AND r.source_document_id IN $editable_document_ids"
                        f"\n  AND {_editable_entity_predicate('source')}"
                        f"\n  AND {_editable_entity_predicate('target')}"
                    )
                query = f"""
                MATCH (source:Entity)-[r:RELATED_TO {{id: $relationship_id}}]-(target:Entity)
                WHERE 1=1{tenant_filter}
                DELETE r
                RETURN count(r) as deleted_count
                """

                result = session.run(query, params)
                deleted_count = result.single()["deleted_count"]

                if deleted_count > 0:
                    logger.info(f"Deleted relationship {relationship_id}")
                    return True
                else:
                    logger.warning(
                        f"Relationship {relationship_id} not found for deletion"
                    )
                    return False
        except Exception as e:
            # Re-raise: returning False here made a Neo4j failure look like a
            # confirmed miss, which the route reports as 404.
            logger.error(f"Error deleting relationship {relationship_id}: {e}")
            raise

    # Graph Search and Traversal
    def find_related_entities(
        self,
        entity_id: str,
        max_depth: int = 2,
        min_strength: float = 0.1,
        limit: int = 50,
        source_document_ids: Optional[List[str]] = None,
        organization_id: Optional[str] = None,
    ) -> List[EntityResponse]:
        """Find entities related to a given entity, optionally scoped to organization documents"""
        try:
            with self.get_session() as session:
                tenant_filter, scope_params = _two_endpoint_scope(
                    "start", "related", source_document_ids, organization_id
                )
                # Type the traversal to :RELATED_TO and clamp depth: an untyped
                # `[r*1..N]` follows ANY relationship type and an unbounded N
                # explodes into combinatorial fanout on hub nodes. LIMIT alone
                # (applied after expansion) does not bound the work.
                safe_depth = max(1, min(int(max_depth), 5))
                path_node_predicate = (
                    _entity_scope_predicate(
                        "n", source_document_ids, organization_id, scope_params
                    )
                    if _has_tenant_scope(source_document_ids, organization_id)
                    else ""
                )
                node_scope = (
                    "\n                  AND all(n IN nodes(path) "
                    f"WHERE {path_node_predicate})"
                    if path_node_predicate
                    else ""
                )
                query = f"""
                MATCH (start:Entity {{id: $entity_id}})
                MATCH path = (start)-[r:RELATED_TO*1..{safe_depth}]-(related:Entity)
                WHERE related.id <> $entity_id
                  AND all(rel in r WHERE coalesce(rel.strength, 1.0) >= $min_strength){tenant_filter}{node_scope}
                RETURN DISTINCT related
                ORDER BY related.id
                LIMIT $limit
                """

                params: Dict[str, Any] = {
                    "entity_id": entity_id,
                    "min_strength": min_strength,
                    "limit": limit,
                    **scope_params,
                }

                result = session.run(query, params)

                entities = []
                for node in result:
                    e = node["related"]
                    if e["id"] != entity_id:  # Exclude the start entity
                        entities.append(
                            EntityResponse(
                                id=e["id"],
                                name=e["name"],
                                entity_type=_safe_entity_type(e["type"]),
                                confidence_score=e["confidence_score"],
                                extraction_method=_safe_extraction_method(
                                    e["extraction_method"]
                                ),
                                position=e.get("position"),
                                context=e.get("context"),
                                metadata=_parse_metadata(e.get("metadata", "{}")),
                                source_document_id=e.get("source_document_id"),
                                created_at=_convert_datetime(e["created_at"]),
                                updated_at=(
                                    _convert_datetime(e["updated_at"])
                                    if e.get("updated_at")
                                    else None
                                ),
                            )
                        )

                return entities
        except Exception as e:
            logger.error(f"Error finding related entities for {entity_id}: {e}")
            raise

    def get_neighborhood(
        self,
        entity_id: str,
        max_depth: int = 2,
        min_strength: float = 0.1,
        limit: int = 50,
        source_document_ids: Optional[List[str]] = None,
        organization_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Get neighborhood entities and relationships in a single query.

        Returns both entities and the relationships connecting them,
        including paths through intermediate non-Entity nodes.
        """
        try:
            with self.get_session() as session:
                tenant_filter, scope_params = _two_endpoint_scope(
                    "start", "related", source_document_ids, organization_id
                )
                # Type the traversal + clamp depth (untyped `[*1..N]` followed
                # ANY relationship and unbounded N caused combinatorial fanout
                # on hub nodes).
                safe_depth = max(1, min(int(max_depth), 5))
                # Apply the endpoint guard to every intermediate node too.
                # A foreign-org stamp cannot be bypassed with a document ID.
                path_node_predicate = (
                    _entity_scope_predicate(
                        "n", source_document_ids, organization_id, scope_params
                    )
                    if _has_tenant_scope(source_document_ids, organization_id)
                    else ""
                )
                node_scope = (
                    "\n              AND all(n IN nodes(path) "
                    f"WHERE {path_node_predicate})"
                    if path_node_predicate
                    else ""
                )
                query = f"""
                MATCH (start:Entity {{id: $entity_id}})
                MATCH path = (start)-[:RELATED_TO*1..{safe_depth}]-(related:Entity)
                WHERE related.id <> $entity_id
                  AND all(rel in relationships(path)
                      WHERE coalesce(rel.strength, rel.confidence, 1.0) >= $min_strength){tenant_filter}{node_scope}
                WITH DISTINCT related, path, length(path) AS hops
                ORDER BY hops
                WITH related,
                     collect(path)[0] AS shortest_path
                WITH related,
                     shortest_path,
                     [rel in relationships(shortest_path) |
                       {{label: coalesce(rel.type, type(rel)),
                         source_entity_id: startNode(rel).id,
                         target_entity_id: endNode(rel).id,
                         strength: coalesce(rel.strength, rel.confidence, 1.0),
                         confidence: coalesce(rel.confidence_score, rel.confidence, 0.5)}}
                     ] AS path_rels,
                     [n in nodes(shortest_path) | n.id] AS path_node_ids
                RETURN related, path_rels, path_node_ids
                ORDER BY length(shortest_path), related.id
                LIMIT $limit
                """

                params: Dict[str, Any] = {
                    "entity_id": entity_id,
                    "min_strength": min_strength,
                    "limit": limit,
                    **scope_params,
                }

                result = session.run(query, params)

                entities = []
                edges = []
                seen_edge_keys = set()
                seen_entity_ids = {entity_id}
                intermediate_ids: set = set()

                def _node_to_entity(n) -> EntityResponse:
                    return EntityResponse(
                        id=n["id"],
                        name=n["name"],
                        entity_type=_safe_entity_type(n["type"]),
                        confidence_score=n.get(
                            "confidence_score", n.get("confidence", 0.5)
                        ),
                        extraction_method=_safe_extraction_method(
                            n.get("extraction_method", "unknown")
                        ),
                        position=n.get("position"),
                        context=n.get("context"),
                        metadata=_parse_metadata(n.get("metadata", "{}")),
                        source_document_id=n.get("source_document_id"),
                        created_at=_convert_datetime(n.get("created_at")),
                        updated_at=(
                            _convert_datetime(n["updated_at"])
                            if n.get("updated_at")
                            else None
                        ),
                    )

                for record in result:
                    e = record["related"]
                    path_rels = record["path_rels"]
                    path_node_ids = record["path_node_ids"]

                    if e["id"] not in seen_entity_ids:
                        seen_entity_ids.add(e["id"])
                        entities.append(_node_to_entity(e))

                    # Intermediate nodes on the path (between start and related)
                    # — previously dropped. Collect to fetch + include.
                    for nid in path_node_ids[1:-1]:
                        if nid not in seen_entity_ids:
                            intermediate_ids.add(nid)

                    # Emit the REAL per-hop edges (was a single synthetic
                    # start->related edge with product strength + first-hop type).
                    for rel in path_rels:
                        src = rel["source_entity_id"]
                        tgt = rel["target_entity_id"]
                        label = rel.get("label") or "RELATED_TO"
                        ek = (src, tgt, label)
                        if ek in seen_edge_keys:
                            continue
                        seen_edge_keys.add(ek)
                        try:
                            rel_type = RelationshipType(label)
                        except ValueError:
                            rel_type = RelationshipType.RELATED_TO
                        edges.append(
                            RelationshipResponse(
                                id=f"{src}-{label}-{tgt}",
                                source_entity_id=src,
                                target_entity_id=tgt,
                                relationship_type=rel_type,
                                strength=round(rel.get("strength", 1.0), 3),
                                confidence_score=round(rel.get("confidence", 0.5), 3),
                                context=None,
                                evidence=[],
                                metadata={},
                                source_document_id=None,
                                created_at=datetime.utcnow(),
                                updated_at=None,
                            )
                        )

                # Fetch the intermediate nodes' details in ONE batched query.
                missing = [
                    nid for nid in intermediate_ids if nid not in seen_entity_ids
                ]
                if missing:
                    refetch_scope = (
                        f" AND {path_node_predicate}" if path_node_predicate else ""
                    )
                    for row in session.run(
                        "MATCH (n:Entity) WHERE n.id IN $ids"
                        f"{refetch_scope} RETURN n",
                        {"ids": missing, **scope_params},
                    ):
                        entities.append(_node_to_entity(row["n"]))

                return {"entities": entities, "relationships": edges}
        except Exception as e:
            logger.error(f"Error getting neighborhood for {entity_id}: {e}")
            raise

    def find_paths(
        self,
        source_id: str,
        target_id: str,
        max_depth: int = 3,
        min_strength: float = 0.1,
        source_document_ids: Optional[List[str]] = None,
        organization_id: Optional[str] = None,
    ) -> List[GraphPath]:
        """Find paths between two entities, optionally scoped to organization documents"""
        try:
            with self.get_session() as session:
                tenant_filter, scope_params = _two_endpoint_scope(
                    "start", "end", source_document_ids, organization_id
                )
                # Type the traversal to :RELATED_TO and clamp depth: an untyped
                # `[*1..N]` follows ANY relationship type and an unbounded N
                # explodes into combinatorial fanout on hub nodes (matches the
                # find_related_entities / get_neighborhood hardening).
                safe_depth = max(1, min(int(max_depth), 5))
                path_node_predicate = (
                    _entity_scope_predicate(
                        "n", source_document_ids, organization_id, scope_params
                    )
                    if _has_tenant_scope(source_document_ids, organization_id)
                    else ""
                )
                node_scope = (
                    "\n              AND all(n IN nodes(path) "
                    f"WHERE {path_node_predicate})"
                    if path_node_predicate
                    else ""
                )
                query = f"""
                MATCH path = (start:Entity {{id: $source_id}})-[:RELATED_TO*1..{safe_depth}]-(end:Entity {{id: $target_id}})
                WHERE all(rel in relationships(path) WHERE coalesce(rel.strength, 1.0) >= $min_strength){tenant_filter}{node_scope}
                RETURN path, length(path) as path_length
                ORDER BY path_length, reduce(strength = 1.0, rel in relationships(path) | strength * coalesce(rel.strength, 1.0)) DESC
                LIMIT 10
                """

                params: Dict[str, Any] = {
                    "source_id": source_id,
                    "target_id": target_id,
                    "min_strength": min_strength,
                    **scope_params,
                }

                result = session.run(query, params)

                paths = []
                for record in result:
                    path_obj = record["path"]
                    path_length = record["path_length"]

                    # Extract entities and relationships from path
                    entities = []
                    relationships = []
                    total_strength = 1.0

                    for node in path_obj.nodes:
                        e = node
                        entities.append(
                            EntityResponse(
                                id=e["id"],
                                name=e["name"],
                                entity_type=_safe_entity_type(e["type"]),
                                confidence_score=e["confidence_score"],
                                extraction_method=_safe_extraction_method(
                                    e["extraction_method"]
                                ),
                                position=e.get("position"),
                                context=e.get("context"),
                                metadata=_parse_metadata(e.get("metadata", "{}")),
                                source_document_id=e.get("source_document_id"),
                                created_at=_convert_datetime(e["created_at"]),
                                updated_at=(
                                    _convert_datetime(e["updated_at"])
                                    if e.get("updated_at")
                                    else None
                                ),
                            )
                        )

                    for rel in path_obj.relationships:
                        r = rel
                        # source/target are the graph ENDPOINTS, not stored
                        # properties — reading r["source_entity_id"] KeyError'd
                        # and the whole path was swallowed (returned []). Read
                        # the endpoint node ids; .get() the rest with defaults.
                        strength = r.get("strength", r.get("confidence", 0.5))
                        total_strength *= strength
                        relationships.append(
                            RelationshipResponse(
                                id=r.get(
                                    "id", f"{rel.start_node['id']}-{rel.end_node['id']}"
                                ),
                                source_entity_id=rel.start_node["id"],
                                target_entity_id=rel.end_node["id"],
                                relationship_type=_safe_relationship_type(
                                    r.get("type")
                                ),
                                strength=strength,
                                confidence_score=r.get("confidence_score", strength),
                                context=r.get("context"),
                                evidence=_parse_evidence(r.get("evidence", [])),
                                metadata=_parse_metadata(r.get("metadata", "{}")),
                                source_document_id=r.get("source_document_id"),
                                created_at=_convert_datetime(r.get("created_at")),
                                updated_at=(
                                    _convert_datetime(r["updated_at"])
                                    if r.get("updated_at")
                                    else None
                                ),
                            )
                        )

                    paths.append(
                        GraphPath(
                            entities=entities,
                            relationships=relationships,
                            total_strength=total_strength,
                            path_length=path_length,
                            # guard min() on a zero-length (no-relationship) path
                            confidence_score=min(
                                (rel.confidence_score for rel in relationships),
                                default=1.0,
                            ),
                        )
                    )

                return paths
        except Exception as e:
            logger.error(
                f"Error finding paths between {source_id} and {target_id}: {e}"
            )
            return []

    # Batch Operations
    def create_entities_batch(
        self,
        request: BatchEntityRequest,
        source_document_ids: Optional[List[str]] = None,
        *,
        extractor: GraphExtractor = GraphExtractor.UNKNOWN,
        editable_document_ids: Optional[List[str]] = None,
    ) -> BatchEntityResponse:
        """Create multiple entities and relationships in a batch.

        ``extractor`` is recorded on every document link and edge written (see
        :class:`GraphExtractor`); full re-extractions pass theirs so
        ``reconcile_document_graph`` can later scope to it.
        """
        start_time = time.time()
        response = BatchEntityResponse()
        if editable_document_ids is not None and (
            request.entities or request.relationships
        ):
            require_editable_graph_documents(
                [
                    item.source_document_id
                    for item in (*request.entities, *request.relationships)
                ],
                editable_document_ids,
            )

        try:
            with self.get_session() as session:
                with session.begin_transaction() as tx:
                    # Create entities in ONE UNWIND batch (single round-trip for
                    # all entities); fall back to per-entity on any error.
                    batched = self._batch_merge_entities(
                        tx, request.entities, extractor, editable_document_ids
                    )
                    if batched is not None:
                        response.created_entities.extend(batched)
                    else:
                        for entity_req in request.entities:
                            try:
                                entity = self._create_entity_in_transaction(
                                    tx, entity_req, extractor, editable_document_ids
                                )
                                if entity:
                                    response.created_entities.append(entity)
                            except GraphMutationPermissionError:
                                raise
                            except Exception as e:
                                response.errors.append(
                                    {
                                        "type": "entity_creation_error",
                                        "data": entity_req.dict(),
                                        "error": str(e),
                                    }
                                )

                    # Create relationships
                    for rel_req in request.relationships:
                        try:
                            relationship = self._create_relationship_in_transaction(
                                tx, rel_req, extractor, editable_document_ids
                            )
                            if relationship:
                                response.created_relationships.append(relationship)
                        except GraphMutationPermissionError:
                            raise
                        except Exception as e:
                            response.errors.append(
                                {
                                    "type": "relationship_creation_error",
                                    "data": rel_req.dict(),
                                    "error": str(e),
                                }
                            )

            response.processing_time = time.time() - start_time
            logger.info(
                f"Batch processing completed: {len(response.created_entities)} entities, {len(response.created_relationships)} relationships in {response.processing_time:.3f}s"
            )

            return response
        except GraphMutationPermissionError:
            raise
        except Exception as e:
            logger.error("Error in batch processing: %s", type(e).__name__)
            response.processing_time = time.time() - start_time
            response.errors.append({"type": "batch_processing_error", "error": str(e)})
            return response

    def _batch_merge_entities(
        self,
        tx,
        entities,
        extractor: GraphExtractor = GraphExtractor.UNKNOWN,
        editable_document_ids: Optional[List[str]] = None,
    ) -> Optional[List[EntityResponse]]:
        """MERGE all entities in a single UNWIND (one round-trip) via
        apoc.merge.node (dynamic :Entity:<type> label). Returns the created
        EntityResponse list, or None if anything goes wrong (caller falls back
        to the per-entity path). Idempotent — same (canonical_key, type) merges.
        """
        valid = [e for e in entities if e.name and e.name.strip()]
        if not valid:
            return []
        rows = []
        for i, e in enumerate(valid):
            e.name = e.name.strip()
            org_key = getattr(e, "organization_id", None) or ""
            rows.append(
                {
                    "idx": i,
                    "etype": e.entity_type.value,
                    "canonical_key": e.name.lower(),
                    "org_key": org_key,
                    "props": {
                        "id": str(uuid.uuid4()),
                        "name": e.name,
                        "confidence_score": e.confidence_score,
                        "extraction_method": e.extraction_method.value,
                        "position": e.position,
                        "context": e.context,
                        "metadata": json.dumps(e.metadata) if e.metadata else "{}",
                        "source_document_id": e.source_document_id,
                        # Per-extractor links start empty; the trailing
                        # append records this batch's extractor.
                        "document_links": [],
                        # Equal to the identity-map org so the stored property
                        # never desyncs from the MERGE key.
                        "organization_id": org_key,
                    },
                }
            )
        # Every document in this batch that names a node, keyed like the
        # apoc.merge identity map below (de-duplicated, first-seen order).
        docs_by_node: Dict[Tuple[str, str, str], List[str]] = {}
        for row, e in zip(rows, valid):
            key = (row["etype"], row["canonical_key"], row["org_key"])
            node_docs = docs_by_node.setdefault(key, [])
            if e.source_document_id and e.source_document_id not in node_docs:
                node_docs.append(e.source_document_id)
        for row in rows:
            row["document_ids"] = docs_by_node[
                (row["etype"], row["canonical_key"], row["org_key"])
            ]
        # organization_id is part of the apoc.merge identity map (matches the
        # entity_canonical_org_unique constraint) so two orgs' same name+type
        # entities are separate nodes. Coalesced to "" since the key can't be null.
        # row.props.source_document_id is the ON CREATE creator stamp; the
        # trailing WITH/SET appends row.document_ids to node.document_ids on
        # create AND match (KN2 reference count). Rows that merge into the same
        # node may read the pre-batch list, so each row carries EVERY document
        # in this batch that names its node: whichever row writes last, the
        # node ends up with all of them.
        guard = ""
        if editable_document_ids is not None:
            guard = f"""
        OPTIONAL MATCH (existing:Entity {{canonical_key: row.canonical_key, type: row.etype, organization_id: row.org_key}})
        WITH row, collect(existing) AS matches
        WHERE all(existing IN matches WHERE {_editable_entity_predicate('existing')})
            """
        query = f"""
        UNWIND $rows AS row
        {guard}
        CALL apoc.merge.node(['Entity', row.etype],
            {{canonical_key: row.canonical_key, type: row.etype, organization_id: row.org_key}},
            row.props) YIELD node
        SET node.created_at = coalesce(node.created_at, datetime()),
            node.updated_at = datetime(),
            node.name = row.props.name,
            node.confidence_score = CASE
                WHEN row.props.confidence_score > coalesce(node.confidence_score, 0.0)
                THEN row.props.confidence_score ELSE node.confidence_score END
        {_append_entity_document_id_clause("node", "row.document_ids", ("row",))}
        RETURN row.idx AS idx, node.id AS id
        """
        try:
            params = {"rows": rows, "document_extractor": extractor.value}
            if editable_document_ids is not None:
                params["editable_document_ids"] = editable_document_ids
            id_by_idx = {rec["idx"]: rec["id"] for rec in tx.run(query, params)}
            if editable_document_ids is not None and len(id_by_idx) != len(rows):
                raise GraphMutationPermissionError("Graph mutation is not permitted")
        except GraphMutationPermissionError:
            raise
        except Exception as e:
            logger.warning(
                "Batch UNWIND entity merge failed, falling back per-entity: %s",
                type(e).__name__,
            )
            return None
        out = []
        for row, ent in zip(rows, valid):
            out.append(
                EntityResponse(
                    id=id_by_idx.get(row["idx"], row["props"]["id"]),
                    name=ent.name,
                    entity_type=ent.entity_type,
                    confidence_score=ent.confidence_score,
                    extraction_method=ent.extraction_method,
                    position=ent.position,
                    context=ent.context,
                    metadata=ent.metadata,
                    source_document_id=ent.source_document_id,
                    created_at=datetime.utcnow(),
                    updated_at=datetime.utcnow(),
                )
            )
        return out

    def _create_entity_in_transaction(
        self,
        tx,
        request: CreateEntityRequest,
        extractor: GraphExtractor = GraphExtractor.UNKNOWN,
        editable_document_ids: Optional[List[str]] = None,
    ) -> Optional[EntityResponse]:
        """Helper to create entity within a transaction"""
        if not request.name or not request.name.strip():
            raise ValueError("Entity name cannot be blank or whitespace-only")
        require_editable_graph_documents(
            [request.source_document_id], editable_document_ids
        )
        request.name = request.name.strip()

        entity_id = str(uuid.uuid4())
        canonical_key = request.name.strip().lower()
        # Idempotent MERGE keyed on (canonical_key, type, organization_id) —
        # same identity as create_entity — so batch re-ingest and concurrent
        # ingest of the same entity dedup onto one node (backed by the
        # entity_canonical_org_unique constraint) while keeping two orgs'
        # same-name entities separate. org_key coalesced to "" (Cypher can't
        # MERGE on null); the stored property equals the key. document_ids is
        # the per-document reference count appended on create AND match (KN2).
        guard = ""
        if editable_document_ids is not None:
            guard = f"""
        OPTIONAL MATCH (existing:Entity:{request.entity_type.value} {{canonical_key: $canonical_key, type: $entity_type, organization_id: $org_key}})
        WITH collect(existing) AS matches
        WHERE all(existing IN matches WHERE {_editable_entity_predicate('existing')})
            """
        query = f"""
        {guard}
        MERGE (e:Entity:{request.entity_type.value} {{canonical_key: $canonical_key, type: $entity_type, organization_id: $org_key}})
        ON CREATE SET
            e.id = $id,
            e.name = $name,
            e.confidence_score = $confidence_score,
            e.extraction_method = $extraction_method,
            e.position = $position,
            e.context = $context,
            e.metadata = $metadata,
            e.source_document_id = $source_document_id,
            e.document_links = [],
            e.created_at = datetime(),
            e.updated_at = datetime()
        ON MATCH SET
            e.name = $name,
            e.updated_at = datetime(),
            e.confidence_score = CASE
                WHEN $confidence_score > e.confidence_score THEN $confidence_score
                ELSE e.confidence_score END
        {_append_entity_document_id_clause("e", "[$source_document_id]")}
        RETURN e.id AS resolved_id
        """

        params = {
            "id": entity_id,
            "canonical_key": canonical_key,
            "name": request.name,
            "entity_type": request.entity_type.value,
            "confidence_score": request.confidence_score,
            "extraction_method": request.extraction_method.value,
            "position": request.position,
            "context": request.context,
            "metadata": json.dumps(request.metadata) if request.metadata else "{}",
            "source_document_id": request.source_document_id,
            "org_key": getattr(request, "organization_id", None) or "",
            "document_extractor": extractor.value,
        }
        if editable_document_ids is not None:
            params["editable_document_ids"] = editable_document_ids
        result = tx.run(query, params)

        node = result.single()
        if not node:
            if editable_document_ids is not None:
                raise GraphMutationPermissionError("Graph mutation is not permitted")
            return None

        return EntityResponse(
            id=node["resolved_id"],
            name=request.name,
            entity_type=request.entity_type,
            confidence_score=request.confidence_score,
            extraction_method=request.extraction_method,
            position=request.position,
            context=request.context,
            metadata=request.metadata,
            source_document_id=request.source_document_id,
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )

    def _create_relationship_in_transaction(
        self,
        tx,
        request: CreateRelationshipRequest,
        extractor: GraphExtractor = GraphExtractor.UNKNOWN,
        editable_document_ids: Optional[List[str]] = None,
    ) -> Optional[RelationshipResponse]:
        """Helper to create relationship within a transaction"""
        require_editable_graph_documents(
            [request.source_document_id], editable_document_ids
        )
        relationship_id = str(uuid.uuid4())
        # Scope both endpoints to the caller's org when known (mirrors
        # create_relationship). Batch ingest uses this path, so fall back to the
        # edge's own source_document_id when no org is set — both endpoints must
        # share that document. With neither, the write is refused. MERGE key
        # unchanged ((type, source_document_id)).
        if request.organization_id:
            endpoint_filter = (
                "\nWHERE source.organization_id = $organization_id"
                " AND target.organization_id = $organization_id"
            )
        elif request.source_document_id:
            endpoint_filter = (
                "\nWHERE source.source_document_id = $source_document_id"
                " AND target.source_document_id = $source_document_id"
            )
        else:
            # D2: no org and no source document means no tenant scope. Refuse
            # rather than MERGE across every tenant's entities; the batch
            # caller records this in response.errors.
            _log_unscoped_fail_closed("_create_relationship_in_transaction")
            raise RelationshipScopeError(
                "Refusing batch relationship write without organization_id "
                "or source_document_id"
            )
        if editable_document_ids is not None:
            endpoint_filter += (
                f" AND {_editable_entity_predicate('source')}"
                f" AND {_editable_entity_predicate('target')}"
            )
        # MERGE on (source, target, type, source_document_id) for idempotent
        # re-ingest while preserving per-document provenance — see the note in
        # create_relationship. LIMIT 1 keeps the read to one row (it does not
        # consolidate legacy duplicate edges).
        query = f"""
        MATCH (source:Entity {{id: $source_entity_id}})
        MATCH (target:Entity {{id: $target_entity_id}}){endpoint_filter}
        MERGE (source)-[r:RELATED_TO {{
            type: $relationship_type,
            source_document_id: $source_document_id
        }}]->(target)
        ON CREATE SET
            r.id = $id,
            r.strength = $strength,
            r.confidence_score = $confidence_score,
            r.context = $context,
            r.evidence = $evidence,
            r.metadata = $metadata,
            r.organization_id = $organization_id,
            r.extractors = [],
            r.created_at = datetime(),
            r.updated_at = datetime()
        ON MATCH SET
            r.strength = $strength,
            r.confidence_score = $confidence_score,
            r.context = $context,
            r.evidence = $evidence,
            r.metadata = $metadata,
            r.organization_id = coalesce(r.organization_id, $organization_id),
            r.updated_at = datetime()
        {_append_relationship_extractor_clause(())}
        RETURN r
        LIMIT 1
        """

        # Serialize evidence and metadata to JSON strings (Neo4j only accepts primitives)
        evidence_str = json.dumps(request.evidence) if request.evidence else "[]"
        metadata_str = json.dumps(request.metadata) if request.metadata else "{}"

        params = {
            "id": relationship_id,
            "source_entity_id": request.source_entity_id,
            "target_entity_id": request.target_entity_id,
            "relationship_type": request.relationship_type.value,
            "strength": request.strength,
            "confidence_score": request.confidence_score,
            "context": request.context,
            "evidence": evidence_str,
            "metadata": metadata_str,
            # Coalesced to "" so it can serve as a MERGE key.
            "source_document_id": request.source_document_id or "",
            "organization_id": request.organization_id,
            "document_extractor": extractor.value,
        }
        if editable_document_ids is not None:
            params["editable_document_ids"] = editable_document_ids
        result = tx.run(query, params)

        rel = result.single()
        if not rel:
            if editable_document_ids is not None:
                raise GraphMutationPermissionError("Graph mutation is not permitted")
            return None

        # On MATCH the existing edge keeps its original id (the new uuid is only
        # applied ON CREATE), so read it back from the result.
        resolved_id = rel["r"].get("id", relationship_id)

        return RelationshipResponse(
            id=resolved_id,
            source_entity_id=request.source_entity_id,
            target_entity_id=request.target_entity_id,
            relationship_type=request.relationship_type,
            strength=request.strength,
            confidence_score=request.confidence_score,
            context=request.context,
            evidence=request.evidence,
            metadata=request.metadata,
            source_document_id=request.source_document_id,
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )

    # Analytics and Statistics
    def get_graph_analytics(
        self,
        source_document_ids: Optional[List[str]] = None,
        organization_id: Optional[str] = None,
    ) -> GraphAnalytics:
        """Get graph analytics for the caller's tenant (and optional project).

        With neither organization_id nor source_document_ids it returns an
        empty :class:`GraphAnalytics` without querying (D2): whole-graph counts
        would disclose every tenant's graph size.
        """
        if not _has_tenant_scope(source_document_ids, organization_id):
            _log_unscoped_fail_closed("get_graph_analytics")
            return GraphAnalytics()
        try:
            with self.get_session() as session:
                # Build tenant-scoped queries. Unlike the traversal helpers this
                # ANDs the two scopes: a doc-id list here comes from an explicit
                # ?project_id= filter and must NARROW the org counts, not act as
                # a fallback (the old elif made the doc-id branch dead, so a
                # project filter silently returned org-wide counts).
                params: Dict[str, Any] = {}
                scope_preds: List[str] = []
                if organization_id is not None:
                    scope_preds.append("{alias}.organization_id = $organization_id")
                    params["organization_id"] = organization_id
                if source_document_ids is not None:
                    scope_preds.append(_entity_in_documents_predicate("{alias}"))
                    params["source_document_ids"] = source_document_ids
                # The guard above ensures scope_preds is non-empty.
                joined = " AND ".join(scope_preds)
                entity_where = "WHERE " + joined.format(alias="e")
                rel_where = "WHERE " + joined.format(alias="source")

                # Get the type distributions, then DERIVE the totals from them
                # (sum of per-type counts) instead of running two extra full
                # count scans — 5 scans -> 3.
                entity_types_result = session.run(
                    f"MATCH (e:Entity) {entity_where} RETURN e.type as type, count(e) as count",
                    params,
                )
                entity_type_counts = {
                    record["type"]: record["count"] for record in entity_types_result
                }
                total_entities = sum(entity_type_counts.values())

                rel_types_result = session.run(
                    f"MATCH (source:Entity)-[r:RELATED_TO]->() {rel_where} RETURN r.type as type, count(r) as count",
                    params,
                )
                relationship_type_counts = {
                    record["type"]: record["count"] for record in rel_types_result
                }
                total_relationships = sum(relationship_type_counts.values())

                # Calculate average degree
                if total_entities > 0:
                    avg_degree = (2 * total_relationships) / total_entities
                else:
                    avg_degree = 0.0

                # Exact (weakly) connected components via union-find over the
                # scoped edge list. GDS procedures are skipped — they OOM in
                # constrained containers. Neighbours outside the scope are
                # ignored so components never span tenants/projects.
                # ponytail: pulls every scoped edge into memory, O(E); move to
                # GDS WCC on a dedicated instance if org graphs get huge.
                connected_components = 0
                largest_component_size = 0
                clustering_coefficient = 0.0

                try:
                    rows = session.run(
                        f"""
                        MATCH (e:Entity) {entity_where}
                        OPTIONAL MATCH (e)-[:RELATED_TO]->(t:Entity)
                        RETURN e.id AS id, collect(t.id) AS neighbors
                        """,
                        params,
                    )
                    adjacency = {row["id"]: row["neighbors"] for row in rows}
                    parent = {node: node for node in adjacency}

                    def _find(node: Any) -> Any:
                        while parent[node] != node:
                            parent[node] = parent[parent[node]]
                            node = parent[node]
                        return node

                    for node, neighbors in adjacency.items():
                        for neighbor in neighbors:
                            if neighbor in parent:
                                parent[_find(node)] = _find(neighbor)

                    sizes: Dict[Any, int] = {}
                    for node in parent:
                        root = _find(node)
                        sizes[root] = sizes.get(root, 0) + 1
                    connected_components = len(sizes)
                    largest_component_size = max(sizes.values(), default=0)
                except Exception as exc:
                    logger.warning(f"Graph component analysis failed: {exc}")

                return GraphAnalytics(
                    total_entities=total_entities,
                    total_relationships=total_relationships,
                    entity_type_counts=entity_type_counts,
                    relationship_type_counts=relationship_type_counts,
                    average_degree=avg_degree,
                    connected_components=connected_components,
                    largest_component_size=largest_component_size,
                    clustering_coefficient=clustering_coefficient,
                )
        except Exception as e:
            logger.error(f"Error getting graph analytics: {e}")
            raise

    def get_health_status(
        self, organization_id: Optional[str] = None
    ) -> GraphHealthStatus:
        """Get health status of the graph database.

        When ``organization_id`` is supplied the node/relationship counts (and
        database size) are scoped to that tenant. These counts feed a
        user-facing panel, so a global ``MATCH (n)`` would leak the whole
        multi-tenant graph's size to every tenant. Called with no org only from
        ops/standalone scripts, which keep the global counts.
        """
        start_time = time.time()
        try:
            with self.get_session() as session:
                # Test basic connectivity
                start_time = time.time()
                session.run("RETURN 1")
                response_time_ms = (time.time() - start_time) * 1000

                # Get database info
                version_result = session.run(
                    "CALL dbms.components() YIELD name, versions RETURN versions[0] as version"
                ).single()
                if organization_id:
                    # Strict org-equality (no source_document_id fallback like
                    # _entity_scope_predicate): this is a best-effort display
                    # panel, and every deployed env is org-backfilled. New writes
                    # always stamp organization_id, so counts stay accurate.
                    node_count_result = session.run(
                        "MATCH (e:Entity {organization_id: $org}) "
                        "RETURN count(e) as count",
                        org=organization_id,
                    ).single()
                    rel_count_result = session.run(
                        "MATCH (:Entity {organization_id: $org})-[r]->"
                        "(:Entity {organization_id: $org}) RETURN count(r) as count",
                        org=organization_id,
                    ).single()
                else:
                    node_count_result = session.run(
                        "MATCH (n) RETURN count(n) as count"
                    ).single()
                    rel_count_result = session.run(
                        "MATCH ()-[r]->() RETURN count(r) as count"
                    ).single()

                # Get indexes and constraints
                index_result = session.run(
                    "SHOW INDEXES YIELD type RETURN count(*) as count"
                ).single()
                constraint_result = session.run(
                    "SHOW CONSTRAINTS YIELD type RETURN count(*) as count"
                ).single()

                # Calculate database size
                database_size = None
                try:
                    size_result = session.run(
                        """
                        CALL dbms.database.details($db_name) YIELD sizeOnDisk
                        RETURN sizeOnDisk
                        """,
                        db_name=self.database,
                    ).single()
                    if size_result and size_result["sizeOnDisk"]:
                        database_size = str(size_result["sizeOnDisk"])
                except Exception:
                    # Fallback: try to get store sizes from dbms.queryJmx
                    try:
                        jmx_result = session.run("""
                            CALL dbms.queryJmx('org.neo4j:*')
                            YIELD name, attributes
                            WHERE name CONTAINS 'Store sizes'
                            RETURN attributes
                            """).single()
                        if jmx_result and jmx_result["attributes"]:
                            total_size = (
                                jmx_result["attributes"]
                                .get("TotalStoreSize", {})
                                .get("value", 0)
                            )
                            if total_size:
                                # Format as human-readable
                                if total_size >= 1024 * 1024 * 1024:
                                    database_size = (
                                        f"{total_size / (1024 * 1024 * 1024):.2f} GB"
                                    )
                                elif total_size >= 1024 * 1024:
                                    database_size = (
                                        f"{total_size / (1024 * 1024):.2f} MB"
                                    )
                                else:
                                    database_size = f"{total_size / 1024:.2f} KB"
                    except Exception as size_error:
                        logger.debug(f"Could not get database size: {size_error}")

                # Calculate uptime
                uptime = None
                try:
                    # Query server start time from JMX
                    uptime_result = session.run("""
                        CALL dbms.queryJmx('java.lang:type=Runtime')
                        YIELD name, attributes
                        RETURN attributes.Uptime.value as uptimeMs
                        """).single()
                    if uptime_result and uptime_result["uptimeMs"]:
                        uptime_ms = uptime_result["uptimeMs"]
                        uptime_seconds = uptime_ms // 1000
                        days = uptime_seconds // 86400
                        hours = (uptime_seconds % 86400) // 3600
                        minutes = (uptime_seconds % 3600) // 60
                        if days > 0:
                            uptime = f"{days}d {hours}h {minutes}m"
                        elif hours > 0:
                            uptime = f"{hours}h {minutes}m"
                        else:
                            uptime = f"{minutes}m"
                except Exception as uptime_error:
                    logger.debug(f"Could not get uptime: {uptime_error}")

                # Whole-DB store size is a cross-tenant signal; don't expose it
                # on the per-tenant health panel.
                if organization_id:
                    database_size = None

                return GraphHealthStatus(
                    status="healthy",
                    neo4j_version=(
                        version_result["version"] if version_result else "unknown"
                    ),
                    database_size=database_size,
                    node_count=node_count_result["count"] if node_count_result else 0,
                    relationship_count=(
                        rel_count_result["count"] if rel_count_result else 0
                    ),
                    index_count=index_result["count"] if index_result else 0,
                    constraint_count=(
                        constraint_result["count"] if constraint_result else 0
                    ),
                    uptime=uptime,
                    last_error=None,
                    response_time_ms=response_time_ms,
                )
        except Exception as e:
            logger.error(f"Error getting health status: {e}")
            return GraphHealthStatus(
                status="unhealthy",
                neo4j_version="unknown",
                node_count=0,
                relationship_count=0,
                index_count=0,
                constraint_count=0,
                response_time_ms=(time.time() - start_time) * 1000,
                last_error=str(e),
            )

    # --- Integration adapter methods ---
    # These adapt the KG service to match contracts expected by search, document
    # processing, and multi-agent callers.

    def search(
        self,
        search_request: Any = None,
        user_id: str = None,
        organization_id: str = None,
        db: Any = None,
    ) -> Any:
        """Search adapter matching the contract used by search.py and hybrid_search_service.

        Returns a SearchResponse-compatible object so the search API can treat
        knowledge-graph search identically to fulltext/vector search.
        """
        from src.models.document import DocumentType
        from src.models.search_schemas import SearchResponse
        from src.models.search_schemas import SearchResult as SearchResultModel
        from src.models.search_schemas import SearchType as SearchTypeEnum

        start_time = time.time()

        query_text = search_request.query if search_request else ""
        limit = getattr(search_request, "limit", 20)
        offset = getattr(search_request, "offset", 0)
        search_type = (
            SearchTypeEnum.KNOWLEDGE_GRAPH
            if hasattr(SearchTypeEnum, "KNOWLEDGE_GRAPH")
            else "knowledge_graph"
        )

        if not organization_id:
            # Fail closed: without a tenant, search_entities would run the
            # unscoped branch of _entity_scope_predicate across every org.
            logger.error("Knowledge graph search refused: no organization_id")
            return SearchResponse(
                query=query_text,
                search_id=str(uuid.uuid4()),
                search_type=search_type,
                results=[],
                total_results=0,
                returned_results=0,
                search_time_ms=(time.time() - start_time) * 1000,
                limit=limit,
                offset=offset,
                has_more=False,
            )

        # Tenant scope: the indexed ``e.organization_id`` equality, OR'd with
        # the org's document ids so entities in an environment whose
        # organization_id backfill has not run still match (see
        # _entity_scope_predicate). A failed lookup is logged and leaves the
        # org equality as the only scope; it never widens to unscoped.
        source_document_ids: Optional[List[str]] = None
        if db is not None:
            try:
                from src.models.document import Document

                source_document_ids = [
                    str(doc_id)
                    for (doc_id,) in db.query(Document.id)
                    .filter(Document.organization_id == organization_id)
                    .all()
                ]
            except Exception as e:
                logger.warning(
                    "Knowledge graph search: org document lookup failed, "
                    "scoping by organization_id only: %s",
                    e,
                )
        scope_kwargs: Dict[str, Any] = {
            "source_document_ids": source_document_ids,
            "organization_id": organization_id,
            # Filter source-less entities in the query, before LIMIT, so they
            # cannot crowd document-backed matches out of the page.
            "require_source_document": True,
        }
        entities = self.search_entities(
            query_text, limit=limit, offset=offset, **scope_kwargs
        )
        results = []
        now = datetime.utcnow()
        for entity in entities:
            # Entities live in a different id space than Document rows. Only an
            # entity carrying its source document can be returned as a
            # document-level result; never fabricate a document_id.
            if not entity.source_document_id:
                continue
            results.append(
                SearchResultModel(
                    document_id=str(entity.source_document_id),
                    title=entity.name,
                    document_type=DocumentType.TEXT,
                    content_preview=entity.context or "",
                    snippets=[],
                    relevance_score=min(entity.confidence_score, 1.0),
                    file_size_bytes=0,
                    created_at=entity.created_at or now,
                    updated_at=entity.updated_at or now,
                    processing_status="completed",
                    tags=[entity.entity_type.value],
                    is_public=False,
                    uploaded_by_user_id=user_id or "",
                    organization_id=organization_id or "",
                    metadata={
                        "entity_id": entity.id,
                        "entity_type": entity.entity_type.value,
                    },
                )
            )

        # GOO-497: a real total. A non-empty short page ends the result set,
        # so offset + page size is exact; only a full page, or an empty page
        # past the start, needs the count query.
        if entities and len(entities) < limit:
            total_results = offset + len(results)
            has_more = False
        elif not entities and offset == 0:
            total_results = 0
            has_more = False
        else:
            total_results = self.count_search_entities(query_text, **scope_kwargs)
            has_more = offset + len(entities) < total_results

        search_time_ms = (time.time() - start_time) * 1000
        return SearchResponse(
            query=query_text,
            search_id=str(uuid.uuid4()),
            search_type=search_type,
            results=results,
            total_results=total_results,
            returned_results=len(results),
            search_time_ms=search_time_ms,
            limit=limit,
            offset=offset,
            has_more=has_more,
        )

    def create_entity_node(
        self,
        entity_text: str,
        entity_type: str,
        document_id: str = None,
        confidence: float = 0.8,
        metadata: str = "",
        organization_id: str = None,
        extractor: GraphExtractor = GraphExtractor.UNKNOWN,
    ) -> Optional[str]:
        """Adapter for legacy callers that expect create_entity_node.

        ``extractor`` is recorded on the document link (the ingestion fan-out
        passes ``SPACY``). Returns the entity ID on success, None on failure.
        """
        try:
            request = CreateEntityRequest(
                name=entity_text.strip(),
                entity_type=_safe_entity_type(entity_type),
                confidence_score=confidence,
                extraction_method=ExtractionMethod.LLM_EXTRACTION,
                context=metadata if isinstance(metadata, str) else None,
                source_document_id=document_id,
                organization_id=organization_id,
            )
            result = self.create_entity(request, extractor=extractor)
            return result.id if result else None
        except Exception as e:
            logger.error("Error in create_entity_node adapter: %s", type(e).__name__)
            return None


# Global instance
knowledge_graph_service = KnowledgeGraphService()
