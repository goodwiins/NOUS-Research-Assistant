"""Lock order of the draft live-editor gate (BD-3).

Matrix extraction (``trigger_extraction`` -> ``admission.reserve``) and draft
acceptance (``_register_shared_task``) lock the project's Collection row and
then the Organization row. ``_require_live_editor`` must take them in that
same order, or a concurrent draft review and matrix extract or draft start on
one project can deadlock in PostgreSQL.

Guard: ``_require_live_editor`` in
``backend/src/services/research/draft_generation_service.py`` (``def`` at
line 900, ``resolve_project`` at line 928, the Organization lock at lines
929-937; find the function by name if these have moved): the
``resolve_project`` call stands between the User lock and the Organization
lock.

Mutation check: move the ``resolve_project`` call below the Organization
``db.scalar`` statement. ``test_live_editor_locks_collection_before_organization``
then fails with ``['users', 'organizations', 'collections']``. Focused command::

    pytest -q backend/tests/unit/services/test_draft_live_editor_lock_order.py
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from src.services.research.draft_generation_service import DraftGenerationService

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_RESOLVE = "src.services.research_engine.project_access.resolve_project"


class _LockRecorder:
    """Record which table each locking statement targets, in order."""

    def __init__(self, *, org_live: bool = True) -> None:
        self.locks: list[str] = []
        self.org_id = uuid4()
        self.org_live = org_live

    async def scalar(self, statement: Any) -> Any:
        sql = str(statement.compile(dialect=postgresql.dialect()))
        if "FOR SHARE OF users" in sql:
            self.locks.append("users")
            return self.org_id
        if "FOR SHARE OF organizations" in sql:
            self.locks.append("organizations")
            return self.org_id if self.org_live else None
        raise AssertionError(f"unexpected statement: {sql}")


def _resolve_recorder(recorder: _LockRecorder) -> Any:
    async def resolve(
        db: Any, project_id: UUID, user_id: UUID, action: Any, **_kwargs: Any
    ) -> None:
        # The canonical EDIT gate takes Workspace SHARE, then Collection UPDATE.
        assert db is recorder
        recorder.locks.append("collections")

    return resolve


async def test_live_editor_locks_collection_before_organization() -> None:
    recorder = _LockRecorder()
    with patch(_RESOLVE, new=_resolve_recorder(recorder)):
        await DraftGenerationService._require_live_editor(
            recorder, uuid4(), uuid4()  # type: ignore[arg-type]
        )

    assert recorder.locks == ["users", "collections", "organizations"]


async def test_live_editor_still_rejects_inactive_organization() -> None:
    recorder = _LockRecorder(org_live=False)
    with (
        patch(_RESOLVE, new=_resolve_recorder(recorder)),
        pytest.raises(ValueError, match="Draft organization is unavailable"),
    ):
        await DraftGenerationService._require_live_editor(
            recorder, uuid4(), uuid4()  # type: ignore[arg-type]
        )

    assert recorder.locks == ["users", "collections", "organizations"]
