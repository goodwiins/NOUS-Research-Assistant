"""PostgreSQL index helpers for Alembic migrations."""

import re

import alembic.op as op
from sqlalchemy import bindparam, text

_USER_MESSAGE_INDEX = "uq_chat_messages_thread_client_msg_user"


def require_valid_index(table_name: str, index_name: str) -> None:
    """Raise if the named index on the target table is missing or invalid."""
    # Only simple revision-defined names belong in the dollar-quoted body.
    for name in (table_name, index_name):
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", name):
            raise ValueError("Expected an unqualified PostgreSQL identifier")

    # DO blocks cannot use driver parameters. SQLAlchemy renders these as
    # quoted literals at execution time and in Alembic's offline SQL.
    op.execute(
        text("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1
                FROM pg_catalog.pg_index i
                JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid
                WHERE i.indrelid = pg_catalog.to_regclass(:table_name)
                  AND c.relname = :index_name
                  AND i.indisvalid
            ) THEN
                RAISE EXCEPTION USING MESSAGE =
                    'Expected valid index ' || :index_name || ' on ' || :table_name;
            END IF;
        END
        $$
        """).bindparams(
            bindparam("table_name", table_name, literal_execute=True),
            bindparam("index_name", index_name, literal_execute=True),
        )
    )


def ensure_user_message_index() -> None:
    """Repair an invalid user-message index left by an interrupted build."""
    op.execute(
        text("""
        DO $$
        DECLARE
            invalid_index regclass;
        BEGIN
            SELECT i.indexrelid INTO invalid_index
            FROM pg_catalog.pg_index i
            JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid
            WHERE i.indrelid = pg_catalog.to_regclass('chat_messages')
              AND c.relname = :index_name
              AND NOT i.indisvalid;

            IF invalid_index IS NOT NULL THEN
                EXECUTE 'DROP INDEX ' || invalid_index;
            END IF;
        END
        $$
        """).bindparams(
            bindparam("index_name", _USER_MESSAGE_INDEX, literal_execute=True)
        )
    )

    with op.get_context().autocommit_block():
        op.execute(
            "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS "
            f"{_USER_MESSAGE_INDEX} "
            "ON chat_messages (thread_id, client_message_id) "
            "WHERE client_message_id IS NOT NULL AND role = 'user'"
        )
    require_valid_index("chat_messages", _USER_MESSAGE_INDEX)
