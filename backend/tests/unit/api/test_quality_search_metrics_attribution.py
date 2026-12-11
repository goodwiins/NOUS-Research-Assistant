"""Search quality writes must use the authenticated user's identity."""

from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from src.api.quality import quality_metrics as qm
from src.models.user import User

pytestmark = pytest.mark.unit


async def test_search_metrics_rejects_another_user_before_writing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caller = cast(User, SimpleNamespace(id=uuid4(), organization_id=uuid4()))
    track = AsyncMock()
    monkeypatch.setattr(qm.quality_metrics_service, "track_search_session", track)

    with pytest.raises(HTTPException) as exc:
        await qm.record_search_metrics(
            search_response_data={},
            search_query="private query",
            search_type="semantic",
            session_id="session-1",
            user_id=str(uuid4()),
            current_user=caller,
        )

    assert exc.value.status_code == 403
    assert exc.value.detail == "Search metrics record rejected"
    track.assert_not_awaited()


@pytest.mark.parametrize("supplied_id", [False, True])
async def test_search_metrics_attributes_all_writes_to_caller(
    monkeypatch: pytest.MonkeyPatch, supplied_id: bool
) -> None:
    caller = cast(User, SimpleNamespace(id=uuid4(), organization_id=uuid4()))
    track = AsyncMock()
    record = AsyncMock()
    collect = AsyncMock(return_value=[])
    monkeypatch.setattr(qm.quality_metrics_service, "track_search_session", track)
    monkeypatch.setattr(qm.quality_metrics_service, "record_search_event", record)
    monkeypatch.setattr(qm.quality_metrics_service, "collect_search_metrics", collect)

    result = await qm.record_search_metrics(
        search_response_data={"total_results": 0, "query_time_ms": 1},
        search_query="my query",
        search_type="semantic",
        session_id="session-1",
        user_id=str(caller.id) if supplied_id else None,
        current_user=caller,
    )

    assert result == []
    assert record.await_args is not None
    assert record.await_args.kwargs["response_time"] == 1
    assert collect.await_args is not None
    assert collect.await_args.kwargs["search_response"].search_time_ms == 1
    for write in (track, record, collect):
        call = write.await_args
        assert call is not None
        assert call.kwargs["user_id"] == str(caller.id)
        assert call.kwargs["organization_id"] == str(caller.organization_id)
