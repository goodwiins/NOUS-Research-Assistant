"""LangGraph table setup when the application may not run DDL (GOO-454).

``AsyncPostgresSaver.setup()`` and ``AsyncPostgresStore.setup()`` start with
``CREATE TABLE IF NOT EXISTS``. PostgreSQL checks ``CREATE`` on the schema
before it looks for the table, so a login without that privilege gets
``insufficient_privilege`` (SQLSTATE 42501) even when every table already
exists. The non-owner application role (``src.core.app_db_role``) has no
``CREATE`` on purpose.

:func:`setup_or_verify` keeps today's behavior for the owner login: it runs
``setup()``. Only when that fails with 42501 does it check that the LangGraph
migration tables already record the newest migration this package version
ships, and then carries on without DDL. A schema that is behind (a LangGraph
upgrade added a migration) or unreadable fails closed with
:class:`LangGraphSchemaNotReady`, which names the fix: run this module as the
owner::

    DATABASE_URL=<owner url> python -m src.services.agent.langgraph_schema

That runs both ``setup()`` calls with the owner's login, exactly as the API
does at startup today, and fails on any error. When ``APP_DB_ROLE`` is set it
then re-syncs that role's privileges (``src.core.app_db_role``), so the
``*_migrations`` tables ``setup()`` may just have created stay read-only for
the role.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Mapping, cast

logger = logging.getLogger(__name__)

INSUFFICIENT_PRIVILEGE = "42501"

# The version query of each known migration table, as fixed text: no name is
# ever interpolated into SQL.
_VERSION_QUERIES: Mapping[str, str] = {
    "checkpoint_migrations": "SELECT max(v) AS v FROM checkpoint_migrations",
    "store_migrations": "SELECT max(v) AS v FROM store_migrations",
    "vector_migrations": "SELECT max(v) AS v FROM vector_migrations",
}
_MIGRATION_TABLES = frozenset(_VERSION_QUERIES)

OWNER_SETUP_COMMAND = (
    "DATABASE_URL=<owner url> python -m src.services.agent.langgraph_schema"
)


class LangGraphSchemaNotReady(RuntimeError):
    """The LangGraph tables are missing or behind and this login cannot fix them."""


def is_insufficient_privilege(exc: BaseException) -> bool:
    """True for a PostgreSQL ``insufficient_privilege`` error (any driver)."""
    return getattr(exc, "sqlstate", None) == INSUFFICIENT_PRIVILEGE


def checkpointer_expected_versions(saver: Any) -> dict[str, int]:
    """Newest checkpoint migration the installed package ships."""
    return {"checkpoint_migrations": len(saver.MIGRATIONS) - 1}


def store_expected_versions(store: Any) -> dict[str, int]:
    """Newest store (and, when indexed, vector) migration the package ships."""
    expected = {"store_migrations": len(store.MIGRATIONS) - 1}
    if getattr(store, "index_config", None):
        expected["vector_migrations"] = len(store.VECTOR_MIGRATIONS) - 1
    return expected


async def _recorded_versions(pool: Any, tables: list[str]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    async with pool.connection() as conn:
        for table in tables:
            cursor = await conn.execute(_VERSION_QUERIES[table])
            row = await cursor.fetchone()
            if row is None:
                found[table] = None
            elif isinstance(row, Mapping):
                found[table] = row["v"]
            else:
                found[table] = row[0]
    return found


async def setup_or_verify(
    component: str,
    setup: Callable[[], Awaitable[None]],
    pool: Any,
    expected: Mapping[str, int],
) -> None:
    """Run ``setup()``; without DDL rights, verify the schema is current instead."""
    try:
        await setup()
        return
    except Exception as exc:
        if not is_insufficient_privilege(exc):
            raise
        denied: BaseException = exc

    unknown = sorted(set(expected) - _MIGRATION_TABLES)
    if unknown:
        raise ValueError(f"unexpected LangGraph migration tables: {unknown}")

    tables = sorted(expected)
    try:
        found = await _recorded_versions(pool, tables)
    except Exception as exc:
        raise LangGraphSchemaNotReady(
            f"{component}: this database login may not create the LangGraph "
            f"tables and could not read their migration versions ({exc}). "
            f"Run `{OWNER_SETUP_COMMAND}` with the owner login."
        ) from exc

    behind = {
        table: (found.get(table), want)
        for table, want in expected.items()
        if found.get(table) is None or found[table] < want
    }
    if behind:
        detail = ", ".join(
            f"{table} at {have} (needs {want})"
            for table, (have, want) in sorted(behind.items())
        )
        raise LangGraphSchemaNotReady(
            f"{component}: this database login may not run LangGraph's schema "
            f"migrations and the schema is behind: {detail}. Run "
            f"`{OWNER_SETUP_COMMAND}` with the owner login, then restart."
        ) from denied

    logger.info(
        "%s: setup() needs DDL rights this login does not have; the schema "
        "already records the newest migrations (%s), continuing",
        component,
        ", ".join(f"{table}={found[table]}" for table in tables),
    )


async def sync_app_role(pool: Any, role: str) -> None:
    """Run the application role's privilege sync on ``pool`` (as its login).

    ``setup()`` may just have created the ``*_migrations`` tables, and they
    inherit the role's default privileges (DML). The sync makes them
    read-only again and grants the role every other new table. It runs on
    every owner setup, also when no Alembic revision was applied, so a
    deploy without a migration still re-syncs. Idempotent; a missing role
    is a ``NOTICE``, an unsafe one raises.
    """
    from src.core.app_db_role import sync_privileges_sql

    sql = sync_privileges_sql(role)
    async with pool.connection() as conn:
        # No parameters: psycopg sends the DO block as it is, so its "%"
        # placeholders are never read as bind parameters.
        await conn.execute(sql)
    logger.info("application role %s: privileges synced", role)


async def run_owner_setup() -> None:
    """Run both LangGraph ``setup()`` calls with the configured login.

    For the owner (migration) login only. No fallback: any error raises.
    When ``APP_DB_ROLE`` is set, the application role's privileges are
    synced afterwards (:func:`sync_app_role`).
    """
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from langgraph.store.postgres.aio import AsyncPostgresStore

    from src.core.app_db_role import role_from_env
    from src.services.agent._pool_utils import (
        close_shared_langgraph_pool,
        get_shared_langgraph_pool,
    )
    from src.services.agent.checkpointer import get_db_uri
    from src.services.agent.memory import _build_memory_index_config

    app_role = role_from_env()  # a bad name fails before any DDL
    pool = await get_shared_langgraph_pool(get_db_uri())
    try:
        await AsyncPostgresSaver(pool).setup()
        # Same index configuration as get_memory_store(), so the vector
        # migrations run when the application indexes memories.
        index_config = _build_memory_index_config()
        store = AsyncPostgresStore(pool, index=cast(Any, index_config))
        await store.setup()
        logger.info(
            "LangGraph checkpointer and store schema set up (indexed=%s)",
            index_config is not None,
        )
        if app_role:
            await sync_app_role(pool, app_role)
    finally:
        await close_shared_langgraph_pool()


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_owner_setup())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
