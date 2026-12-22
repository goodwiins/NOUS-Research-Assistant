"""``user_notifications`` broadcasts must be addressed (GOO-740).

``broadcast_system_notification`` used to fan an untargeted notification out
to every ``user_notifications`` subscriber in every organization. The document
processing notifications (title, document id, error text) were sent that way,
so one tenant's processing events reached everyone. An untargeted notification
now goes nowhere unless the caller opts in with ``broadcast_to_all=True``
(reserved for text that carries no user or organization data), and the
document notifications are addressed to the document's uploader, or to the
document's organization when it has no uploader.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import src.services.infrastructure.status_update_service as sus
import src.services.processing.processing_integration as pi

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _service() -> sus.StatusUpdateService:
    svc = sus.StatusUpdateService()
    svc._log_status_update = AsyncMock()  # type: ignore[method-assign]
    return svc


async def test_untargeted_notification_is_not_broadcast_to_everyone() -> None:
    svc = _service()
    with patch.object(sus, "connection_manager") as cm:
        cm.broadcast_to_channel = AsyncMock()
        cm.broadcast_to_user = AsyncMock()
        cm.broadcast_to_organization = AsyncMock()
        await svc.broadcast_system_notification(
            title="Processing Failed",
            message="Document processing failed: secret.pdf",
            notification_type="error",
        )

    cm.broadcast_to_channel.assert_not_awaited()
    cm.broadcast_to_user.assert_not_awaited()
    cm.broadcast_to_organization.assert_not_awaited()


async def test_explicit_broadcast_to_all_still_reaches_the_channel() -> None:
    svc = _service()
    with patch.object(sus, "connection_manager") as cm:
        cm.broadcast_to_channel = AsyncMock()
        await svc.broadcast_system_notification(
            title="Service Temporarily Unavailable",
            message="Please try again later.",
            notification_type="error",
            broadcast_to_all=True,
        )

    cm.broadcast_to_channel.assert_awaited_once()
    call = cm.broadcast_to_channel.await_args
    assert call is not None
    channel, message = call.args
    assert channel == sus.Channel.USER_NOTIFICATIONS.value
    assert message.target_organization is None


async def test_targeted_notification_goes_to_the_user_only() -> None:
    svc = _service()
    with patch.object(sus, "connection_manager") as cm:
        cm.broadcast_to_channel = AsyncMock()
        cm.broadcast_to_user = AsyncMock()
        await svc.broadcast_system_notification(
            title="t", message="m", target_users=["user-1"]
        )

    cm.broadcast_to_user.assert_awaited_once()
    call = cm.broadcast_to_user.await_args
    assert call is not None
    assert call.args[0] == "user-1"
    cm.broadcast_to_channel.assert_not_awaited()


async def test_error_handler_system_alerts_opt_in_to_broadcast_to_all() -> None:
    """The two generic alerts (no user or org data) keep reaching everyone."""
    from src.services.websocket import websocket_error_handler as weh

    handler = weh.WebSocketErrorHandler()
    with patch.object(weh, "status_update_service") as sus_mock:
        sus_mock.broadcast_system_notification = AsyncMock()
        ctx = AsyncMock()
        ctx.error_type = "x"
        await handler._handle_circuit_breaker_open(ctx)

    call = sus_mock.broadcast_system_notification.await_args
    assert call is not None
    assert call.kwargs.get("broadcast_to_all") is True


def _capture() -> tuple[List[Dict[str, Any]], AsyncMock]:
    calls: List[Dict[str, Any]] = []

    async def _record(**kwargs: Any) -> None:
        calls.append(kwargs)

    return calls, AsyncMock(side_effect=_record)


@pytest.mark.parametrize(
    ("uploader", "organization", "expected_calls"),
    [("owner-1", "org-1", 5), (None, "org-1", 5), (None, None, 0)],
)
async def test_processing_notifications_use_the_current_document(
    uploader: str | None, organization: str | None, expected_calls: int
) -> None:
    document = SimpleNamespace(
        uploaded_by_user_id=uploader, organization_id=organization
    )
    session = MagicMock()
    session.execute = AsyncMock(
        return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=document))
    )

    @asynccontextmanager
    async def _session() -> AsyncIterator[Any]:
        yield session

    calls, record = _capture()
    svc = pi.ProcessingIntegrationService()
    stale = {
        "user_id": "old-owner",
        "organization_id": "old-org",
        "processing_steps": [pi.ProcessingStep("s", "d", 1.0, 1.0)],
    }
    with (
        patch.object(pi, "status_update_service") as sus_mock,
        patch.object(pi, "get_async_session", _session),
    ):
        sus_mock.broadcast_system_notification = record
        sus_mock.broadcast_document_update = AsyncMock()
        await svc._broadcast_processing_start("doc-1", stale)
        await svc._broadcast_step_completion(
            "doc-1", {"completed_step": "s", "step_description": "d"}
        )
        await svc._broadcast_processing_warning("doc-1", "w", {})
        await svc._broadcast_processing_error("doc-1", "boom", stale)
        await svc._broadcast_processing_completion("doc-1", {})

    assert len(calls) == expected_calls
    for call in calls:
        assert call.get("target_users") == ([uploader] if uploader else None)
        assert call.get("target_organizations") == (
            None if uploader else [organization]
        )
        assert not call.get("broadcast_to_all")


async def test_org_fallback_reaches_only_that_organization() -> None:
    """End to end through the status service: org delivery, no channel fan-out."""
    svc = _service()
    with patch.object(sus, "connection_manager") as cm:
        cm.broadcast_to_channel = AsyncMock()
        cm.broadcast_to_user = AsyncMock()
        cm.broadcast_to_organization = AsyncMock()
        await svc.broadcast_system_notification(
            title="Processing Failed",
            message="m",
            notification_type="error",
            target_organizations=["org-1"],
        )

    cm.broadcast_to_organization.assert_awaited_once()
    call = cm.broadcast_to_organization.await_args
    assert call is not None
    assert call.args[0] == "org-1"
    cm.broadcast_to_user.assert_not_awaited()
    cm.broadcast_to_channel.assert_not_awaited()


@pytest.mark.parametrize(
    ("uploader", "expected"),
    [
        (None, {"target_users": None, "target_organizations": ["org-1"]}),
        ("owner-1", {"target_users": ["owner-1"], "target_organizations": None}),
    ],
    ids=["no_uploader", "uploader"],
)
async def test_public_entry_points_pass_the_document_targets(
    uploader: str | None, expected: Dict[str, Any]
) -> None:
    """Upload and processing notifications use the stored document's targets."""
    document = SimpleNamespace(
        uploaded_by_user_id=uploader,
        organization_id="org-1",
        document_type=pi.DocumentType.PDF,
        title="Uploaded document",
    )
    session = MagicMock()
    session.execute = AsyncMock(
        return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=document))
    )
    session.commit = AsyncMock()
    session.refresh = AsyncMock()

    @asynccontextmanager
    async def _session() -> AsyncIterator[Any]:
        yield session

    svc = pi.ProcessingIntegrationService()
    svc._update_document_status = AsyncMock()  # type: ignore[method-assign]
    step = pi.ProcessingStep("s", "d", 1.0, 1.0)
    svc._active_jobs["job-1"] = {
        "document_id": "doc-1",
        "job_id": None,
        "organization_id": "org-1",
        "user_id": uploader,
        "processing_steps": [step],
        "total_weight": 1.0,
        "completed_weight": 0.0,
        "current_step_index": 0,
        "step_times": {},
        "warnings": [],
    }

    calls, record = _capture()
    with (
        patch.object(pi, "status_update_service") as sus_mock,
        patch.object(pi, "get_async_session", _session),
        patch.object(svc, "_queue_job_for_processing", new_callable=AsyncMock) as queue,
    ):
        sus_mock.broadcast_system_notification = record
        sus_mock.broadcast_document_update = AsyncMock()
        await svc.handle_document_upload("doc-1", "caller", "caller-org")
        queue.assert_awaited_once()
        await svc.complete_step("job-1", "s")
        await svc.add_processing_warning("job-1", "w")
        await svc.complete_processing("doc-1")

    assert len(calls) == 4
    for call in calls:
        assert {
            "target_users": call.get("target_users"),
            "target_organizations": call.get("target_organizations"),
        } == expected
        assert not call.get("broadcast_to_all")
