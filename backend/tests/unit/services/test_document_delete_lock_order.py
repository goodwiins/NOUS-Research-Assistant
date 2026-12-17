"""Lock order of document deletion against drafts and processing (GOO-1104).

Drafts (``_require_live_editor``) and processing
(``lock_live_processing_actor``) take Organization ``FOR SHARE`` and then lock
Document rows. Deletion locks Document rows and later runs
``Organization.storage_usage_update``, an UPDATE that needs a row lock that
conflicts with ``FOR SHARE``. Deletion must therefore take an Organization lock
that already conflicts with ``FOR SHARE`` before its first Document lock. If it
took ``FOR KEY SHARE`` (no conflict with ``FOR SHARE``), both sides would hold
their Organization lock, deletion would lock the Document, and the draft would
wait on the Document while deletion waits on the storage UPDATE: a deadlock.

Guard: ``lock_organization_for_storage_release`` in
``backend/src/services/documents/file_service.py`` renders
``FOR NO KEY UPDATE OF organizations``, and ``soft_delete_documents`` (single,
bulk and file delete, and upload cancel) executes it before any Document lock.
The upload-compensation path reuses the same helper.

Mutation checks (2026-12-17):
- helper changed to ``.with_for_update(key_share=True, read=True, ...)``
  (``FOR KEY SHARE``): ``test_storage_release_lock_conflicts_with_for_share``
  and ``test_soft_delete_locks_organization_before_documents`` fail.
- the Organization lock moved below the Document SELECT in
  ``soft_delete_documents``: ``test_soft_delete_locks_organization_before_documents``
  fails.

The real-PostgreSQL proof is
``backend/tests/integration/test_document_deletion_postgres.py::test_delete_waits_on_organization_before_document_lock``
(Integration Tests job). Focused command::

    pytest -q backend/tests/unit/services/test_document_delete_lock_order.py
"""

from __future__ import annotations

import ast
import inspect
import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from src.services.documents import file_service as file_service_mod
from src.services.documents.file_service import (
    FileService,
    lock_organization_for_storage_release,
)

pytestmark = pytest.mark.unit

_LOCK_CLAUSE = re.compile(r"FOR (NO KEY UPDATE|KEY SHARE|SHARE|UPDATE)(?: OF (\w+))?$")
_FROM = re.compile(r" FROM (\w+)")


def _sql(statement: Any) -> str:
    return " ".join(str(statement.compile(dialect=postgresql.dialect())).split())


def _classify(sql: str) -> str:
    lock = _LOCK_CLAUSE.search(sql)
    if lock:
        table = lock.group(2) or _FROM.search(sql).group(1)  # type: ignore[union-attr]
        return f"{table} FOR {lock.group(1)}"
    if sql.startswith("UPDATE "):
        return f"UPDATE {sql.split()[1]}"
    return sql


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> "_Rows":
        return self

    def all(self) -> list[Any]:
        return self._rows


class _RecordingSession:
    """Stand-in AsyncSession that records each executed statement in order."""

    def __init__(self, documents: list[Any]) -> None:
        self.documents = documents
        self.statements: list[str] = []
        self.committed = False

    async def execute(self, statement: Any) -> _Rows:
        kind = _classify(_sql(statement))
        self.statements.append(kind)
        if kind == "documents FOR UPDATE":
            return _Rows(self.documents)
        return _Rows([])

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:  # pragma: no cover - failure path only
        raise AssertionError("soft_delete_documents rolled back")


def _document(org_id: Any) -> Any:
    return SimpleNamespace(
        id=uuid4(),
        organization_id=org_id,
        uploaded_by_user_id=uuid4(),
        document_metadata={},
        file_size_bytes=100,
        neo4j_index_status=None,
        soft_delete=MagicMock(),
    )


def test_storage_release_lock_conflicts_with_for_share() -> None:
    sql = _sql(lock_organization_for_storage_release(uuid4()))

    assert "FROM organizations" in sql
    assert sql.endswith("FOR NO KEY UPDATE OF organizations")


@pytest.mark.asyncio
@pytest.mark.parametrize("cascade", [True, False])
async def test_soft_delete_locks_organization_before_documents(cascade: bool) -> None:
    org_id = uuid4()
    db = _RecordingSession([_document(org_id), _document(org_id)])
    service = object.__new__(FileService)  # skip heavy __init__
    service.db = db  # type: ignore[assignment]

    with patch.object(file_service_mod, "mark_bedrock_deleted"):
        deleted = await service.soft_delete_documents(
            org_id, [d.id for d in db.documents], cascade=cascade
        )

    assert deleted == db.documents
    assert db.committed
    expected = [
        "organizations FOR NO KEY UPDATE",
        "documents FOR UPDATE",
        "processing_jobs FOR UPDATE",
    ]
    if cascade:
        expected.append("UPDATE entities")
    expected.append("UPDATE organizations")
    assert db.statements == expected


def test_every_organization_lock_in_file_service_uses_the_helper() -> None:
    """The upload-compensation release must not drift to its own lock."""
    tree = ast.parse(inspect.getsource(file_service_mod))
    helper = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and node.name == "lock_organization_for_storage_release"
    )
    helper_calls = {id(node) for node in ast.walk(helper)}
    org_locks = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "with_for_update"
        and any(
            kw.arg == "of"
            and isinstance(kw.value, ast.Name)
            and kw.value.id == "Organization"
            for kw in node.keywords
        )
    ]

    assert org_locks
    assert all(id(node) in helper_calls for node in org_locks)
    # soft_delete_documents and the upload-compensation release.
    helper_uses = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "lock_organization_for_storage_release"
    ]
    assert len(helper_uses) >= 2
