"""LangGraph setup under a login without DDL rights (GOO-454).

``setup_or_verify`` must keep today's path for the owner (``setup()`` runs and
nothing else happens), and for the non-owner application role turn the
``insufficient_privilege`` error of ``setup()`` into a read-only check: carry
on when the migration tables already record the newest migration, and fail
closed, naming the owner command, when they are behind, missing or
unreadable. Any other ``setup()`` error propagates unchanged. No database is
touched: the pool is a fake that answers ``SELECT max(v)``.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, AsyncIterator, Awaitable, Callable

import pytest

import src.services.agent.checkpointer as checkpointer_mod
import src.services.agent.memory as memory_mod
from src.core import config as config_mod
from src.services.agent.checkpointer import get_checkpointer, reset_checkpointer
from src.services.agent.langgraph_schema import (
    OWNER_SETUP_COMMAND,
    LangGraphSchemaNotReady,
    checkpointer_expected_versions,
    is_insufficient_privilege,
    setup_or_verify,
    store_expected_versions,
)
from src.services.agent.memory import get_memory_store, reset_memory_store

pytestmark = pytest.mark.unit


class _PgError(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(f"simulated sqlstate {sqlstate}")
        self.sqlstate = sqlstate


class _Cursor:
    def __init__(self, row: Any) -> None:
        self._row = row

    async def fetchone(self) -> Any:
        return self._row


class _FakePool:
    """Answers ``SELECT max(v) AS v FROM <table>`` from a dict."""

    def __init__(self, versions: dict[str, Any], *, fail: Exception | None = None):
        self.versions = versions
        self.fail = fail
        self.queries: list[str] = []

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[Any]:
        pool = self

        class _Conn:
            async def execute(self, query: str) -> _Cursor:
                pool.queries.append(query)
                if pool.fail is not None:
                    raise pool.fail
                table = query.rsplit(" ", 1)[-1]
                return _Cursor({"v": pool.versions.get(table)})

        yield _Conn()


def _setup(
    exc: Exception | None = None,
) -> tuple[Callable[[], Awaitable[None]], list[int]]:
    calls: list[int] = []

    async def setup() -> None:
        calls.append(1)
        if exc is not None:
            raise exc

    return setup, calls


async def test_owner_path_runs_setup_and_reads_nothing() -> None:
    setup, calls = _setup()
    pool = _FakePool({})
    await setup_or_verify("checkpointer", setup, pool, {"checkpoint_migrations": 9})
    assert calls == [1]
    assert pool.queries == []


async def test_other_setup_errors_propagate_unchanged() -> None:
    boom = _PgError("08006")  # connection failure
    setup, _ = _setup(boom)
    pool = _FakePool({"checkpoint_migrations": 9})
    with pytest.raises(_PgError) as raised:
        await setup_or_verify("checkpointer", setup, pool, {"checkpoint_migrations": 9})
    assert raised.value is boom
    assert pool.queries == []


async def test_no_ddl_rights_and_current_schema_continues() -> None:
    setup, calls = _setup(_PgError("42501"))
    pool = _FakePool({"store_migrations": 4, "vector_migrations": 2})
    await setup_or_verify(
        "store", setup, pool, {"store_migrations": 4, "vector_migrations": 2}
    )
    assert calls == [1]
    assert pool.queries == [
        "SELECT max(v) AS v FROM store_migrations",
        "SELECT max(v) AS v FROM vector_migrations",
    ]


async def test_tuple_rows_are_read_too() -> None:
    class _TuplePool(_FakePool):
        @asynccontextmanager
        async def connection(self) -> AsyncIterator[Any]:
            class _Conn:
                async def execute(self, query: str) -> _Cursor:
                    return _Cursor((9,))

            yield _Conn()

    setup, _ = _setup(_PgError("42501"))
    await setup_or_verify(
        "checkpointer", setup, _TuplePool({}), {"checkpoint_migrations": 9}
    )


@pytest.mark.parametrize("recorded", [None, 8])
async def test_no_ddl_rights_and_schema_behind_fails_closed(
    recorded: int | None,
) -> None:
    denied = _PgError("42501")
    setup, _ = _setup(denied)
    pool = _FakePool({"checkpoint_migrations": recorded})
    with pytest.raises(LangGraphSchemaNotReady) as raised:
        await setup_or_verify(
            "Postgres checkpointer", setup, pool, {"checkpoint_migrations": 9}
        )
    message = str(raised.value)
    assert "checkpoint_migrations at" in message and "needs 9" in message
    assert OWNER_SETUP_COMMAND in message
    assert raised.value.__cause__ is denied


async def test_no_ddl_rights_and_unreadable_schema_fails_closed() -> None:
    setup, _ = _setup(_PgError("42501"))
    missing = _PgError("42P01")  # undefined_table
    pool = _FakePool({}, fail=missing)
    with pytest.raises(LangGraphSchemaNotReady) as raised:
        await setup_or_verify("store", setup, pool, {"store_migrations": 4})
    assert raised.value.__cause__ is missing
    assert OWNER_SETUP_COMMAND in str(raised.value)


async def test_only_known_migration_tables_are_queried() -> None:
    setup, _ = _setup(_PgError("42501"))
    pool = _FakePool({})
    with pytest.raises(ValueError):
        await setup_or_verify("x", setup, pool, {"users; drop table x": 1})
    assert pool.queries == []


def test_is_insufficient_privilege() -> None:
    assert is_insufficient_privilege(_PgError("42501"))
    assert not is_insufficient_privilege(_PgError("42P01"))
    assert not is_insufficient_privilege(RuntimeError("no sqlstate"))


def test_expected_versions_follow_the_installed_package() -> None:
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from langgraph.store.postgres.aio import AsyncPostgresStore

    assert checkpointer_expected_versions(AsyncPostgresSaver) == {
        "checkpoint_migrations": len(AsyncPostgresSaver.MIGRATIONS) - 1
    }
    plain = SimpleNamespace(
        MIGRATIONS=AsyncPostgresStore.MIGRATIONS,
        VECTOR_MIGRATIONS=AsyncPostgresStore.VECTOR_MIGRATIONS,
        index_config=None,
    )
    assert store_expected_versions(plain) == {
        "store_migrations": len(AsyncPostgresStore.MIGRATIONS) - 1
    }
    indexed = SimpleNamespace(**{**vars(plain), "index_config": {"dims": 1024}})
    assert store_expected_versions(indexed) == {
        "store_migrations": len(AsyncPostgresStore.MIGRATIONS) - 1,
        "vector_migrations": len(AsyncPostgresStore.VECTOR_MIGRATIONS) - 1,
    }


# --- wired into the real singletons --------------------------------------


@pytest.fixture
async def _clean_singletons(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    monkeypatch.setattr(config_mod.settings, "ENVIRONMENT", "dev")
    monkeypatch.setattr(config_mod.settings, "ALLOW_MEMORY_FALLBACK", False)
    await reset_checkpointer()
    await reset_memory_store()
    yield
    await reset_checkpointer()
    await reset_memory_store()


async def test_checkpointer_without_ddl_rights_uses_current_schema(
    monkeypatch: pytest.MonkeyPatch, _clean_singletons: None
) -> None:
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    newest = len(AsyncPostgresSaver.MIGRATIONS) - 1
    pool = _FakePool({"checkpoint_migrations": newest})

    async def _pool(uri: str) -> _FakePool:
        return pool

    async def _denied(self: Any) -> None:
        raise _PgError("42501")

    monkeypatch.setattr(checkpointer_mod, "get_shared_langgraph_pool", _pool)
    monkeypatch.setattr(AsyncPostgresSaver, "setup", _denied)

    saver = await get_checkpointer()
    assert isinstance(saver, AsyncPostgresSaver)


async def test_checkpointer_without_ddl_rights_and_old_schema_raises(
    monkeypatch: pytest.MonkeyPatch, _clean_singletons: None
) -> None:
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    newest = len(AsyncPostgresSaver.MIGRATIONS) - 1
    pool = _FakePool({"checkpoint_migrations": newest - 1})

    async def _pool(uri: str) -> _FakePool:
        return pool

    async def _denied(self: Any) -> None:
        raise _PgError("42501")

    monkeypatch.setattr(checkpointer_mod, "get_shared_langgraph_pool", _pool)
    monkeypatch.setattr(AsyncPostgresSaver, "setup", _denied)

    with pytest.raises(RuntimeError):
        await get_checkpointer()
    assert checkpointer_mod._checkpointer is None


async def test_store_without_ddl_rights_uses_current_schema(
    monkeypatch: pytest.MonkeyPatch, _clean_singletons: None
) -> None:
    from langgraph.store.postgres.aio import AsyncPostgresStore

    pool = _FakePool(
        {"store_migrations": len(AsyncPostgresStore.MIGRATIONS) - 1},
    )

    async def _pool(uri: str) -> _FakePool:
        return pool

    async def _denied(self: Any) -> None:
        raise _PgError("42501")

    monkeypatch.setattr(memory_mod, "get_shared_langgraph_pool", _pool)
    monkeypatch.setattr(memory_mod, "_build_memory_index_config", lambda: None)
    monkeypatch.setattr(AsyncPostgresStore, "setup", _denied)

    store = await get_memory_store()
    assert isinstance(store, AsyncPostgresStore)
    assert pool.queries == ["SELECT max(v) AS v FROM store_migrations"]


# --- owner setup re-syncs the application role ----------------------------


@pytest.fixture
def _owner_setup(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Wire run_owner_setup to a fake pool; returns the ordered events."""
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from langgraph.store.postgres.aio import AsyncPostgresStore

    import src.services.agent._pool_utils as pool_utils

    events: list[str] = []

    class _RecordingPool:
        @asynccontextmanager
        async def connection(self) -> AsyncIterator[Any]:
            class _Conn:
                async def execute(self, query: str, *args: Any) -> None:
                    assert not args, "the DO block must go without parameters"
                    events.append(query)

            yield _Conn()

    async def _pool(uri: str) -> _RecordingPool:
        events.append("pool")
        return _RecordingPool()

    async def _close() -> None:
        events.append("close")

    async def _saver_setup(self: Any) -> None:
        events.append("checkpointer setup")

    async def _store_setup(self: Any) -> None:
        events.append("store setup")

    monkeypatch.setattr(pool_utils, "get_shared_langgraph_pool", _pool)
    monkeypatch.setattr(pool_utils, "close_shared_langgraph_pool", _close)
    monkeypatch.setattr(checkpointer_mod, "get_db_uri", lambda: "postgresql://o@x/db")
    monkeypatch.setattr(memory_mod, "_build_memory_index_config", lambda: None)
    monkeypatch.setattr(AsyncPostgresSaver, "setup", _saver_setup)
    monkeypatch.setattr(AsyncPostgresStore, "setup", _store_setup)
    monkeypatch.delenv("APP_DB_ROLE", raising=False)
    return events


async def test_owner_setup_without_app_role_runs_setup_only(
    _owner_setup: list[str],
) -> None:
    from src.services.agent.langgraph_schema import run_owner_setup

    await run_owner_setup()
    assert _owner_setup == ["pool", "checkpointer setup", "store setup", "close"]


async def test_owner_setup_resyncs_app_role_after_creating_tables(
    _owner_setup: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # setup() may create the *_migrations tables, which inherit the role's
    # default DML grants; the sync after it makes them read-only again. It
    # runs on every owner setup, so a deploy without a migration syncs too.
    from src.core.app_db_role import sync_privileges_sql
    from src.services.agent.langgraph_schema import run_owner_setup

    monkeypatch.setenv("APP_DB_ROLE", "nous_app")
    await run_owner_setup()
    assert _owner_setup == [
        "pool",
        "checkpointer setup",
        "store setup",
        sync_privileges_sql("nous_app"),
        "close",
    ]
    sync = _owner_setup[3]
    for table in ("checkpoint_migrations", "store_migrations", "vector_migrations"):
        assert f"'{table}'" in sync
    assert "'REVOKE INSERT, UPDATE, DELETE ON TABLE public.%I FROM %I'" in sync


async def test_owner_setup_refuses_a_bad_app_role_before_any_ddl(
    _owner_setup: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.services.agent.langgraph_schema import run_owner_setup

    monkeypatch.setenv("APP_DB_ROLE", "nous_app; drop table users")
    with pytest.raises(ValueError):
        await run_owner_setup()
    assert _owner_setup == []
