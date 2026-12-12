"""A workspace UUID must not reveal a cross-organization user's profile."""

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.threads import conversations as legacy_conversations
from src.api.threads.workspace_routes import members as member_routes
from src.api.threads.workspace_routes import workspaces as workspace_routes
from src.core.database import get_db
from src.core.dependencies import get_current_user
from src.models.user import User
from src.models.workspace import Workspace, WorkspaceMember, WorkspaceRole
from src.services.threads.workspace_access import member_profile_for_viewer

pytestmark = pytest.mark.unit


def _member(workspace_id: UUID, user_id: UUID, organization_id: UUID | None) -> Any:
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id=uuid4(),
        workspace_id=workspace_id,
        user_id=user_id,
        role=WorkspaceRole.VIEWER,
        joined_at=now,
        invited_by_id=None,
        created_at=now,
        updated_at=now,
        is_deleted=False,
        user=SimpleNamespace(
            id=user_id,
            organization_id=organization_id,
            email="secret@example.com",
            full_name="Private Person",
        ),
    )


def _workspace(owner_id: UUID, organization_id: UUID, members: list[Any]) -> Workspace:
    now = datetime.now(timezone.utc)
    return cast(
        Workspace,
        SimpleNamespace(
            id=members[0].workspace_id,
            name="Shared research",
            description=None,
            is_public=False,
            is_archived=False,
            is_deleted=False,
            owner_id=owner_id,
            organization_id=organization_id,
            members=members,
            conversations=[],
            collections=[],
            created_at=now,
            updated_at=now,
            is_member=lambda user_id: any(
                str(member.user_id) == user_id for member in members
            ),
        ),
    )


@pytest.mark.parametrize(
    ("same_organization", "is_self", "expect_profile"),
    [(True, False, True), (False, True, True), (False, False, False)],
)
def test_member_profile_visibility_depends_on_viewer(
    same_organization: bool, is_self: bool, expect_profile: bool
) -> None:
    workspace_id, target_id, organization_id = uuid4(), uuid4(), uuid4()
    target = _member(
        workspace_id,
        target_id,
        organization_id if same_organization else uuid4(),
    )
    viewer = cast(
        User,
        SimpleNamespace(
            id=target_id if is_self else uuid4(), organization_id=organization_id
        ),
    )

    profile = member_profile_for_viewer(cast(WorkspaceMember, target), viewer)

    assert profile == (
        ("secret@example.com", "Private Person") if expect_profile else (None, None)
    )


def test_missing_organization_does_not_create_shared_profile_scope() -> None:
    member = _member(uuid4(), uuid4(), None)
    viewer = cast(User, SimpleNamespace(id=uuid4(), organization_id=None))
    assert member_profile_for_viewer(cast(WorkspaceMember, member), viewer) == (
        None,
        None,
    )


def test_cross_org_add_update_and_both_detail_routes_mask_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_id, owner_org_id, foreign_id, same_org_id = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )
    workspace_id = uuid4()
    foreign = _member(workspace_id, foreign_id, uuid4())
    same_org = _member(workspace_id, same_org_id, owner_org_id)
    same_org.user.email = "colleague@example.com"
    same_org.user.full_name = "Known Colleague"
    workspace = _workspace(owner_id, owner_org_id, [foreign, same_org])
    viewer_state = SimpleNamespace(id=owner_id, organization_id=owner_org_id)
    viewer = cast(User, viewer_state)

    monkeypatch.setattr(
        member_routes.workspace_service,
        "add_member",
        AsyncMock(return_value=foreign),
    )
    monkeypatch.setattr(
        member_routes.workspace_service,
        "update_member_role",
        AsyncMock(return_value=foreign),
    )
    monkeypatch.setattr(
        workspace_routes, "_get_workspace_or_404", AsyncMock(return_value=workspace)
    )
    monkeypatch.setattr(
        legacy_conversations,
        "get_chat_service",
        lambda _db: SimpleNamespace(get_workspace=AsyncMock(return_value=workspace)),
    )
    db = cast(AsyncSession, AsyncMock())
    app = FastAPI()
    app.include_router(member_routes.router)
    app.include_router(workspace_routes.router)
    app.include_router(legacy_conversations.router)
    app.dependency_overrides[get_current_user] = lambda: viewer
    app.dependency_overrides[get_db] = lambda: db

    with TestClient(app) as client:
        added = client.post(
            f"/api/v2/workspaces/{workspace_id}/members",
            json={"user_id": str(foreign_id), "role": "viewer"},
        )
        updated = client.patch(
            f"/api/v2/workspaces/{workspace_id}/members/{foreign_id}",
            json={"role": "editor"},
        )
        v2_detail = client.get(f"/api/v2/workspaces/{workspace_id}")
        legacy_detail = client.get(f"/conversations/workspaces/{workspace_id}")
        viewer_state.id = foreign_id
        viewer_state.organization_id = foreign.user.organization_id
        foreign_v2_detail = client.get(f"/api/v2/workspaces/{workspace_id}")
        foreign_legacy_detail = client.get(f"/conversations/workspaces/{workspace_id}")

    assert added.status_code == 201
    assert updated.status_code == 200
    for response in (added, updated):
        assert response.json()["user_id"] == str(foreign_id)
        assert response.json()["user_email"] is None
        assert response.json()["user_name"] is None
    for response in (v2_detail, legacy_detail):
        assert response.status_code == 200
        roster = {member["user_id"]: member for member in response.json()["members"]}
        assert roster[str(foreign_id)]["user_email"] is None
        assert roster[str(foreign_id)]["user_name"] is None
        assert roster[str(same_org_id)]["user_email"] == "colleague@example.com"
        assert roster[str(same_org_id)]["user_name"] == "Known Colleague"
        assert "secret@example.com" not in response.text
        assert "Private Person" not in response.text
    for response in (foreign_v2_detail, foreign_legacy_detail):
        assert response.status_code == 200
        roster = {member["user_id"]: member for member in response.json()["members"]}
        assert roster[str(foreign_id)]["user_email"] == "secret@example.com"
        assert roster[str(foreign_id)]["user_name"] == "Private Person"
        assert roster[str(same_org_id)]["user_email"] is None
        assert roster[str(same_org_id)]["user_name"] is None
        assert "colleague@example.com" not in response.text
    assert cast(AsyncMock, db.commit).await_count == 2
