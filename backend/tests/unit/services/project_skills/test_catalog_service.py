"""Authorization and proposal contracts for the project-skill catalog."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from src.services.project_skills.access import (
    ProjectSkillAccessDenied,
    ProjectSkillNotFound,
    assert_workspace_access,
    get_authorized_project,
)


def _workspace(owner_id: UUID, role: str | None = None) -> Any:
    workspace = SimpleNamespace(owner_id=owner_id, is_deleted=False)
    workspace.can_user_edit = lambda user_id: role == "editor" or user_id == owner_id
    workspace.can_user_admin = lambda user_id: role == "admin" or user_id == owner_id
    workspace.is_member = lambda user_id: role is not None or user_id == owner_id
    return workspace


def test_viewer_can_read_but_not_propose() -> None:
    user_id = uuid4()
    workspace = _workspace(uuid4(), role="viewer")

    assert_workspace_access(workspace, user_id, "read")
    with pytest.raises(ProjectSkillAccessDenied):
        assert_workspace_access(workspace, user_id, "edit")


def test_editor_can_propose_but_not_approve() -> None:
    user_id = uuid4()
    workspace = _workspace(uuid4(), role="editor")

    assert_workspace_access(workspace, user_id, "edit")
    with pytest.raises(ProjectSkillAccessDenied):
        assert_workspace_access(workspace, user_id, "admin")


@pytest.mark.parametrize(
    ("role", "capability"),
    [("viewer", "read"), ("editor", "edit"), ("admin", "admin")],
)
def test_deleted_workspace_revokes_project_skill_capability(
    role: str, capability: str
) -> None:
    user_id = uuid4()
    workspace = _workspace(uuid4(), role=role)
    workspace.is_deleted = True

    with pytest.raises(ProjectSkillAccessDenied):
        assert_workspace_access(workspace, user_id, capability)


@pytest.mark.asyncio
async def test_deleted_workspace_hides_project_skill_project() -> None:
    user_id = uuid4()
    project_id = uuid4()
    workspace = _workspace(uuid4(), role="viewer")
    workspace.is_deleted = True
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=SimpleNamespace(workspace=workspace))
    )

    with pytest.raises(ProjectSkillNotFound):
        await get_authorized_project(
            session, project_id=project_id, user_id=user_id, capability="read"
        )
