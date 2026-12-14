"""The project document scope stored on a thread is capped (GOO-712 part 2).

``get_project_document_scope`` used to return the id of every live document of
the project, and ``attach_thread_to_project`` copied that whole list into
``thread.rag_document_scope``. The query now orders the ids and limits them to
``PROJECT_DOCUMENT_SCOPE_MAX_IDS`` in SQL.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.sql.dml import Insert

from src.models import ProjectThread
from src.services.research import project_thread_service as svc
from src.services.research.project_thread_service import (
    PROJECT_DOCUMENT_SCOPE_MAX_IDS,
    attach_thread_to_project,
    get_project_document_scope,
)

pytestmark = pytest.mark.unit


def _scope_session(total_rows: int, link: Any = None) -> tuple[MagicMock, list[Any]]:
    """Mock session holding ``total_rows`` project documents.

    The document-id select honours the statement's limit, like a database
    would. The ``ProjectThread`` upsert and re-select get their own answers.
    """
    statements: list[Any] = []
    ids = [uuid.uuid4() for _ in range(total_rows)]

    async def execute(stmt: Any) -> MagicMock:
        statements.append(stmt)
        result = MagicMock()
        if isinstance(stmt, Insert):
            return result
        if stmt.column_descriptions[0].get("entity") is ProjectThread:
            result.scalar_one_or_none.return_value = link
            return result
        limit = stmt._limit
        rows = ids if limit is None else ids[:limit]
        result.all.return_value = [(i,) for i in rows]
        return result

    db = MagicMock()
    db.execute = AsyncMock(side_effect=execute)
    return db, statements


def test_cap_is_100() -> None:
    assert PROJECT_DOCUMENT_SCOPE_MAX_IDS == 100


async def test_scope_query_is_limited_and_ordered() -> None:
    db, statements = _scope_session(150)

    scope = await get_project_document_scope(uuid.uuid4(), db)

    assert len(statements) == 1
    stmt = statements[0]
    assert stmt._limit == PROJECT_DOCUMENT_SCOPE_MAX_IDS
    sql = str(stmt)
    assert (
        "ORDER BY collection_documents.sort_order, "
        "collection_documents.created_at, documents.id"
    ) in sql
    # The org and soft-delete predicates of project_documents_query stay.
    assert "documents.is_deleted IS false" in sql
    assert "documents.organization_id = coalesce(" in sql
    assert len(scope) == PROJECT_DOCUMENT_SCOPE_MAX_IDS
    assert all(isinstance(i, str) for i in scope)


async def test_small_project_returns_every_id() -> None:
    db, _ = _scope_session(7)

    scope = await get_project_document_scope(uuid.uuid4(), db)

    assert len(scope) == 7
    assert len(set(scope)) == 7


async def test_attach_stores_capped_ids_and_keeps_agent_marker() -> None:
    link = SimpleNamespace(is_deleted=False)
    db, statements = _scope_session(150, link=link)
    thread = SimpleNamespace(
        id=uuid.uuid4(),
        source_project_id=None,
        rag_document_scope={"source": "agent"},
    )
    project_id = uuid.uuid4()

    result = await attach_thread_to_project(
        db, thread, project_id, link_type="agent_bound"
    )

    assert result is link
    assert thread.source_project_id == project_id
    assert thread.rag_document_scope["source"] == "agent"
    assert len(thread.rag_document_scope["document_ids"]) == (
        PROJECT_DOCUMENT_SCOPE_MAX_IDS
    )
    assert statements[0]._limit == svc.PROJECT_DOCUMENT_SCOPE_MAX_IDS
