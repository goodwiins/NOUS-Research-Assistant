"""External database connector agent tools.

Holds the external-database tool family: ``_tool_search_external_database``
and ``_tool_list_external_databases``. ``tools_impl`` re-exports them, so the
dispatcher and existing import paths keep working unchanged.
"""

import logging
from typing import Any, Dict

from .error_recovery import tool_error_payload

# Keep the tools_impl logger name so log routing and log-capturing tests do not change.
logger = logging.getLogger("src.services.agent.tools_impl")


# ---------------------------------------------------------------------------
# External database connector tools
# ---------------------------------------------------------------------------


async def _tool_search_external_database(args: Dict[str, Any]) -> Dict[str, Any]:
    """Search external databases via the connector registry."""
    import asyncio

    from src.services.connectors import connector_registry
    from src.services.connectors.base import ConnectorDomain

    query = args.get("query", "")
    if not query:
        return {"error": "query is required"}

    connector_name = args.get("connector")
    domain_name = args.get("domain")
    max_results = max(1, min(args.get("max_results", 5), 20))
    raw_filters = args.get("filters")
    if raw_filters is not None and not isinstance(raw_filters, dict):
        return {
            "error": "filters must be an object",
            "error_category": "invalid_connector_filter",
        }
    filters = raw_filters or {}

    try:
        if connector_name:
            connector = connector_registry.get(connector_name)
            if connector is None:
                available = [c.info.name for c in connector_registry.list_all()]
                return {
                    "error": f"Unknown connector: {connector_name}",
                    "available_connectors": available,
                }
            if not connector.is_available():
                return {
                    "error": (
                        f"Connector '{connector_name}' requires API key "
                        f"({connector.info.api_key_env_var})"
                    )
                }
            targets = [connector]
        elif domain_name:
            try:
                domain = ConnectorDomain(domain_name)
            except ValueError:
                return {
                    "error": f"Invalid domain: {domain_name}",
                    "valid_domains": [d.value for d in ConnectorDomain],
                }
            targets = connector_registry.search_by_domain(domain)
        else:
            targets = connector_registry.list_available()

        if not targets:
            return {"error": "No available connectors found for the given criteria"}

        validated_filters = []
        for connector in targets:
            try:
                validated_filters.append(connector.validate_search_filters(filters))
            except (TypeError, ValueError) as exc:
                return {
                    "error": (
                        f"Connector '{connector.info.name}' rejected the supplied "
                        f"filters: {exc}"
                    ),
                    "error_category": "unsupported_connector_filter",
                }

        tasks = [
            connector.search(
                query,
                max_results=max_results,
                filters=connector_filters,
            )
            for connector, connector_filters in zip(targets, validated_filters)
        ]
        all_results = await asyncio.gather(*tasks, return_exceptions=True)

        results = []
        connectors_searched = []
        failures = 0
        for connector, result in zip(targets, all_results):
            connectors_searched.append(connector.info.name)
            if isinstance(result, BaseException):
                logger.warning(
                    "connector_search_failed: connector=%s error=%s",
                    connector.info.name,
                    str(result),
                )
                failures += 1
                continue
            for r in result:
                results.append(
                    {
                        "id": r.id,
                        "title": r.title,
                        "source": r.source,
                        "url": r.url,
                        "content": r.content[:300],
                        "authors": r.authors[:5],
                        "published_date": r.published_date,
                        "document_type": r.document_type,
                    }
                )

        if failures == len(targets):
            # Every attempted connector raised. `total_results: 0` here is
            # indistinguishable from "searched and found nothing" to
            # _nodes_tools' `"error" in result` classifier — that made a
            # total outage look like a completed search, so tool_dedupe
            # cached the empty payload as good (short-circuiting a same-turn
            # retry) and find_repeated_failures never saw the failure to trip
            # the circuit breaker. A partial failure is still a real result.
            return {
                "error": f"All {len(targets)} connector(s) failed",
                "connectors_searched": connectors_searched,
            }

        return {
            "query": query,
            "total_results": len(results),
            "results": results,
            "connectors_searched": connectors_searched,
        }
    except Exception as exc:
        logger.exception("external_db_search_failed")
        return tool_error_payload("search_external_database", exc)


async def _tool_list_external_databases(args: Dict[str, Any]) -> Dict[str, Any]:
    """List available external database connectors."""
    from src.services.connectors import connector_registry
    from src.services.connectors.base import ConnectorDomain

    domain_name = args.get("domain")

    if domain_name:
        try:
            domain = ConnectorDomain(domain_name)
        except ValueError:
            return {
                "error": f"Invalid domain: {domain_name}",
                "valid_domains": [d.value for d in ConnectorDomain],
            }
        connectors = connector_registry.search_by_domain(domain)
    else:
        connectors = connector_registry.list_all()

    return {
        "total": len(connectors),
        "available": sum(1 for c in connectors if c.is_available()),
        "connectors": [
            {
                "name": c.info.name,
                "display_name": c.info.display_name,
                "description": c.info.description,
                "domains": [d.value for d in c.info.domains],
                "capabilities": [cap.value for cap in c.info.capabilities],
                "supported_filter_keys": sorted(c.supported_filter_keys),
                "requires_api_key": c.info.requires_api_key,
                "available": c.is_available(),
            }
            for c in connectors
        ],
    }
