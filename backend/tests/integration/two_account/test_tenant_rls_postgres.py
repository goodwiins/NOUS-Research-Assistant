"""GOO-455: organization row-level security on ``documents``, on PostgreSQL.

Skips unless ``TWO_ACCOUNT_PG_TEST_DATABASE_URL`` names a disposable database
(CI sets it and rejects a skipped run). Uses the two-account seed in a
throwaway schema: org-a owns ``a-doc`` and ``a-doc-2``; org-b owns ``b-doc``,
``b-pub-doc`` and ``a-old-org-doc``.

A throwaway role without ``BYPASSRLS`` stands in for the GOO-454 application
role: it gets DML on the schema and the permissive ``USING (true)`` base
policy, exactly what ``src/core/app_db_role.py`` gives ``nous_app``. The
tenant SQL is the production builder's (``src/core/tenant_rls_sql.py``), in
the test schema. What the tests prove, as that role:

* switched off, every row is visible and the plan carries no filter at all
  (the policy folds away);
* switched on, a query with no ``organization_id`` filter returns only the
  transaction's organization; no organization returns and updates nothing;
  moving a row to another organization violates the WITH CHECK clause; an
  exemption sees every row; the table owner still bypasses;
* the setting is transaction-local: the next transaction on the same pooled
  connection has none;
* end to end through ``src.core.tenant_rls``: an ``AsyncSession`` inside
  ``db_tenant_scope`` is scoped on every transaction, after a commit too, and
  the next session on the same pooled connection is not.
"""

from __future__ import annotations

import uuid
from typing import Any, Iterator, Set

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import QueuePool

from src.core import tenant_rls, tenant_rls_sql
from src.models import Document
from tests.integration.two_account.conftest import PgEngines, pg_url, sid

pytestmark = [pytest.mark.integration, pytest.mark.requires_postgres]

ORG_A_DOCS = {sid("a-doc"), sid("a-doc-2")}
ALL_DOCS = ORG_A_DOCS | {sid("b-doc"), sid("b-pub-doc"), sid("a-old-org-doc")}
ORG_A = str(sid("org-a"))
ORG_B = str(sid("org-b"))


def _switch(engine: Engine, schema: str, *tables: str) -> None:
    with engine.begin() as conn:
        conn.exec_driver_sql(tenant_rls_sql.switch_function_sql(tables, schema))


@pytest.fixture
def rls_role(pg_engines: PgEngines, pg_seed: None, pg_schema: str) -> Iterator[str]:
    """A non-owner role without BYPASSRLS, plus the tenant SQL in the schema."""
    role = f"goo455_probe_{uuid.uuid4().hex[:10]}"
    with pg_engines.sync.begin() as conn:
        conn.exec_driver_sql(
            f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS NOINHERIT'
        )
        conn.exec_driver_sql(f'GRANT USAGE ON SCHEMA "{pg_schema}" TO "{role}"')
        conn.exec_driver_sql(
            f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA "{pg_schema}" TO "{role}"'
        )
        for statement in tenant_rls_sql.install_sql(pg_schema):
            conn.exec_driver_sql(statement)
        conn.exec_driver_sql(
            f'ALTER TABLE "{pg_schema}".documents ENABLE ROW LEVEL SECURITY'
        )
        conn.exec_driver_sql(
            f'DROP POLICY IF EXISTS probe_full_access ON "{pg_schema}".documents'
        )
        conn.exec_driver_sql(
            f'CREATE POLICY probe_full_access ON "{pg_schema}".documents '
            f'AS PERMISSIVE FOR ALL TO "{role}" USING (true) WITH CHECK (true)'
        )
    _switch(pg_engines.sync, pg_schema)  # off, whatever an earlier test left
    try:
        yield role
    finally:
        with pg_engines.sync.begin() as conn:
            conn.exec_driver_sql(
                f'DROP POLICY IF EXISTS probe_full_access ON "{pg_schema}".documents'
            )
            conn.exec_driver_sql(f'DROP OWNED BY "{role}"')
            conn.exec_driver_sql(f'DROP ROLE "{role}"')


def _ids(conn: Any, sql: str = "SELECT id FROM documents") -> Set[uuid.UUID]:
    return {uuid.UUID(str(row[0])) for row in conn.exec_driver_sql(sql)}


def _as(conn: Any, role: str, org: str = "", exempt: str = "") -> None:
    conn.exec_driver_sql(f'SET LOCAL ROLE "{role}"')
    conn.execute(
        text(
            "SELECT set_config('app.org_id', :o, true), "
            "set_config('app.tenant_exempt', :e, true)"
        ),
        {"o": org, "e": exempt},
    )


def test_switched_off_role_sees_every_row_and_plan_has_no_filter(
    pg_engines: PgEngines, pg_schema: str, rls_role: str
) -> None:
    with pg_engines.sync.begin() as conn:
        _as(conn, rls_role)
        assert _ids(conn) == ALL_DOCS
        plan = "\n".join(
            row[0]
            for row in conn.exec_driver_sql(
                "EXPLAIN (COSTS OFF) SELECT * FROM documents"
            )
        )
    # The restrictive policy folds to true and the permissive base is true:
    # no row filter, no subplan, the plan the owner gets.
    assert (
        "Filter" not in plan and "InitPlan" not in plan and "SubPlan" not in plan
    ), plan


def test_switched_on_missing_filter_returns_only_own_organization(
    pg_engines: PgEngines, pg_schema: str, rls_role: str
) -> None:
    _switch(pg_engines.sync, pg_schema, "documents")
    with pg_engines.sync.begin() as conn:
        _as(conn, rls_role, org=ORG_A)
        assert _ids(conn) == ORG_A_DOCS
        # A filter for the foreign organization finds nothing either.
        assert (
            _ids(conn, f"SELECT id FROM documents WHERE organization_id = '{ORG_B}'")
            == set()
        )
    with pg_engines.sync.begin() as conn:
        _as(conn, rls_role, org=ORG_B)
        assert _ids(conn) == ALL_DOCS - ORG_A_DOCS


def test_switched_on_no_organization_reads_and_writes_nothing(
    pg_engines: PgEngines, pg_schema: str, rls_role: str
) -> None:
    _switch(pg_engines.sync, pg_schema, "documents")
    with pg_engines.sync.begin() as conn:
        _as(conn, rls_role)
        assert _ids(conn) == set()
        updated = conn.exec_driver_sql("UPDATE documents SET title = title")
        assert updated.rowcount == 0
        deleted = conn.exec_driver_sql("DELETE FROM documents")
        assert deleted.rowcount == 0


def test_switched_on_with_check_refuses_moving_a_row_out(
    pg_engines: PgEngines, pg_schema: str, rls_role: str
) -> None:
    _switch(pg_engines.sync, pg_schema, "documents")
    with pytest.raises(ProgrammingError, match="row-level security"):
        with pg_engines.sync.begin() as conn:
            _as(conn, rls_role, org=ORG_A)
            conn.exec_driver_sql(
                f"UPDATE documents SET organization_id = '{ORG_B}' "
                f"WHERE id = '{sid('a-doc')}'"
            )


def test_switched_on_exemption_and_owner_see_every_row(
    pg_engines: PgEngines, pg_schema: str, rls_role: str
) -> None:
    _switch(pg_engines.sync, pg_schema, "documents")
    with pg_engines.sync.begin() as conn:
        _as(conn, rls_role, exempt="on")
        assert _ids(conn) == ALL_DOCS
    with pg_engines.sync.begin() as conn:
        assert _ids(conn) == ALL_DOCS  # the table owner bypasses RLS


def _role_engine(schema: str, role: str) -> Engine:
    engine = create_engine(
        pg_url("psycopg2"),
        poolclass=QueuePool,
        pool_size=1,
        max_overflow=0,
        connect_args={"options": f"-csearch_path={schema}"},
    )

    @event.listens_for(engine, "connect")
    def _set_role(dbapi_conn: Any, _record: Any) -> None:
        with dbapi_conn.cursor() as cur:
            cur.execute(f'SET ROLE "{role}"')
        dbapi_conn.commit()

    return engine


def test_setting_does_not_outlive_its_transaction_on_a_pooled_connection(
    pg_engines: PgEngines, pg_schema: str, rls_role: str
) -> None:
    _switch(pg_engines.sync, pg_schema, "documents")
    engine = _role_engine(pg_schema, rls_role)
    try:
        with engine.connect() as conn:
            backend_pid = conn.exec_driver_sql("SELECT pg_backend_pid()").scalar()
            conn.execute(
                text("SELECT set_config('app.org_id', :o, true)"), {"o": ORG_A}
            )
            assert _ids(conn) == ORG_A_DOCS
            conn.commit()
            # Same transaction-less connection, next transaction: no org.
            assert (
                conn.exec_driver_sql(
                    "SELECT coalesce(current_setting('app.org_id', true), '')"
                ).scalar()
                == ""
            )
            assert _ids(conn) == set()
            conn.rollback()
        # The next checkout gets the same server connection, still empty.
        with engine.connect() as conn:
            assert (
                conn.exec_driver_sql("SELECT pg_backend_pid()").scalar() == backend_pid
            )
            assert _ids(conn) == set()
    finally:
        engine.dispose()


@pytest.fixture
def tenant_listener() -> Iterator[None]:
    was = tenant_rls.is_installed()
    tenant_rls.install(True)
    try:
        yield
    finally:
        if not was:
            tenant_rls.uninstall()


async def test_async_sessions_through_the_backend_mechanism(
    pg_engines: PgEngines, pg_schema: str, rls_role: str, tenant_listener: None
) -> None:
    _switch(pg_engines.sync, pg_schema, "documents")
    engine = create_async_engine(
        pg_url("asyncpg"),
        pool_size=1,
        max_overflow=0,
        connect_args={"server_settings": {"search_path": pg_schema}},
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _set_role(dbapi_conn: Any, _record: Any) -> None:
        cur = dbapi_conn.cursor()
        cur.execute(f'SET ROLE "{rls_role}"')
        cur.close()
        dbapi_conn.commit()  # session-level from here on, never rolled back

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def visible(session: AsyncSession) -> Set[uuid.UUID]:
        return {uuid.UUID(str(i)) for i in (await session.scalars(select(Document.id)))}

    try:
        with tenant_rls.db_tenant_scope(ORG_A):
            async with factory() as session:
                assert await visible(session) == ORG_A_DOCS
                await session.commit()
                assert await visible(session) == ORG_A_DOCS  # re-told after commit
        async with factory() as session:  # same pooled connection, no scope
            assert await visible(session) == set()
        with tenant_rls.tenant_rls_exempt("test: cross-tenant read"):
            async with factory() as session:
                assert await visible(session) == ALL_DOCS
    finally:
        await engine.dispose()
