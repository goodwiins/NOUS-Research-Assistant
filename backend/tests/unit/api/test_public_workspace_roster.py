"""Public workspace access must not disclose its private member roster."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.threads.workspace_routes import workspaces as workspace_routes
from src.models.user import User
from src.models.workspace import Workspace, WorkspaceRole

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _public_workspace(owner_id: UUID, member_id: UUID) -> Workspace:
    workspace_id = uuid4()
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
        user=SimpleNamespace(email="private@example.com", full_name="Private Member"),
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
            organization_id=uuid4(),
            members=[member],
            conversations=[],
            collections=[],
            created_at=now,
            updated_at=now,
            is_member=lambda user_id: user_id == str(member_id),
        ),
    )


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


@pytest.mark.parametrize("viewer", ["member", "owner"])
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
            User, SimpleNamespace(id=member_id if viewer == "member" else owner_id)
        ),
    )

    assert len(result.members) == 1
    assert result.members[0].user_id == member_id
    assert result.members[0].user_email == "private@example.com"
    assert result.members[0].user_name == "Private Member"
