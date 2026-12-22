"""Processing diagnostics stay in storage, not client status payloads."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.api.documents import files as files_api
from src.api.documents.processing import ProcessingJobResponse
from src.core.processing_error_policy import (
    PUBLIC_PROCESSING_ERROR,
    public_processing_event_data,
)
from src.models.document import Document, DocumentType, ProcessingStatus
from src.models.processing import JobPriority, JobStatus, JobType, ProcessingJob
from src.services.documents import document_realtime_service as drs
from src.services.infrastructure import status_update_service as sus
from src.services.processing import processing_integration as pis

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

SECRET = "synthetic-storage-secret-do-not-send"
SAFE_WARNING = "Document processing encountered a warning."


async def test_structured_errors_fail_closed_without_changing_counters() -> None:
    stored: dict[str, Any] = {
        "errors": {"detail": SECRET, "unknown_key": SECRET},
        "nested": {"errors": {"opaque": SECRET}},
        "numeric": {"errors": 2},
        "boolean": {"errors": True},
        "empty_object": {"errors": {}},
        "empty_list": {"errors": []},
    }

    public = public_processing_event_data(stored)

    assert public["errors"] == PUBLIC_PROCESSING_ERROR
    assert public["nested"]["errors"] == PUBLIC_PROCESSING_ERROR
    assert public["numeric"]["errors"] == 2
    assert public["boolean"]["errors"] == PUBLIC_PROCESSING_ERROR
    assert public["empty_object"]["errors"] == PUBLIC_PROCESSING_ERROR
    assert public["empty_list"]["errors"] == []
    assert SECRET not in repr(public)
    assert stored["errors"]["detail"] == SECRET


async def test_job_public_serializer_hides_structured_result_errors() -> None:
    job = ProcessingJob(
        id=uuid4(),
        organization_id=uuid4(),
        job_type=JobType.DOCUMENT_INGESTION,
        status=JobStatus.FAILED,
        priority=JobPriority.NORMAL,
        retry_count=0,
        max_retries=3,
        result={
            "errors": {"detail": SECRET},
            "warnings": [SECRET],
            "processed_count": 3,
        },
    )

    public = job.to_dict()

    assert public["result"]["errors"] == PUBLIC_PROCESSING_ERROR
    assert public["result"]["warnings"] == [SAFE_WARNING]
    assert public["result"]["processed_count"] == 3
    assert SECRET not in repr(public)
    assert job.result["errors"]["detail"] == SECRET


async def test_warning_fields_fail_closed_without_changing_counters() -> None:
    stored: dict[str, Any] = {
        "warning": SECRET,
        "warnings": [SECRET, {"detail": SECRET}],
        "processing_warnings": [SECRET, {"detail": SECRET}],
        "provider_warning": SECRET,
        "nested": {"warnings": {"opaque": SECRET}},
        "numeric": {"warnings": 2},
        "numeric_suffix": {"processing_warnings": 2},
        "boolean": {"warnings": True},
    }

    public = public_processing_event_data(stored)

    assert public["warning"] == SAFE_WARNING
    assert public["warnings"] == [SAFE_WARNING, SAFE_WARNING]
    assert public["processing_warnings"] == [SAFE_WARNING, SAFE_WARNING]
    assert public["provider_warning"] == SAFE_WARNING
    assert public["nested"]["warnings"] == SAFE_WARNING
    assert public["numeric"]["warnings"] == 2
    assert public["numeric_suffix"]["processing_warnings"] == 2
    assert public["boolean"]["warnings"] == SAFE_WARNING
    assert SECRET not in repr(public)
    assert stored["nested"]["warnings"]["opaque"] == SECRET


@pytest.mark.parametrize("stored_result", [[{"error": SECRET}], SECRET])
async def test_job_public_serializer_hides_non_dict_result(
    stored_result: Any,
) -> None:
    job = ProcessingJob(
        id=uuid4(),
        organization_id=uuid4(),
        job_type=JobType.DOCUMENT_INGESTION,
        status=JobStatus.FAILED,
        priority=JobPriority.NORMAL,
        retry_count=0,
        max_retries=3,
        result=stored_result,
        created_at=datetime.now(timezone.utc),
        progress_percentage=0.0,
    )

    public = job.to_dict()
    response = ProcessingJobResponse(**public)

    assert public["result"] == {"error": PUBLIC_PROCESSING_ERROR}
    assert response.result == {"error": PUBLIC_PROCESSING_ERROR}
    assert SECRET not in repr(public)
    assert job.result == stored_result


@pytest.mark.parametrize(
    ("stored_metadata", "expected_metadata"),
    [
        ({"processing_warnings": [SECRET]}, {"processing_warnings": [SAFE_WARNING]}),
        ([{"error": SECRET}], {}),
    ],
)
async def test_file_routes_hide_historical_document_metadata(
    stored_metadata: Any, expected_metadata: dict[str, Any]
) -> None:
    document = Document(
        id=uuid4(),
        title="Report",
        filename="report.pdf",
        file_path="private/report.pdf",
        file_size_bytes=2048,
        mime_type="application/pdf",
        document_type=DocumentType.PDF,
        processing_status=ProcessingStatus.COMPLETED,
        tags=[],
        is_public=False,
        content_text="body",
        document_metadata=stored_metadata,
        organization_id=uuid4(),
        uploaded_by_user_id=uuid4(),
        processing_retry_count=0,
    )
    query_result = MagicMock()
    query_result.scalars.return_value.first.return_value = document
    db = SimpleNamespace(execute=AsyncMock(return_value=query_result))
    organization = SimpleNamespace(id=document.organization_id)
    user = SimpleNamespace(id=document.uploaded_by_user_id)

    file_response = await files_api.get_file_info(
        document.id, current_user=user, organization=organization, db=db
    )
    metadata_response = await files_api.get_file_metadata(
        document.id, current_user=user, organization=organization, db=db
    )

    assert file_response["file"]["document_metadata"] == expected_metadata
    assert metadata_response["metadata"] == expected_metadata
    assert SECRET not in repr(file_response)
    assert SECRET not in repr(metadata_response)
    assert document.document_metadata == stored_metadata


def _session_for(
    row: object,
) -> Callable[[], AbstractAsyncContextManager[SimpleNamespace]]:
    result = MagicMock()
    result.scalar_one_or_none.return_value = row
    session = SimpleNamespace(execute=AsyncMock(return_value=result))

    @asynccontextmanager
    async def _session() -> AsyncIterator[SimpleNamespace]:
        yield session

    return _session


async def test_document_broadcast_projects_stored_and_progress_errors() -> None:
    document = SimpleNamespace(
        id=uuid4(),
        title="A document",
        filename="file.pdf",
        document_type=SimpleNamespace(value="pdf"),
        processing_started_at=None,
        processing_completed_at=None,
        processing_error=SECRET,
        processing_retry_count=1,
        organization_id=uuid4(),
        uploaded_by_user_id=uuid4(),
    )
    progress = sus.ProcessingProgress(
        document_id=str(document.id),
        current_step="text extraction",
        total_steps=1,
        completed_steps=0,
        progress_percentage=0,
        estimated_remaining_seconds=None,
        current_operation="text extraction",
        step_details={"error": SECRET},
        warnings=[SECRET],
        errors=[SECRET],
    )
    service = sus.StatusUpdateService()

    with (
        patch.object(sus, "get_async_session", _session_for(document)),
        patch.object(sus, "connection_manager") as manager,
        patch.object(service, "_queue_update", new_callable=AsyncMock) as queue_update,
        patch.object(
            service, "_log_status_update", new_callable=AsyncMock
        ) as log_update,
    ):
        manager.broadcast_to_user = AsyncMock()
        await service.broadcast_document_update(
            str(document.id), ProcessingStatus.FAILED, progress=progress, error=SECRET
        )

    broadcast_call = manager.broadcast_to_user.await_args
    assert broadcast_call is not None
    message = broadcast_call.args[1]
    assert message.data["processing_error"] == PUBLIC_PROCESSING_ERROR
    assert message.data["warnings"] == [SAFE_WARNING]
    assert message.data["errors"] == [PUBLIC_PROCESSING_ERROR]
    assert message.data["step_details"]["error"] == PUBLIC_PROCESSING_ERROR
    assert SECRET not in repr(message.data)
    queue_call = queue_update.await_args
    assert queue_call is not None
    assert SECRET not in repr(queue_call.args[2])
    log_call = log_update.await_args
    assert log_call is not None
    assert SECRET not in repr(log_call.kwargs["update_data"])
    assert document.processing_error == SECRET
    assert progress.warnings == [SECRET]


async def test_job_broadcast_projects_explicit_and_stored_errors() -> None:
    job = SimpleNamespace(
        id=uuid4(),
        job_type=SimpleNamespace(value="text_extraction"),
        priority=SimpleNamespace(value=2),
        progress_percentage=0,
        current_step=None,
        total_steps=1,
        completed_steps=0,
        started_at=None,
        completed_at=None,
        duration_seconds=None,
        error_message=SECRET,
        retry_count=0,
        document=None,
        organization_id=uuid4(),
        created_by_user_id=uuid4(),
    )
    service = sus.StatusUpdateService()

    with (
        patch.object(sus, "get_async_session", _session_for(job)),
        patch.object(sus, "connection_manager") as manager,
        patch.object(service, "_queue_update", new_callable=AsyncMock) as queue_update,
        patch.object(service, "_log_status_update", new_callable=AsyncMock),
    ):
        manager.broadcast_to_user = AsyncMock()
        await service.broadcast_job_update(str(job.id), JobStatus.FAILED, error=SECRET)

    broadcast_call = manager.broadcast_to_user.await_args
    assert broadcast_call is not None
    message = broadcast_call.args[1]
    assert message.data["error_message"] == PUBLIC_PROCESSING_ERROR
    assert SECRET not in repr(message.data)
    queue_call = queue_update.await_args
    assert queue_call is not None
    assert SECRET not in repr(queue_call.args[2])
    assert job.error_message == SECRET


async def test_event_broadcast_and_history_project_old_error_fields() -> None:
    event = drs.ProcessingEvent(
        event_id=str(uuid4()),
        event_type=drs.ProcessingEventType.PROCESSING_FAILED,
        document_id=str(uuid4()),
        user_id=str(uuid4()),
        organization_id=str(uuid4()),
        data={
            "error": SECRET,
            "errors": [SECRET],
            "step_details": {"error": SECRET},
            "nested": {"errors": {"detail": SECRET}},
            "warning": SECRET,
            "warnings": [SECRET, {"detail": SECRET}],
        },
        metadata={
            "error_message": SECRET,
            "errors": {"unknown_key": SECRET},
            "warnings": {"unknown_key": SECRET},
        },
    )
    service = drs.DocumentRealtimeService()

    with (
        patch.object(drs, "connection_manager") as manager,
        patch.object(service, "_log_event_to_database", new_callable=AsyncMock),
    ):
        manager.broadcast_to_user = AsyncMock()
        manager.broadcast_to_organization = AsyncMock()
        await service._process_event(event)

    manager.broadcast_to_user.assert_awaited_once()
    broadcast_call = manager.broadcast_to_organization.await_args
    assert broadcast_call is not None
    message = broadcast_call.args[1]
    assert SECRET not in repr(message.data)
    assert message.data["event"]["data"]["error"] == PUBLIC_PROCESSING_ERROR
    assert message.data["event"]["data"]["errors"] == [PUBLIC_PROCESSING_ERROR]
    assert message.data["event"]["data"]["nested"]["errors"] == PUBLIC_PROCESSING_ERROR
    assert message.data["event"]["metadata"]["error_message"] == PUBLIC_PROCESSING_ERROR
    assert message.data["event"]["metadata"]["errors"] == PUBLIC_PROCESSING_ERROR
    assert message.data["event"]["data"]["warning"] == SAFE_WARNING
    assert message.data["event"]["data"]["warnings"] == [SAFE_WARNING, SAFE_WARNING]
    assert message.data["event"]["metadata"]["warnings"] == SAFE_WARNING
    history = await service.get_document_event_history(event.document_id)
    assert SECRET not in repr(history)
    assert event.data["error"] == SECRET
    assert event.data["nested"]["errors"]["detail"] == SECRET
    assert event.data["warnings"][0] == SECRET


async def test_processing_notifications_are_tenant_scoped_and_safe() -> None:
    document_id = str(uuid4())
    organization_id = uuid4()
    service = pis.ProcessingIntegrationService()
    steps = [pis.ProcessingStep("text_extraction", "Extracting text", 1.0, 1.0)]

    with (
        patch.object(
            pis,
            "get_async_session",
            _session_for(
                SimpleNamespace(
                    organization_id=organization_id, uploaded_by_user_id=None
                )
            ),
        ),
        patch.object(sus, "connection_manager") as manager,
        patch.object(
            pis.status_update_service,
            "broadcast_document_update",
            new_callable=AsyncMock,
        ) as document_update,
        patch.object(
            pis.status_update_service, "_log_status_update", new_callable=AsyncMock
        ) as log_update,
    ):
        manager.broadcast_to_organization = AsyncMock()
        manager.broadcast_to_channel = AsyncMock()

        await service._broadcast_processing_start(
            document_id, {"processing_steps": steps}
        )
        await service._broadcast_step_completion(
            document_id,
            {"completed_step": steps[0].name, "step_description": steps[0].description},
        )
        await service._broadcast_processing_warning(document_id, SECRET, {})
        await service._broadcast_processing_error(document_id, SECRET, {})
        await service._broadcast_processing_completion(document_id, {})

    assert manager.broadcast_to_organization.await_count == 5
    assert manager.broadcast_to_channel.await_count == 0
    assert log_update.await_count == 5
    assert document_update.await_count == 3
    assert document_update.await_args_list[1].kwargs["error"] == PUBLIC_PROCESSING_ERROR
    for call in manager.broadcast_to_organization.await_args_list:
        assert call.args[0] == str(organization_id)
        assert SECRET not in repr(call.args[1].data)
    for call in log_update.await_args_list:
        assert call.kwargs["target_organizations"] == [str(organization_id)]
        assert SECRET not in repr(call.kwargs["update_data"])


async def test_processing_notification_skips_missing_organization() -> None:
    document_id = str(uuid4())
    service = pis.ProcessingIntegrationService()

    with (
        patch.object(pis, "get_async_session", _session_for(None)),
        patch.object(sus, "connection_manager") as manager,
        patch.object(
            pis.status_update_service,
            "broadcast_document_update",
            new_callable=AsyncMock,
        ),
        patch.object(
            pis.status_update_service, "_log_status_update", new_callable=AsyncMock
        ) as log_update,
    ):
        manager.broadcast_to_organization = AsyncMock()
        manager.broadcast_to_channel = AsyncMock()
        await service._broadcast_processing_error(document_id, SECRET, {})

    manager.broadcast_to_organization.assert_not_awaited()
    manager.broadcast_to_channel.assert_not_awaited()
    log_update.assert_not_awaited()
