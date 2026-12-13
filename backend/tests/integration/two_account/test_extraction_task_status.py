"""Known extraction tasks have the same 404 as unknown tasks for outsiders."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.models import Collection, Workspace
from src.models.extraction_matrix import ExtractionMatrix
from src.services.agent import job_store
from src.services.research import extraction_matrix_service as status_service
from tests.integration.two_account.conftest import Clients, add_member, sid, soft_delete

pytestmark = pytest.mark.integration


async def test_extraction_status_checks_live_matrix_and_project_ownership(
    clients: Clients, test_db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Use real auth, status storage and project access for both organizations."""
    monkeypatch.setattr(job_store, "get_redis", AsyncMock(return_value=None))
    test_db.add_all(
        [
            Collection(
                id=sid("a-status-project"),
                workspace_id=sid("a-ws"),
                name="A extraction status project",
            ),
            Collection(
                id=sid("b-status-project"),
                workspace_id=sid("b-ws"),
                name="B extraction status project",
            ),
        ]
    )
    await test_db.commit()
    test_db.add_all(
        [
            ExtractionMatrix(
                id=sid("a-status-matrix"),
                project_id=sid("a-status-project"),
                name="A matrix",
                columns=[],
            ),
            ExtractionMatrix(
                id=sid("b-status-matrix"),
                project_id=sid("b-status-project"),
                name="B matrix",
                columns=[],
            ),
        ]
    )
    await test_db.commit()

    own_task = "a-extraction-status-test"
    foreign_task = "b-extraction-status-test"
    own_status = {
        "matrix_id": str(sid("a-status-matrix")),
        "status": "running",
        "completed": 1,
        "total": 3,
    }
    foreign_status = {
        "matrix_id": str(sid("b-status-matrix")),
        "status": "running",
        "completed": 2,
        "total": 4,
    }
    status_service._extraction_status[own_task] = own_status
    status_service._extraction_status[foreign_task] = foreign_status
    try:
        path = "/api/v1/research/extraction-tasks/"
        unknown = await clients("A").get(path + "unknown-extraction-status-test")
        foreign = await clients("A").get(path + foreign_task)
        assert unknown.status_code == foreign.status_code == 404
        assert unknown.json() == foreign.json()
        assert unknown.json()["error"]["message"] == "Extraction task not found"

        # Workspace membership alone is insufficient when the organizations differ.
        await add_member(test_db, "b", "A")
        cross_org_member = await clients("A").get(path + foreign_task)
        assert cross_org_member.status_code == 404
        assert cross_org_member.json() == unknown.json()

        own = await clients("A").get(path + own_task)
        owner = await clients("B").get(path + foreign_task)
        assert own.status_code == owner.status_code == 200
        assert own.json() == own_status
        assert owner.json() == foreign_status

        await soft_delete(test_db, ExtractionMatrix, "a-status-matrix")
        deleted_matrix = await clients("A").get(path + own_task)
        assert deleted_matrix.status_code == 404
        assert deleted_matrix.json() == unknown.json()

        await soft_delete(test_db, Workspace, "b-ws")
        deleted_workspace = await clients("B").get(path + foreign_task)
        assert deleted_workspace.status_code == 404
        assert deleted_workspace.json() == unknown.json()
    finally:
        status_service._extraction_status.pop(own_task, None)
        status_service._extraction_status.pop(foreign_task, None)
