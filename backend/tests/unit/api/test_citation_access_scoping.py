"""Citation relationship/graph endpoints must enforce per-tenant access.

Before the fix these fetched by id with no access filter, enabling
cross-tenant enumeration (relationships, graph, node details) and IDOR
writes (linking arbitrary citations).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from starlette.routing import Match

from src.api.research import citations as cit

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _user():
    u = Mock()
    u.id = uuid4()
    u.organization_id = uuid4()
    return u


def _db_returning(value):
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none = Mock(return_value=value)
    db.execute = AsyncMock(return_value=result)
    return db


async def test_load_accessible_citation_404_when_missing():
    db = _db_returning(None)
    with pytest.raises(HTTPException) as exc:
        await cit._load_accessible_citation(uuid4(), _user(), db)
    assert exc.value.status_code == 404


async def test_load_accessible_citation_404_when_not_owned(monkeypatch):
    # Citation exists but is not accessible to the caller.
    citation = Mock()
    db = _db_returning(citation)
    monkeypatch.setattr(cit, "_citation_is_accessible", lambda c, u: False)
    with pytest.raises(HTTPException) as exc:
        await cit._load_accessible_citation(uuid4(), _user(), db)
    assert exc.value.status_code == 404


async def test_load_accessible_citation_returns_when_owned(monkeypatch):
    citation = Mock()
    db = _db_returning(citation)
    monkeypatch.setattr(cit, "_citation_is_accessible", lambda c, u: True)
    assert await cit._load_accessible_citation(uuid4(), _user(), db) is citation


def test_public_document_from_foreign_organization_is_not_accessible():
    caller = _user()
    document = SimpleNamespace(
        is_deleted=False,
        is_public=True,
        uploaded_by_user_id=uuid4(),
        organization_id=uuid4(),
    )

    assert not cit._document_is_accessible(document, caller)


def test_message_visibility_does_not_bypass_foreign_citation_document():
    caller = _user()
    workspace = SimpleNamespace(is_deleted=False, owner_id=caller.id)
    message = SimpleNamespace(
        is_deleted=False,
        thread=SimpleNamespace(
            is_deleted=False,
            conversation=SimpleNamespace(is_deleted=False, workspace=workspace),
        ),
    )
    foreign_document = SimpleNamespace(
        id=uuid4(),
        is_deleted=False,
        is_public=True,
        uploaded_by_user_id=uuid4(),
        organization_id=uuid4(),
    )
    citation = SimpleNamespace(
        is_deleted=False,
        document_id=foreign_document.id,
        document=foreign_document,
        message=message,
    )

    assert not cit._citation_is_accessible(citation, caller)


def test_documentless_citation_keeps_visible_message_access():
    caller = _user()
    citation = SimpleNamespace(
        is_deleted=False,
        document_id=None,
        document=None,
        message=SimpleNamespace(
            is_deleted=False,
            thread=SimpleNamespace(
                is_deleted=False,
                conversation=SimpleNamespace(
                    is_deleted=False,
                    workspace=SimpleNamespace(is_deleted=False, owner_id=caller.id),
                ),
            ),
        ),
    )

    assert cit._citation_is_accessible(citation, caller)


async def test_list_relationships_requires_anchor():
    db = _db_returning(None)
    with pytest.raises(HTTPException) as exc:
        await cit.list_citation_relationships(
            source_id=None,
            target_id=None,
            relationship_type=None,
            current_user=_user(),
            db=db,
        )
    assert exc.value.status_code == 400


@pytest.mark.parametrize("anchor_is_source", [True, False])
async def test_list_relationships_hides_inaccessible_opposite_endpoint(
    monkeypatch, anchor_is_source
):
    caller = _user()
    anchor_id, visible_id, foreign_id, deleted_id, private_message_id = (
        uuid4() for _ in range(5)
    )

    def relationship(opposite_id, context):
        return SimpleNamespace(
            id=uuid4(),
            source_citation_id=anchor_id if anchor_is_source else opposite_id,
            target_citation_id=opposite_id if anchor_is_source else anchor_id,
            relationship_type="CITES",
            citation_context=context,
            confidence=1.0,
            created_at=None,
        )

    def citation(citation_id, organization_id, *, deleted=False):
        return SimpleNamespace(
            id=citation_id,
            is_deleted=False,
            document_id=uuid4(),
            document=SimpleNamespace(
                is_deleted=deleted,
                organization_id=organization_id,
            ),
            message=None,
        )

    private_message_citation = SimpleNamespace(
        id=private_message_id,
        is_deleted=False,
        document_id=None,
        document=None,
        message=SimpleNamespace(
            is_deleted=False,
            thread=SimpleNamespace(
                is_deleted=False,
                conversation=SimpleNamespace(
                    is_deleted=False,
                    workspace=SimpleNamespace(is_deleted=False, owner_id=uuid4()),
                ),
            ),
        ),
    )

    def rows(values):
        result = MagicMock()
        result.scalars.return_value.all.return_value = values
        return result

    relationships = [
        relationship(foreign_id, "foreign private context"),
        relationship(deleted_id, "deleted private context"),
        relationship(private_message_id, "private message context"),
        relationship(visible_id, "visible context"),
    ]
    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            rows(relationships),
            rows(
                [
                    citation(anchor_id, caller.organization_id),
                    citation(visible_id, caller.organization_id),
                    citation(foreign_id, uuid4()),
                    citation(deleted_id, caller.organization_id, deleted=True),
                    private_message_citation,
                ]
            ),
        ]
    )
    monkeypatch.setattr(cit, "_load_accessible_citation", AsyncMock())

    response = await cit.list_citation_relationships(
        source_id=anchor_id if anchor_is_source else None,
        target_id=None if anchor_is_source else anchor_id,
        relationship_type=None,
        current_user=caller,
        db=db,
    )

    assert response["total"] == 1
    assert response["relationships"][0]["citation_context"] == "visible context"
    assert db.execute.await_count == 2


async def test_citation_graph_requires_anchor():
    db = _db_returning(None)
    with pytest.raises(HTTPException) as exc:
        await cit.get_citation_graph(
            project_id=None,
            document_id=None,
            depth=2,
            include_external=True,
            current_user=_user(),
            db=db,
        )
    assert exc.value.status_code == 400


@pytest.mark.parametrize("endpoint", ["relationships", "graph"])
async def test_static_citation_routes_are_not_shadowed_by_citation_id(endpoint):
    scope = {
        "type": "http",
        "path": f"/api/v1/citations/{endpoint}",
        "method": "GET",
        "root_path": "",
    }

    first_match = next(
        route for route in cit.router.routes if route.matches(scope)[0] == Match.FULL
    )

    assert first_match.path == f"/api/v1/citations/{endpoint}"
