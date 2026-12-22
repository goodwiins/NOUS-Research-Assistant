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

The same for ``threads``, ``chat_messages`` and ``agent_runs``
(``tr02_tenant_rls_chat_runs``), whose rows pass when their workspace is tied
to the organization: switched off nothing changes and the plan has no
filter; switched on, an unfiltered read returns the organization's chains
plus public workspaces' and never another organization's private one; no
organization reads and deletes nothing; a cross-organization member and a
legacy personal workspace's owner are admitted, and a removed member is not;
cross-organization inserts and moves violate WITH CHECK while the same
organization's writes succeed.
"""

from __future__ import annotations

import uuid
from typing import Any, Iterator, Set

import pytest
from sqlalchemy import create_engine, event, insert, select, text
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


RLS_TABLES = ("documents", "threads", "chat_messages", "agent_runs")
CHAT_TABLES = ("threads", "chat_messages", "agent_runs")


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
        for table in RLS_TABLES:
            conn.exec_driver_sql(
                f'ALTER TABLE "{pg_schema}".{table} ENABLE ROW LEVEL SECURITY'
            )
            conn.exec_driver_sql(
                f'DROP POLICY IF EXISTS probe_full_access ON "{pg_schema}".{table}'
            )
            conn.exec_driver_sql(
                f'CREATE POLICY probe_full_access ON "{pg_schema}".{table} '
                f'AS PERMISSIVE FOR ALL TO "{role}" USING (true) WITH CHECK (true)'
            )
    _switch(pg_engines.sync, pg_schema)  # off, whatever an earlier test left
    try:
        yield role
    finally:
        with pg_engines.sync.begin() as conn:
            for table in RLS_TABLES:
                conn.exec_driver_sql(
                    f'DROP POLICY IF EXISTS probe_full_access ON "{pg_schema}".{table}'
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


# --- threads, chat_messages, agent_runs (tr02_tenant_rls_chat_runs) ---------
#
# Seed chains (conftest): ``a`` (org-a, private), ``b`` (org-b, private) and
# ``b-pub`` (org-b, public), each workspace -> conversation -> thread ->
# message. ``chat_runs`` adds one finished agent run per thread plus a
# threadless org-b run. The tie the policies check: a workspace is public,
# records the organization, or its owner or an active member belongs to it.


def _run(key: str) -> str:
    return str(sid(key))


RUN_KEYS = ("run-a", "run-b", "run-b-pub", "run-b-none")
CHAT_IDS = {
    "threads": {key: sid(f"{key}-thread") for key in ("a", "b", "b-pub")},
    "chat_messages": {key: sid(f"{key}-msg") for key in ("a", "b", "b-pub")},
}


def _keys(conn: Any, table: str, where: str = "") -> Set[str]:
    """Seed keys of the visible rows of ``table``, readable in a failure."""
    if table == "agent_runs":
        names = {_run(k): k for k in RUN_KEYS}
        rows = conn.exec_driver_sql(f"SELECT job_id FROM agent_runs {where}")
        return {names.get(str(r[0]), str(r[0])) for r in rows}
    names = {str(v): k for k, v in CHAT_IDS[table].items()}
    rows = conn.exec_driver_sql(f"SELECT id FROM {table} {where}")
    return {names.get(str(r[0]), str(r[0])) for r in rows}


def _visible(conn: Any) -> dict[str, Set[str]]:
    return {table: _keys(conn, table) for table in CHAT_TABLES}


@pytest.fixture
async def chat_runs(pg_db: AsyncSession, pg_seed: None) -> None:
    from src.models.agent_run import AgentRun

    for key, org, thread in (
        ("run-a", "org-a", "a-thread"),
        ("run-b", "org-b", "b-thread"),
        ("run-b-pub", "org-b", "b-pub-thread"),
        ("run-b-none", "org-b", None),
    ):
        owner = "user-a" if org == "org-a" else "user-b"
        pg_db.add(
            AgentRun(
                job_id=_run(key),
                organization_id=sid(org),
                user_id=sid(owner),
                thread_id=sid(thread) if thread else None,
                status="completed",
            )
        )
    await pg_db.commit()


ALL_CHAT = {
    "threads": {"a", "b", "b-pub"},
    "chat_messages": {"a", "b", "b-pub"},
    "agent_runs": set(RUN_KEYS),
}
# A public workspace shows org-a its threads and messages, never its runs.
ORG_A_CHAT = {
    "threads": {"a", "b-pub"},
    "chat_messages": {"a", "b-pub"},
    "agent_runs": {"run-a"},
}
ORG_B_CHAT = {
    "threads": {"b", "b-pub"},
    "chat_messages": {"b", "b-pub"},
    "agent_runs": {"run-b", "run-b-pub", "run-b-none"},
}
NOTHING = {table: set() for table in CHAT_TABLES}


@pytest.mark.parametrize("table", CHAT_TABLES)
def test_chat_tables_switched_off_see_every_row_and_plan_has_no_filter(
    pg_engines: PgEngines, rls_role: str, chat_runs: None, table: str
) -> None:
    with pg_engines.sync.begin() as conn:
        _as(conn, rls_role)  # no organization at all
        assert _keys(conn, table) == ALL_CHAT[table]
        plan = "\n".join(
            row[0]
            for row in conn.exec_driver_sql(
                f"EXPLAIN (COSTS OFF) SELECT * FROM {table}"
            )
        )
    # Off, the policy folds to true before its subqueries are planned.
    assert (
        "Filter" not in plan and "InitPlan" not in plan and "SubPlan" not in plan
    ), plan


def test_chat_tables_switched_on_return_only_rows_tied_to_the_organization(
    pg_engines: PgEngines, pg_schema: str, rls_role: str, chat_runs: None
) -> None:
    _switch(pg_engines.sync, pg_schema, *CHAT_TABLES)
    with pg_engines.sync.begin() as conn:
        _as(conn, rls_role, org=ORG_A)
        # Own chain plus org-b's public workspace; never org-b's private one.
        assert _visible(conn) == ORG_A_CHAT
        assert _keys(conn, "threads", f"WHERE id = '{sid('b-thread')}'") == set()
    with pg_engines.sync.begin() as conn:
        _as(conn, rls_role, org=ORG_B)
        assert _visible(conn) == ORG_B_CHAT
    with pg_engines.sync.begin() as conn:
        _as(conn, rls_role, exempt="on")
        assert _visible(conn) == ALL_CHAT
    with pg_engines.sync.begin() as conn:
        assert _visible(conn) == ALL_CHAT  # the table owner bypasses RLS


def test_chat_tables_switched_on_no_organization_reads_and_writes_nothing(
    pg_engines: PgEngines, pg_schema: str, rls_role: str, chat_runs: None
) -> None:
    _switch(pg_engines.sync, pg_schema, *CHAT_TABLES)
    with pg_engines.sync.begin() as conn:
        _as(conn, rls_role)
        # Not even the public workspace: public admits any organization, not none.
        assert _visible(conn) == NOTHING
        for table in CHAT_TABLES:
            assert conn.exec_driver_sql(f"DELETE FROM {table}").rowcount == 0
        assert conn.exec_driver_sql("UPDATE threads SET title = title").rowcount == 0


def test_cross_organization_member_and_legacy_owner_are_admitted(
    pg_engines: PgEngines, pg_schema: str, rls_role: str, chat_runs: None
) -> None:
    """The membership and owner arms: the app's cross-org access survives."""
    _switch(pg_engines.sync, pg_schema, *CHAT_TABLES)
    with pg_engines.sync.begin() as conn:  # as the owner: A joins B's workspace
        conn.exec_driver_sql(
            "INSERT INTO workspace_members (id, workspace_id, user_id, role, "
            "joined_at, created_at, updated_at, is_deleted) VALUES "
            f"('{sid('member-b-a')}', '{sid('b-ws')}', '{sid('user-a')}', "
            "'editor', now(), now(), now(), false)"
        )
        # a-ws becomes a legacy personal workspace: no organization, no members.
        conn.exec_driver_sql(
            f"UPDATE workspaces SET organization_id = NULL WHERE id = '{sid('a-ws')}'"
        )
        conn.exec_driver_sql(
            f"DELETE FROM workspace_members WHERE workspace_id = '{sid('a-ws')}'"
        )
    with pg_engines.sync.begin() as conn:
        _as(conn, rls_role, org=ORG_A)
        assert _visible(conn) == {
            "threads": {"a", "b", "b-pub"},
            "chat_messages": {"a", "b", "b-pub"},
            # run-b (org-b) is seen through its thread: the single-writer and
            # branch guards read a shared thread's runs whoever started them.
            # run-b-pub stays hidden: A is no member there, only a reader.
            "agent_runs": {"run-a", "run-b"},
        }
    with pg_engines.sync.begin() as conn:
        _as(conn, rls_role, org=ORG_B)
        # B keeps its own chain; A's personal workspace is A's alone.
        assert _visible(conn) == ORG_B_CHAT
    with pg_engines.sync.begin() as conn:  # removing A (soft delete) revokes it
        conn.exec_driver_sql(
            f"UPDATE workspace_members SET is_deleted = true "
            f"WHERE id = '{sid('member-b-a')}'"
        )
    with pg_engines.sync.begin() as conn:
        _as(conn, rls_role, org=ORG_A)
        assert _visible(conn) == ORG_A_CHAT


def _new_thread(conversation: str) -> Any:
    from src.models import Thread

    return insert(Thread.__table__).values(
        id=uuid.uuid4(), conversation_id=sid(conversation)
    )


def _new_message(thread: Any) -> Any:
    from src.models import ChatMessage, MessageRole

    return insert(ChatMessage.__table__).values(
        id=uuid.uuid4(), thread_id=thread, role=MessageRole.USER, content="x"
    )


def _new_run(org: str, thread: Any, status: str = "completed") -> Any:
    from src.models.agent_run import AgentRun

    return insert(AgentRun.__table__).values(
        job_id=str(uuid.uuid4()), organization_id=org, thread_id=thread, status=status
    )


CROSS_ORG_WRITES = {
    # A message into org-b's private thread.
    "message-insert": lambda: _new_message(sid("b-thread")),
    # A's own message moved into org-b's private thread.
    "message-move": lambda: text(
        f"UPDATE chat_messages SET thread_id = '{sid('b-thread')}' "
        f"WHERE id = '{sid('a-msg')}'"
    ),
    # A thread into org-b's private conversation.
    "thread-insert": lambda: _new_thread("b-conv"),
    # A run for org-b on org-b's private thread.
    "run-insert": lambda: _new_run(ORG_B, sid("b-thread")),
    # A's run handed to org-b and moved onto org-b's private thread.
    "run-move": lambda: text(
        f"UPDATE agent_runs SET organization_id = '{ORG_B}', "
        f"thread_id = '{sid('b-thread')}' WHERE job_id = '{_run('run-a')}'"
    ),
}


@pytest.mark.parametrize("write", sorted(CROSS_ORG_WRITES))
def test_chat_tables_with_check_refuses_cross_organization_writes(
    pg_engines: PgEngines,
    pg_schema: str,
    rls_role: str,
    chat_runs: None,
    write: str,
) -> None:
    _switch(pg_engines.sync, pg_schema, *CHAT_TABLES)
    with pytest.raises(ProgrammingError, match="row-level security"):
        with pg_engines.sync.begin() as conn:
            _as(conn, rls_role, org=ORG_A)
            conn.execute(CROSS_ORG_WRITES[write]())


def test_chat_tables_same_organization_writes_are_allowed(
    pg_engines: PgEngines, pg_schema: str, rls_role: str, chat_runs: None
) -> None:
    """The positive control for the refusals above, under the same switch."""
    _switch(pg_engines.sync, pg_schema, *CHAT_TABLES)
    with pg_engines.sync.begin() as conn:
        _as(conn, rls_role, org=ORG_A)
        thread = conn.execute(_new_thread("a-conv").returning(text("id"))).scalar_one()
        message = conn.execute(_new_message(thread).returning(text("id"))).scalar_one()
        run = conn.execute(
            _new_run(ORG_A, thread, status="running").returning(text("job_id"))
        ).scalar_one()
        updated = conn.exec_driver_sql(
            f"UPDATE agent_runs SET status = 'completed' WHERE job_id = '{run}'"
        )
        assert updated.rowcount == 1
        deleted = conn.exec_driver_sql(
            f"DELETE FROM chat_messages WHERE id = '{message}'"
        )
        assert deleted.rowcount == 1


async def test_chat_tables_through_the_backend_mechanism(
    pg_engines: PgEngines,
    pg_schema: str,
    rls_role: str,
    chat_runs: None,
    tenant_listener: None,
) -> None:
    from src.models import ChatMessage, Thread
    from src.models.agent_run import AgentRun

    _switch(pg_engines.sync, pg_schema, *CHAT_TABLES)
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
        dbapi_conn.commit()

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def visible(session: AsyncSession) -> dict[str, int]:
        return {
            "threads": len((await session.scalars(select(Thread.id))).all()),
            "chat_messages": len((await session.scalars(select(ChatMessage.id))).all()),
            "agent_runs": len((await session.scalars(select(AgentRun.job_id))).all()),
        }

    try:
        with tenant_rls.db_tenant_scope(ORG_A):
            async with factory() as session:
                assert await visible(session) == {
                    t: len(v) for t, v in ORG_A_CHAT.items()
                }
        async with factory() as session:  # same pooled connection, no scope
            assert await visible(session) == {t: 0 for t in CHAT_TABLES}
        with tenant_rls.tenant_rls_exempt("test: cross-tenant read"):
            async with factory() as session:
                assert await visible(session) == {
                    t: len(v) for t, v in ALL_CHAT.items()
                }
    finally:
        await engine.dispose()
