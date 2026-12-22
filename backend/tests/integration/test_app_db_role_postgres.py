"""GOO-454: the application role's sync SQL against a real PostgreSQL.

``tests/unit/core/test_app_db_role.py`` reads the generated SQL; this suite
runs it. Each test builds a scratch database with a small schema owned by the
connecting (owner) login, plus scratch roles, and drops all of them in a
``finally``. Pinned here:

- a role that is a member, directly or through another role, of any role
  with SUPERUSER, BYPASSRLS, CREATEROLE, CREATEDB or REPLICATION is refused,
  whatever that role is called (Supabase's ``service_role`` has BYPASSRLS);
- the named-role check skips roles that do not exist (``rds_superuser``
  outside RDS) instead of erroring;
- a LangGraph ``*_migrations`` table created after a sync inherits the
  role's default DML grants, and the next sync makes it read-only (SELECT
  kept), through the same psycopg pool call the owner setup
  (``src.services.agent.langgraph_schema.sync_app_role``) makes.

Uses the two-account PostgreSQL lane: skips unless
``TWO_ACCOUNT_PG_TEST_DATABASE_URL`` names a disposable server whose user may
``CREATE DATABASE`` and ``CREATE ROLE`` (CI's ``test`` superuser; the step
rejects a skipped run). Focused command:
``TWO_ACCOUNT_PG_TEST_DATABASE_URL=... pytest
backend/tests/integration/test_app_db_role_postgres.py -c backend/pytest.ini
-m integration``.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from src.core.app_db_role import create_role_sql, sync_privileges_sql
from src.services.agent.langgraph_schema import sync_app_role
from tests.integration.two_account.conftest import pg_url

pytestmark = [pytest.mark.integration, pytest.mark.requires_postgres]


def _admin_engine(database: str | None = None) -> Engine:
    url = make_url(pg_url("psycopg2"))
    if database is not None:
        url = url.set(database=database)
    return create_engine(url, poolclass=NullPool, isolation_level="AUTOCOMMIT")


def _run(engine: Engine, sql: str) -> None:
    # text() and no parameters, as alembic/env.py runs the sync.
    with engine.connect() as connection:
        connection.execute(text(sql))


def _scalar(engine: Engine, sql: str, **params: str) -> object:
    with engine.connect() as connection:
        return connection.execute(text(sql), params).scalar()


@dataclass
class Scratch:
    database: str
    engine: Engine
    app_role: str
    extra_roles: list[str]

    def role(self, suffix: str, attributes: str = "") -> str:
        name = f"goo454_{suffix}_{uuid4().hex[:8]}"
        _run(self.engine, f"CREATE ROLE {name} NOLOGIN {attributes}")
        self.extra_roles.append(name)
        return name

    def sync(self) -> None:
        _run(self.engine, sync_privileges_sql(self.app_role))

    def has_privilege(self, table: str, privilege: str) -> bool:
        return bool(
            _scalar(
                self.engine,
                "SELECT has_table_privilege(:role, :table, :privilege)",
                role=self.app_role,
                table=f"public.{table}",
                privilege=privilege,
            )
        )


@pytest.fixture
def scratch() -> Iterator[Scratch]:
    database = f"goo454_{uuid4().hex[:12]}"
    app_role = f"goo454_app_{uuid4().hex[:8]}"
    admin = _admin_engine()
    _run(admin, f'CREATE DATABASE "{database}"')
    engine = _admin_engine(database)
    state = Scratch(database, engine, app_role, [])
    try:
        _run(engine, "REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        _run(
            engine,
            "CREATE TABLE public.widgets (id int PRIMARY KEY);"
            "ALTER TABLE public.widgets ENABLE ROW LEVEL SECURITY;"
            "CREATE TABLE public.alembic_version (version_num varchar(64));",
        )
        _run(engine, create_role_sql(app_role))
        yield state
    finally:
        engine.dispose()
        try:
            _run(admin, f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
            for role in [app_role, *reversed(state.extra_roles)]:
                _run(admin, f"DROP ROLE IF EXISTS {role}")
        finally:
            admin.dispose()


def test_sync_grants_dml_and_a_policy_without_rds_superuser(scratch: Scratch) -> None:
    # CI's PostgreSQL has no rds_superuser: the named-role check must skip it.
    assert _scalar(scratch.engine, "SELECT to_regrole('rds_superuser')") is None
    scratch.sync()
    assert scratch.has_privilege("widgets", "INSERT")
    assert scratch.has_privilege("alembic_version", "SELECT")
    assert not scratch.has_privilege("alembic_version", "INSERT")
    policies = _scalar(
        scratch.engine,
        "SELECT count(*) FROM pg_policy WHERE polrelid = 'public.widgets'::regclass "
        "AND polname = :name",
        name=f"{scratch.app_role}_full_access",
    )
    assert policies == 1
    scratch.sync()  # idempotent


@pytest.mark.parametrize(
    "attribute", ["BYPASSRLS", "CREATEDB", "CREATEROLE", "SUPERUSER", "REPLICATION"]
)
def test_member_of_any_privileged_role_is_refused(
    scratch: Scratch, attribute: str
) -> None:
    privileged = scratch.role("svc", attribute)
    _run(scratch.engine, f"GRANT {privileged} TO {scratch.app_role}")
    with pytest.raises(DBAPIError, match=f"is a member of {privileged}"):
        scratch.sync()
    assert not scratch.has_privilege("widgets", "INSERT")


def test_indirect_member_of_a_privileged_role_is_refused(scratch: Scratch) -> None:
    privileged = scratch.role("svc", "BYPASSRLS")
    middle = scratch.role("mid")
    _run(scratch.engine, f"GRANT {privileged} TO {middle}")
    _run(scratch.engine, f"GRANT {middle} TO {scratch.app_role}")
    with pytest.raises(DBAPIError, match=f"is a member of {privileged}"):
        scratch.sync()


def test_member_of_a_plain_role_is_accepted(scratch: Scratch) -> None:
    plain = scratch.role("plain")
    _run(scratch.engine, f"GRANT {plain} TO {scratch.app_role}")
    scratch.sync()
    assert scratch.has_privilege("widgets", "INSERT")


async def test_migration_tables_created_after_a_sync_become_read_only(
    scratch: Scratch,
) -> None:
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool

    scratch.sync()
    # What LangGraph's setup() does after the alembic sync: create its
    # bookkeeping tables as the owner. They inherit the default privileges.
    _run(
        scratch.engine,
        "CREATE TABLE public.checkpoint_migrations (v int PRIMARY KEY);"
        "CREATE TABLE public.store_migrations (v int PRIMARY KEY);"
        "CREATE TABLE public.checkpoints (id int PRIMARY KEY);",
    )
    for table in ("checkpoint_migrations", "store_migrations"):
        assert scratch.has_privilege(table, "INSERT"), table

    # The owner setup's sync, through the pool settings LangGraph uses.
    conninfo = (
        make_url(pg_url("psycopg2"))
        .set(drivername="postgresql", database=scratch.database)
        .render_as_string(hide_password=False)
    )
    pool = AsyncConnectionPool(
        conninfo,
        min_size=1,
        max_size=1,
        open=False,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
    )
    await pool.open()
    try:
        await sync_app_role(pool, scratch.app_role)
    finally:
        await pool.close()

    for table in ("checkpoint_migrations", "store_migrations"):
        assert scratch.has_privilege(table, "SELECT"), table
        for privilege in ("INSERT", "UPDATE", "DELETE"):
            assert not scratch.has_privilege(table, privilege), (table, privilege)
    # LangGraph's data tables keep DML.
    assert scratch.has_privilege("checkpoints", "INSERT")
