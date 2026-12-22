"""Knowledge-graph agent tools.

Holds the knowledge-graph tool family: ``_tool_search_knowledge_graph``,
``_tool_explore_entity_neighborhood``, ``_tool_find_entity_paths`` and
``_tool_get_graph_stats``. ``tools_impl`` re-exports them, so the
dispatcher and existing import paths keep working unchanged.
"""

import asyncio
import logging
from typing import Any, Dict, Optional

from src.core.tenant_rls import run_in_current_context
from src.models.user import User

from ._tool_limits import coerce_int
from .error_recovery import tool_error_payload

# Keep the tools_impl logger name so log routing and log-capturing tests do not change.
logger = logging.getLogger("src.services.agent.tools_impl")


async def _tool_search_knowledge_graph(
    args: Dict[str, Any],
    current_user: Optional[User] = None,
) -> Dict[str, Any]:
    """Search the knowledge graph for entities."""
    if current_user is None or current_user.organization_id is None:
        return {"error": "Authentication required"}

    query = args.get("query", "")
    entity_types = args.get("entity_types")
    limit = coerce_int(args.get("limit"), 20, 1, 50)

    if not query:
        return {"error": "query is required"}

    try:
        from src.models.graph import EntityType
        from src.services.knowledge_graph.knowledge_graph_service import (
            knowledge_graph_service,
        )

        type_filters = None
        if entity_types:
            type_filters = []
            for et in entity_types:
                try:
                    type_filters.append(EntityType(et.upper()))
                except ValueError:
                    pass

        org_id = str(current_user.organization_id)
        loop = asyncio.get_running_loop()
        entities = await asyncio.wait_for(
            loop.run_in_executor(
                None,
                # Tenant DB scope into the executor thread (GOO-455).
                run_in_current_context(
                    lambda: knowledge_graph_service.search_entities(
                        query=query,
                        entity_types=type_filters,
                        limit=limit,
                        organization_id=org_id,
                    )
                ),
            ),
            timeout=15.0,
        )

        return {
            "entities": [
                {
                    "id": e.id,
                    "name": e.name,
                    "type": e.entity_type.value if e.entity_type else "UNKNOWN",
                    "confidence": e.confidence_score,
                }
                for e in entities
            ],
            "total": len(entities),
            "query": query,
        }
    except Exception as e:
        logger.error("search_knowledge_graph tool failed", exc_info=e)
        return tool_error_payload("search_knowledge_graph", e)


async def _tool_explore_entity_neighborhood(
    args: Dict[str, Any],
    current_user: Optional[User] = None,
) -> Dict[str, Any]:
    """Explore an entity's neighborhood — connected entities and relationships."""
    if current_user is None or current_user.organization_id is None:
        return {"error": "Authentication required"}

    entity_id = args.get("entity_id", "")
    max_depth = coerce_int(args.get("max_depth"), 2, 1, 3)
    limit = coerce_int(args.get("limit"), 30, 1, 50)

    if not entity_id:
        return {"error": "entity_id is required"}

    try:
        from src.services.knowledge_graph.knowledge_graph_service import (
            knowledge_graph_service,
        )

        org_id = str(current_user.organization_id)
        loop = asyncio.get_running_loop()
        neighborhood = await asyncio.wait_for(
            loop.run_in_executor(
                None,
                # Tenant DB scope into the executor thread (GOO-455).
                run_in_current_context(
                    lambda: knowledge_graph_service.get_neighborhood(
                        entity_id=entity_id,
                        max_depth=max_depth,
                        limit=limit,
                        organization_id=org_id,
                    )
                ),
            ),
            timeout=15.0,
        )

        entities = neighborhood.get("entities", [])
        relationships = neighborhood.get("relationships", [])

        return {
            "scope": "entity_neighborhood",
            "center_entity_id": entity_id,
            "requested_max_depth": max_depth,
            "result_limit": limit,
            "connected_entities_scope": "entity_neighborhood",
            "connected_entities": [
                {
                    "id": e.id,
                    "name": e.name,
                    "type": e.entity_type.value if e.entity_type else "UNKNOWN",
                    "confidence": e.confidence_score,
                }
                for e in entities
            ],
            "relationships_scope": "entity_neighborhood",
            "relationships": [
                {
                    "source": r.source_entity_id,
                    "target": r.target_entity_id,
                    "type": (
                        r.relationship_type.value
                        if r.relationship_type
                        else "RELATED_TO"
                    ),
                    "strength": r.strength,
                }
                for r in relationships
            ],
            "total_entities": len(entities),
            "total_relationships": len(relationships),
            "returned_counts_scope": "entity_neighborhood",
            "returned_entity_count": len(entities),
            "returned_relationship_count": len(relationships),
        }
    except Exception as e:
        logger.error("explore_entity_neighborhood tool failed", exc_info=e)
        return tool_error_payload("explore_entity_neighborhood", e)


async def _tool_find_entity_paths(
    args: Dict[str, Any],
    current_user: Optional[User] = None,
) -> Dict[str, Any]:
    """Find relationship paths between two entities."""
    if current_user is None or current_user.organization_id is None:
        return {"error": "Authentication required"}

    source_id = args.get("source_entity_id", "")
    target_id = args.get("target_entity_id", "")
    max_depth = coerce_int(args.get("max_depth"), 3, 1, 5)

    if not source_id or not target_id:
        return {"error": "source_entity_id and target_entity_id are required"}

    try:
        from src.services.knowledge_graph.knowledge_graph_service import (
            knowledge_graph_service,
        )

        org_id = str(current_user.organization_id)
        loop = asyncio.get_running_loop()
        paths = await asyncio.wait_for(
            loop.run_in_executor(
                None,
                # Tenant DB scope into the executor thread (GOO-455).
                run_in_current_context(
                    lambda: knowledge_graph_service.find_paths(
                        source_id=source_id,
                        target_id=target_id,
                        max_depth=max_depth,
                        organization_id=org_id,
                    )
                ),
            ),
            timeout=15.0,
        )

        return {
            "source_entity_id": source_id,
            "target_entity_id": target_id,
            "paths_found": len(paths),
            "paths": [
                {
                    "length": p.path_length,
                    "strength": p.total_strength,
                    "confidence": p.confidence_score,
                    "entities": [
                        {
                            "id": e.id,
                            "name": e.name,
                            "type": e.entity_type.value if e.entity_type else "UNKNOWN",
                        }
                        for e in p.entities
                    ],
                    "relationships": [
                        {
                            "source": r.source_entity_id,
                            "target": r.target_entity_id,
                            "type": (
                                r.relationship_type.value
                                if r.relationship_type
                                else "RELATED_TO"
                            ),
                        }
                        for r in p.relationships
                    ],
                }
                for p in paths[:5]  # Cap at 5 paths to keep response manageable
            ],
        }
    except Exception as e:
        logger.error("find_entity_paths tool failed", exc_info=e)
        return tool_error_payload("find_entity_paths", e)


async def _tool_get_graph_stats(
    args: Dict[str, Any],
    current_user: Optional[User] = None,
) -> Dict[str, Any]:
    """Get knowledge graph statistics."""
    if current_user is None or current_user.organization_id is None:
        return {"error": "Authentication required"}

    try:
        from src.services.knowledge_graph.knowledge_graph_service import (
            knowledge_graph_service,
        )

        org_id = str(current_user.organization_id)
        loop = asyncio.get_running_loop()
        analytics = await asyncio.wait_for(
            loop.run_in_executor(
                None,
                # Tenant DB scope into the executor thread (GOO-455).
                run_in_current_context(
                    lambda: knowledge_graph_service.get_graph_analytics(
                        organization_id=org_id,
                    )
                ),
            ),
            timeout=15.0,
        )

        return {
            "scope": "organization_graph",
            "total_entities": analytics.total_entities,
            "total_relationships": analytics.total_relationships,
            "entity_type_distribution_scope": "organization_graph",
            "entity_type_distribution": analytics.entity_type_counts,
            "relationship_type_distribution_scope": "organization_graph",
            "relationship_type_distribution": analytics.relationship_type_counts,
            "average_degree": round(analytics.average_degree, 2),
        }
    except Exception as e:
        logger.error("get_graph_stats tool failed", exc_info=e)
        return tool_error_payload("get_graph_stats", e)
