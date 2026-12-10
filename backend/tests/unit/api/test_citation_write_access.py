"""Persisted citations require uploader or admin access to linked documents."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from src.api.research import citations as cit
from src.models.user import UserRole
from src.shared.research_schemas import CitationCreate

pytestmark = pytest.mark.unit


def _user(*, admin: bool = False) -> Any:
    return SimpleNamespace(
        id=uuid4(), organization_id=uuid4(), has_permission=Mock(return_value=admin)
    )


def _db(*documents: Any) -> AsyncMock:
    db = AsyncMock()
    db.add = Mock()
    db.execute.side_effect = [
        SimpleNamespace(scalar_one_or_none=Mock(return_value=document))
        for document in documents
    ]
    return db


def _document(uploader_id: UUID) -> SimpleNamespace:
    return SimpleNamespace(uploaded_by_user_id=uploader_id)


def _citation(
    *, document_id: UUID | None = None, document_title: str | None = None
) -> CitationCreate:
    return CitationCreate(
        message_id=None,
        document_id=document_id,
        external_reference_id=None,
        document_title=document_title,
        year=None,
        venue=None,
        doi=None,
        arxiv_id=None,
        abstract=None,
    )


def _assert_scoped_document_check(db: AsyncMock, user: Any, document_id: UUID) -> None:
    sql = str(
        db.execute.await_args_list[0]
        .args[0]
        .compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )
    assert str(document_id) in sql
    assert str(user.organization_id) in sql
    assert "documents.is_deleted IS false" in sql


async def _extract(
    user: Any,
    db: AsyncMock,
    *,
    monkeypatch: pytest.MonkeyPatch,
    document_id: UUID | None = None,
    returned_id: UUID | None = None,
) -> tuple[Any, MagicMock]:
    service = MagicMock()
    data = _citation(document_title="Extracted", document_id=returned_id)
    service.extract_for_document = AsyncMock(return_value=(data, "test"))
    service.extract_hybrid = AsyncMock(return_value=(data, "test"))
    monkeypatch.setattr(cit, "CitationExtractionService", Mock(return_value=service))
    result = await cit.extract_citation(
        request=cit.CitationExtractRequest(
            document_id=document_id, title=None if document_id else "Paper"
        ),
        document_id=None,
        arxiv_id=None,
        doi=None,
        title=None,
        strategy="auto",
        current_user=user,
        db=db,
    )
    return result, service


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["create", "extract"])
async def test_coworker_cannot_persist_citation_on_another_uploaders_document(
    endpoint: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _user()
    document_id = uuid4()
    db = _db(_document(uuid4()))

    with pytest.raises(HTTPException) as error:
        if endpoint == "create":
            await cit.create_citation(
                _citation(document_id=document_id, document_title="Forged"),
                current_user=user,
                db=db,
            )
        else:
            await _extract(user, db, document_id=document_id, monkeypatch=monkeypatch)

    assert error.value.status_code == 404
    db.add.assert_not_called()
    db.commit.assert_not_awaited()
    _assert_scoped_document_check(db, user, document_id)
    user.has_permission.assert_called_once_with(UserRole.ADMIN)


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["create", "extract"])
@pytest.mark.parametrize("admin", [False, True])
async def test_uploader_or_admin_can_persist_citation(
    endpoint: str, admin: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _user(admin=admin)
    document_id = uuid4()
    db = _db(_document(uuid4() if admin else user.id))
    monkeypatch.setattr(cit.CitationResponse, "model_validate", Mock(return_value="ok"))

    if endpoint == "create":
        result = await cit.create_citation(
            _citation(document_id=document_id, document_title="Allowed"),
            current_user=user,
            db=db,
        )
    else:
        result, _ = await _extract(
            user, db, document_id=document_id, monkeypatch=monkeypatch
        )

    assert result == "ok"
    db.add.assert_called_once()
    db.commit.assert_awaited_once()
    _assert_scoped_document_check(db, user, document_id)


@pytest.mark.asyncio
async def test_hybrid_extraction_rechecks_service_supplied_document_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = _user()
    returned_id = uuid4()
    db = _db(_document(uuid4()))

    with pytest.raises(HTTPException) as error:
        await _extract(user, db, monkeypatch=monkeypatch, returned_id=returned_id)

    assert error.value.status_code == 404
    db.add.assert_not_called()
    db.commit.assert_not_awaited()
    _assert_scoped_document_check(db, user, returned_id)


@pytest.mark.asyncio
async def test_same_org_coworker_can_still_look_up_without_persistence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = _user()
    document_id = uuid4()
    db = _db(document_id)
    service = MagicMock()
    service.extract_for_document = AsyncMock(
        return_value=(_citation(document_title="Shared"), "test")
    )
    monkeypatch.setattr(cit, "CitationExtractionService", Mock(return_value=service))
    monkeypatch.setattr(cit.CitationResponse, "model_validate", Mock(return_value="ok"))

    result = await cit.lookup_citation(
        request=cit.CitationLookupRequest(document_id=document_id),
        document_id=None,
        arxiv_id=None,
        doi=None,
        title=None,
        strategy="auto",
        current_user=user,
        db=db,
    )

    assert result == "ok"
    service.extract_for_document.assert_awaited_once()
    user.has_permission.assert_not_called()
    db.add.assert_not_called()
    db.commit.assert_not_awaited()
