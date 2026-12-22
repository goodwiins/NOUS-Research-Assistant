"""Run the Alembic index checks against real PostgreSQL catalog states."""

from __future__ import annotations

import os
from typing import Iterator
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError, IntegrityError

from src.core.migration_indexes import ensure_user_message_index, require_valid_index

pytestmark = [pytest.mark.integration, pytest.mark.requires_postgres]

_INDEX = "uq_chat_messages_thread_client_msg_user"
_BUILD = (
    f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX} "
    "ON chat_messages (thread_id, client_message_id) "
    "WHERE client_message_id IS NOT NULL AND role = 'user'"
)


@pytest.fixture
def database() -> Iterator[Connection]:
    url = os.getenv("ORCHESTRATION_TEST_DATABASE_URL")
    if not url:
        pytest.skip("ORCHESTRATION_TEST_DATABASE_URL is not configured")
    schema = "index_check_" + uuid4().hex
    engine = create_engine(url, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as connection:
            sql = connection.exec_driver_sql
            sql(f"CREATE SCHEMA {schema}")
            try:
                sql(f"SET search_path TO {schema}")
                sql(
                    "CREATE TABLE chat_messages (thread_id int, client_message_id int, role text)"
                )
                sql("CREATE TABLE other_messages (id int)")
                connection.commit()
                context = MigrationContext.configure(connection)
                with Operations.context(context), context.begin_transaction():
                    yield connection
            finally:
                sql(f"DROP SCHEMA {schema} CASCADE")
    finally:
        engine.dispose()


def test_guard_requires_the_index_on_the_right_table(database: Connection) -> None:
    with pytest.raises(DBAPIError, match="Expected valid index"):
        require_valid_index("chat_messages", _INDEX)
    database.exec_driver_sql(_BUILD)
    with pytest.raises(DBAPIError, match="Expected valid index"):
        require_valid_index("other_messages", _INDEX)
    require_valid_index("chat_messages", _INDEX)


def test_retry_rejects_invalid_index_until_repaired(database: Connection) -> None:
    sql = database.exec_driver_sql
    sql("INSERT INTO chat_messages VALUES (1, 2, 'user'), (1, 2, 'user')")
    # A failed unique build leaves the same INVALID catalog entry as cancellation.
    with pytest.raises(IntegrityError):
        sql(_BUILD)
    sql("TRUNCATE chat_messages")
    sql(_BUILD)  # IF NOT EXISTS silently skips the leftover index.
    with pytest.raises(DBAPIError, match="Expected valid index"):
        require_valid_index("chat_messages", _INDEX)

    ensure_user_message_index()
    oid = sql(f"SELECT '{_INDEX}'::regclass::oid").scalar_one()
    ensure_user_message_index()
    assert sql(f"SELECT '{_INDEX}'::regclass::oid").scalar_one() == oid
    sql("INSERT INTO chat_messages VALUES (1, 2, 'user'), (1, 2, 'assistant')")
    with pytest.raises(IntegrityError):
        sql("INSERT INTO chat_messages VALUES (1, 2, 'user')")
