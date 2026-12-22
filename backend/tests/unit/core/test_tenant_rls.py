"""Per-transaction tenant context for row-level security (GOO-455).

None of these tests connects to PostgreSQL. SQLite stands in for the
connection: a Python ``set_config`` function records what each transaction
was told, and the listener's dialect gate is widened to SQLite for the test.
What they pin:

* off by default: no listener, so not one statement changes;
* on: every transaction of every session (sync, async, ``get_db``,
  ``tool_session``, again after a commit) starts with
  ``set_config('app.org_id', <org>, true)`` and
  ``set_config('app.tenant_exempt', <on|''>, true)``; ``true`` makes both
  transaction-local, so PostgreSQL clears them at COMMIT/ROLLBACK;
* no scope means empty values (the policy then denies);
* scopes nest and reset, exemptions need a reason, ContextVars reach executor
  threads only through ``run_in_current_context``;
* the tenancy middleware's context manager enters the database scope.

The PostgreSQL proof (policy denies, pooled connection does not leak) is
``tests/integration/two_account/test_tenant_rls_postgres.py``.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, AsyncGenerator, Dict, Iterator, List, Tuple, cast

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from src.core import tenant_rls
from src.core.tenant_rls import (
    current_db_tenant_scope,
    db_tenant_scope,
    enabled_from_env,
    org_id_or_none,
    run_in_current_context,
    tenant_rls_exempt,
    tenant_settings,
)

pytestmark = pytest.mark.unit

ORG_A = str(uuid.UUID("aaaaaaaa-0000-4000-8000-000000000001"))
ORG_B = str(uuid.UUID("bbbbbbbb-0000-4000-8000-000000000002"))

Call = Tuple[str, str, int]


@pytest.fixture
def listener_state() -> Iterator[None]:
    was = tenant_rls.is_installed()
    tenant_rls.uninstall()
    try:
        yield
    finally:
        tenant_rls.uninstall()
        if was:
            tenant_rls.install(True)


@pytest.fixture
def sqlite_dialect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tenant_rls, "_DIALECTS", frozenset({"postgresql", "sqlite"}))


def _recording_sync_engine(calls: List[Call]) -> Engine:
    engine = create_engine("sqlite://", poolclass=StaticPool)

    @event.listens_for(engine, "connect")
    def _register(dbapi_conn: Any, _record: Any) -> None:
        def set_config(name: str, value: str, is_local: int) -> str:
            calls.append((name, value, is_local))
            return value

        dbapi_conn.create_function("set_config", 3, set_config)

    return engine


def _recording_async_engine(calls: List[Call]) -> AsyncEngine:
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _register(dbapi_conn: Any, _record: Any) -> None:
        def set_config(name: str, value: str, is_local: int) -> str:
            calls.append((name, value, is_local))
            return value

        dbapi_conn.create_function("set_config", 3, set_config)

    return engine


def _pairs(calls: List[Call]) -> List[Tuple[str, str]]:
    """(org, exempt) per transaction, checking both are transaction-local."""
    assert len(calls) % 2 == 0, calls
    out = []
    for org_call, exempt_call in zip(calls[::2], calls[1::2]):
        assert org_call[0] == "app.org_id" and exempt_call[0] == "app.tenant_exempt"
        assert org_call[2] == 1 and exempt_call[2] == 1, "must be set_config(..., true)"
        out.append((org_call[1], exempt_call[1]))
    return out


# --- switch -----------------------------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [
        (None, False),
        ("", False),
        ("0", False),
        ("false", False),
        ("no", False),
        ("1", True),
        ("true", True),
        (" TRUE ", True),
        ("on", True),
    ],
)
def test_enabled_from_env(value: str | None, expected: bool) -> None:
    env = {} if value is None else {tenant_rls.ENABLED_ENV: value}
    assert enabled_from_env(env) is expected


def test_off_installs_nothing_and_changes_no_statement(
    listener_state: None, sqlite_dialect: None
) -> None:
    assert tenant_rls.install(False) is False
    assert not tenant_rls.is_installed()
    calls: List[Call] = []
    statements: List[str] = []
    engine = _recording_sync_engine(calls)

    @event.listens_for(engine, "before_cursor_execute")
    def _capture(_c: Any, _cur: Any, statement: str, *_a: Any) -> None:
        statements.append(statement)

    with db_tenant_scope(ORG_A), Session(engine) as session:
        session.execute(text("SELECT 1"))
        session.commit()
    assert calls == []
    assert statements == ["SELECT 1"]


def test_install_is_idempotent(listener_state: None) -> None:
    assert tenant_rls.install(True) is True
    assert tenant_rls.install(True) is True
    assert tenant_rls.is_installed()
    tenant_rls.uninstall()
    assert not tenant_rls.is_installed()


def test_database_module_installs_only_when_enabled() -> None:
    # The test environment does not set DB_TENANT_CONTEXT_ENABLED, so
    # importing the application's database module installed nothing.
    import src.core.database  # noqa: F401

    assert not enabled_from_env()
    assert not tenant_rls.is_installed()


# --- scopes -----------------------------------------------------------------


def test_no_scope_means_empty_settings() -> None:
    assert current_db_tenant_scope() is None
    assert tenant_settings() == {"org_id": "", "exempt": ""}


def test_scope_sets_and_resets() -> None:
    with db_tenant_scope(uuid.UUID(ORG_A)):
        assert tenant_settings() == {"org_id": ORG_A, "exempt": ""}
        with db_tenant_scope(ORG_B.upper()):
            assert tenant_settings() == {"org_id": ORG_B, "exempt": ""}
        with tenant_rls_exempt("test: sweep"):
            assert tenant_settings() == {"org_id": "", "exempt": "on"}
        assert tenant_settings()["org_id"] == ORG_A
    assert current_db_tenant_scope() is None


def test_explicit_no_organization_scope_overrides_an_exemption() -> None:
    with tenant_rls_exempt("outer"), db_tenant_scope(None):
        assert tenant_settings() == {"org_id": "", "exempt": ""}


def test_scope_resets_on_exception() -> None:
    with pytest.raises(RuntimeError):
        with db_tenant_scope(ORG_A):
            raise RuntimeError("boom")
    assert current_db_tenant_scope() is None


@pytest.mark.parametrize("bad", ["org-123", "None", 12, "aaaa"])
def test_scope_refuses_a_non_uuid(bad: Any) -> None:
    with pytest.raises(ValueError):
        with db_tenant_scope(bad):
            pass
    assert org_id_or_none(bad) is None


@pytest.mark.parametrize("reason", ["", "   ", None])
def test_exemption_needs_a_reason(reason: Any) -> None:
    with pytest.raises(ValueError):
        with tenant_rls_exempt(reason):
            pass
    assert current_db_tenant_scope() is None


def test_reset_from_another_context_clears_instead_of_leaking() -> None:
    import contextvars

    token_holder = {}

    def enter() -> None:
        token_holder["t"] = tenant_rls.enter_tenant_rls_exempt("elsewhere")

    contextvars.copy_context().run(enter)
    with tenant_rls_exempt("here"):
        tenant_rls.reset_db_tenant_scope(token_holder["t"])
        assert current_db_tenant_scope() is None


# --- every transaction ------------------------------------------------------


def test_every_sync_transaction_sets_local_tenant_settings(
    listener_state: None, sqlite_dialect: None
) -> None:
    tenant_rls.install(True)
    calls: List[Call] = []
    engine = _recording_sync_engine(calls)
    factory = sessionmaker(bind=engine)

    with db_tenant_scope(ORG_A):
        with factory() as session:
            session.execute(text("SELECT 1"))
            session.commit()
            # The session begins a new transaction after the commit: it is
            # told again, so a commit inside a request never drops the scope.
            session.execute(text("SELECT 1"))
            session.rollback()
            session.execute(text("SELECT 1"))
    with tenant_rls_exempt("test: cross-tenant job"), factory() as session:
        session.execute(text("SELECT 1"))
    # The next user of the same pooled connection, with no scope.
    with factory() as session:
        session.execute(text("SELECT 1"))

    assert _pairs(calls) == [
        (ORG_A, ""),
        (ORG_A, ""),
        (ORG_A, ""),
        ("", "on"),
        ("", ""),
    ]


def test_scope_is_read_when_the_transaction_begins(
    listener_state: None, sqlite_dialect: None
) -> None:
    tenant_rls.install(True)
    calls: List[Call] = []
    engine = _recording_sync_engine(calls)
    with Session(engine) as session:
        session.execute(text("SELECT 1"))
        with db_tenant_scope(ORG_A):
            session.execute(text("SELECT 1"))  # same transaction: not re-told
            session.commit()
            session.execute(text("SELECT 1"))
    assert _pairs(calls) == [("", ""), (ORG_A, "")]


def test_non_postgres_dialects_are_left_alone(listener_state: None) -> None:
    tenant_rls.install(True)
    calls: List[Call] = []
    engine = _recording_sync_engine(calls)
    with db_tenant_scope(ORG_A), Session(engine) as session:
        session.execute(text("SELECT 1"))
    assert calls == []


@pytest.mark.asyncio
async def test_async_sessions_get_db_and_tool_session(
    listener_state: None, sqlite_dialect: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.core import database
    from src.services.agent.tool_session import tool_session

    tenant_rls.install(True)
    calls: List[Call] = []
    engine = _recording_async_engine(calls)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(database, "AsyncSessionLocal", factory)

    with db_tenant_scope(ORG_A):
        agen = cast(AsyncGenerator[AsyncSession, None], database.get_db())
        db = await agen.__anext__()
        await db.execute(text("SELECT 1"))
        await db.commit()
        await db.execute(text("SELECT 1"))
        await agen.aclose()

    with db_tenant_scope(ORG_B):
        async with tool_session() as session:
            await session.execute(text("SELECT 1"))

        # A task spawned inside the scope inherits it.
        async def child() -> None:
            async with factory() as session:
                await session.execute(text("SELECT 1"))

        await asyncio.create_task(child())

    async with factory() as session:
        await session.execute(text("SELECT 1"))
    await engine.dispose()

    assert _pairs(calls) == [
        (ORG_A, ""),
        (ORG_A, ""),
        (ORG_B, ""),
        (ORG_B, ""),
        ("", ""),
    ]


_UNRELATED: contextvars.ContextVar[str] = contextvars.ContextVar(
    "goo455_unrelated", default="worker-default"
)


def _seen_in_worker() -> Tuple[Dict[str, str], str]:
    return tenant_settings(), _UNRELATED.get()


def test_executor_threads_carry_the_scope_when_installed(listener_state: None) -> None:
    tenant_rls.install(True)
    token = _UNRELATED.set("caller")
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with db_tenant_scope(ORG_A):
                bare = pool.submit(_seen_in_worker).result()
                carried = pool.submit(run_in_current_context(_seen_in_worker)).result()
                loop_carried = asyncio.run(_run_in_executor(pool))
    finally:
        _UNRELATED.reset(token)
    assert bare == ({"org_id": "", "exempt": ""}, "worker-default")
    assert carried == ({"org_id": ORG_A, "exempt": ""}, "caller")
    assert loop_carried == ({"org_id": ORG_A, "exempt": ""}, "caller")


def test_executor_threads_keep_their_own_context_when_off(listener_state: None) -> None:
    """Off: the wrapper is a plain call in the worker's own context, as before."""
    assert not tenant_rls.is_installed()
    token = _UNRELATED.set("caller")
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with db_tenant_scope(ORG_A):
                wrapped = run_in_current_context(_seen_in_worker)
                assert isinstance(wrapped, functools.partial)
                assert wrapped.func is _seen_in_worker
                seen = pool.submit(wrapped).result()
                loop_seen = asyncio.run(_run_in_executor(pool))
    finally:
        _UNRELATED.reset(token)
    assert seen == ({"org_id": "", "exempt": ""}, "worker-default")
    assert loop_seen == ({"org_id": "", "exempt": ""}, "worker-default")


async def _run_in_executor(pool: ThreadPoolExecutor) -> Tuple[Dict[str, str], str]:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(pool, run_in_current_context(_seen_in_worker))


# --- tenancy middleware -----------------------------------------------------


def test_tenant_context_manager_enters_the_database_scope() -> None:
    from src.middleware.multi_tenancy import tenant_context_manager

    with tenant_context_manager(ORG_A, "user-1", "user"):
        assert tenant_settings() == {"org_id": ORG_A, "exempt": ""}
    assert current_db_tenant_scope() is None
    # A non-UUID organization gives the database no organization (deny),
    # never an error in the request and never a wider scope.
    with tenant_context_manager("org-123", "user-1", "user"):
        assert tenant_settings() == {"org_id": "", "exempt": ""}
