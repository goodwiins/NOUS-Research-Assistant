"""Public workspace access must not disclose its private member roster."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.threads.workspace_routes import workspaces as workspace_routes
from src.core.database import get_db
from src.core.dependencies import get_current_user
from src.models.user import User
from src.models.workspace import Workspace, WorkspaceRole

pytestmark = pytest.mark.unit


def _public_workspace(owner_id: UUID, member_id: UUID) -> Workspace:
    workspace_id = uuid4()
    organization_id = uuid4()
    now = datetime.now(timezone.utc)
    member = SimpleNamespace(
        id=uuid4(),
        workspace_id=workspace_id,
        user_id=member_id,
        role=WorkspaceRole.EDITOR,
        joined_at=now,
        invited_by_id=owner_id,
        created_at=now,
        updated_at=now,
        is_deleted=False,
        user=SimpleNamespace(
            email="private@example.com",
            full_name="Private Member",
            organization_id=organization_id,
        ),
    )
    return cast(
        Workspace,
        SimpleNamespace(
            id=workspace_id,
            name="Public research",
            description=None,
            is_public=True,
            is_archived=False,
            is_deleted=False,
            owner_id=owner_id,
            organization_id=organization_id,
            members=[member],
            conversations=[],
            collections=[],
            created_at=now,
            updated_at=now,
            is_member=lambda user_id: user_id == str(member_id),
        ),
    )


@pytest.mark.asyncio
async def test_public_nonmember_cannot_read_member_roster(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_id, member_id, visitor_id = uuid4(), uuid4(), uuid4()
    workspace = _public_workspace(owner_id, member_id)
    monkeypatch.setattr(
        workspace_routes, "_get_workspace_or_404", AsyncMock(return_value=workspace)
    )

    result = await workspace_routes.get_workspace(
        cast(UUID, workspace.id),
        db=cast(AsyncSession, AsyncMock()),
        current_user=cast(User, SimpleNamespace(id=visitor_id)),
    )

    assert result.name == "Public research"
    assert result.members == []
    assert result.owner_id is None
    assert str(owner_id) not in result.model_dump_json()
    assert str(member_id) not in result.model_dump_json()
    assert "private@example.com" not in result.model_dump_json()
    assert "Private Member" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_public_nonmember_cannot_read_owner_id_in_list_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_id, member_id, visitor_id = uuid4(), uuid4(), uuid4()
    workspace = _public_workspace(owner_id, member_id)
    monkeypatch.setattr(
        workspace_routes.workspace_service,
        "list_workspaces",
        AsyncMock(return_value=([workspace], 1)),
    )

    results = await workspace_routes.list_workspaces(
        include_archived=False,
        limit=50,
        offset=0,
        db=cast(AsyncSession, AsyncMock()),
        current_user=cast(User, SimpleNamespace(id=visitor_id)),
    )
    result = results[0]

    assert result.owner_id is None
    assert str(owner_id) not in result.model_dump_json()
    assert str(member_id) not in result.model_dump_json()
    assert "private@example.com" not in result.model_dump_json()


def test_public_workspace_http_responses_redact_identity_for_nonmember(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_id, member_id, visitor_id = uuid4(), uuid4(), uuid4()
    workspace = _public_workspace(owner_id, member_id)
    monkeypatch.setattr(
        workspace_routes, "_get_workspace_or_404", AsyncMock(return_value=workspace)
    )
    monkeypatch.setattr(
        workspace_routes.workspace_service,
        "list_workspaces",
        AsyncMock(return_value=([workspace], 1)),
    )
    app = FastAPI()
    app.include_router(workspace_routes.router)
    viewer = {"id": visitor_id, "organization_id": None}
    app.dependency_overrides[get_current_user] = lambda: cast(
        User,
        SimpleNamespace(id=viewer["id"], organization_id=viewer["organization_id"]),
    )
    app.dependency_overrides[get_db] = lambda: cast(AsyncSession, AsyncMock())

    with TestClient(app) as client:
        public_list = client.get("/api/v2/workspaces")
        public_detail = client.get(f"/api/v2/workspaces/{workspace.id}")
        viewer["id"] = owner_id
        viewer["organization_id"] = workspace.organization_id
        owner_detail = client.get(f"/api/v2/workspaces/{workspace.id}")

    assert public_list.status_code == 200
    assert public_detail.status_code == 200
    for response in (public_list, public_detail):
        assert str(owner_id) not in response.text
        assert str(member_id) not in response.text
        assert "private@example.com" not in response.text
        assert "Private Member" not in response.text
    assert public_list.json()[0]["owner_id"] is None
    assert public_detail.json()["owner_id"] is None
    assert public_detail.json()["members"] == []
    assert owner_detail.status_code == 200
    assert owner_detail.json()["owner_id"] == str(owner_id)
    assert owner_detail.json()["members"][0]["user_email"] == "private@example.com"


@pytest.mark.parametrize("viewer", ["member", "owner"])
@pytest.mark.asyncio
async def test_workspace_participants_keep_member_roster(
    monkeypatch: pytest.MonkeyPatch, viewer: str
) -> None:
    owner_id, member_id = uuid4(), uuid4()
    workspace = _public_workspace(owner_id, member_id)
    monkeypatch.setattr(
        workspace_routes, "_get_workspace_or_404", AsyncMock(return_value=workspace)
    )

    result = await workspace_routes.get_workspace(
        cast(UUID, workspace.id),
        db=cast(AsyncSession, AsyncMock()),
        current_user=cast(
            User,
            SimpleNamespace(
                id=member_id if viewer == "member" else owner_id,
                organization_id=workspace.organization_id,
            ),
        ),
    )

    assert len(result.members) == 1
    assert result.members[0].user_id == member_id
    assert result.members[0].user_email == "private@example.com"
    assert result.members[0].user_name == "Private Member"
    assert result.owner_id == owner_id
