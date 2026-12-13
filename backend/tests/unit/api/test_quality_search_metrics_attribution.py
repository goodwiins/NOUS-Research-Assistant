"""Search quality writes must use the authenticated user's identity."""

from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from src.api.quality import quality_metrics as qm
from src.core.dependencies import get_current_user
from src.models.user import User

pytestmark = pytest.mark.unit


async def test_search_metrics_rejects_another_user_before_writing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caller = cast(User, SimpleNamespace(id=uuid4(), organization_id=uuid4()))
    track = AsyncMock(return_value=SimpleNamespace(session_id="caller-session"))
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
    track = AsyncMock(return_value=SimpleNamespace(session_id="caller-session"))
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
    assert track.await_args.kwargs["caller_bound"] is True
    assert record.await_args.kwargs["session_id"] == "caller-session"
    assert record.await_args.kwargs["response_time"] == 1
    assert collect.await_args is not None
    assert collect.await_args.kwargs["search_response"].search_time_ms == 1
    for write in (track, record, collect):
        call = write.await_args
        assert call is not None
        assert call.kwargs["user_id"] == str(caller.id)
        assert call.kwargs["organization_id"] == str(caller.organization_id)


def test_mounted_metrics_route_uses_caller_bound_session_for_any_token(
    monkeypatch: pytest.MonkeyPatch, test_app, test_client
) -> None:
    caller = cast(User, SimpleNamespace(id=uuid4(), organization_id=uuid4()))
    test_app.dependency_overrides[get_current_user] = lambda: caller
    track = AsyncMock(return_value=SimpleNamespace(session_id="caller-session"))
    record = AsyncMock()
    collect = AsyncMock(return_value=[])
    monkeypatch.setattr(qm.quality_metrics_service, "track_search_session", track)
    monkeypatch.setattr(qm.quality_metrics_service, "record_search_event", record)
    monkeypatch.setattr(qm.quality_metrics_service, "collect_search_metrics", collect)
    try:
        responses = [
            test_client.post(
                "/api/v1/analytics/quality/metrics/search",
                params={
                    "search_query": "my query",
                    "search_type": "semantic",
                    "session_id": token,
                },
                json={"total_results": 0, "query_time_ms": 1},
            )
            for token in ("foreign-token", "unused-token")
        ]
    finally:
        test_app.dependency_overrides.pop(get_current_user, None)

    assert [(response.status_code, response.json()) for response in responses] == [
        (200, []),
        (200, []),
    ]
    assert track.await_count == 2
    assert record.await_count == 2
    assert all(call.kwargs["caller_bound"] is True for call in track.await_args_list)
    assert all(
        call.kwargs["session_id"] == "caller-session" for call in record.await_args_list
    )
