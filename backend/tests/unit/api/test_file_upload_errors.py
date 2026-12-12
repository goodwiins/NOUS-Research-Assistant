"""Safe public error handling for the file upload endpoint.

Mutation verification (2026-12-12, backend cwd; guards restored afterward):
- file_service.py:97, replace the nonblocking slot acquire with ``if False``.
  ``python -m pytest -q tests/unit/api/test_file_upload_errors.py::test_upload_slots_reject_excess_and_release_after_cancel``
  fails ``assert 2 == 1``: a second transfer enters the service.
- file_service.py:1125, replace ``upload_permit.hand_to_worker()`` with ``pass``.
  ``python -m pytest -q tests/unit/api/test_file_upload_errors.py::test_cancelled_cloud_worker_keeps_slot_after_offload_wait_expires``
  fails ``DID NOT RAISE HTTPException`` while the worker still runs.
Both focused tests pass again with the source guards restored.
"""

import asyncio
import io
import logging
from datetime import datetime, timezone
from pathlib import Path
from threading import BoundedSemaphore, Event
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException, status

from src.api.documents import files as files_module
from src.models.document import DocumentType, ProcessingStatus
from src.services.documents import file_service as file_service_module
from src.services.documents.file_service import (
    FileService,
    FileStorageError,
    FileValidationError,
)

pytestmark = pytest.mark.unit


def _upload() -> SimpleNamespace:
    return SimpleNamespace(
        filename="sample.txt",
        size=7,
        file=io.BytesIO(b"sample"),
    )


def _user() -> SimpleNamespace:
    organization = _organization()
    return SimpleNamespace(
        id="user-id",
        email="user@example.com",
        role=SimpleNamespace(value="USER"),
        is_active=True,
        organization=organization,
        can_upload_documents=lambda: True,
    )


def _organization() -> SimpleNamespace:
    return SimpleNamespace(
        id="organization-id",
        name="Test organization",
        storage_available_gb=10.0,
        can_upload_file=lambda _size: True,
    )


@pytest.mark.asyncio
async def test_upload_slots_reject_excess_and_release_after_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A saturated process never starts another storage transfer."""
    monkeypatch.setattr(file_service_module, "_UPLOAD_SLOTS", BoundedSemaphore(1))
    entered = asyncio.Event()

    async def paused_upload(**_kwargs: object) -> None:
        entered.set()
        await asyncio.Event().wait()

    service = SimpleNamespace(upload_file=AsyncMock(side_effect=paused_upload))

    async def submit() -> None:
        await files_module.upload_file(
            file=cast(Any, _upload()),
            title="Sample",
            description=None,
            tags=None,
            is_public=False,
            processing_priority="normal",
            enable_quality_check=True,
            custom_metadata=None,
            current_user=cast(Any, _user()),
            db=MagicMock(),
            file_service=cast(Any, service),
        )

    active = asyncio.create_task(submit())
    await asyncio.wait_for(entered.wait(), timeout=5)
    with pytest.raises(HTTPException) as exc_info:
        await asyncio.wait_for(submit(), timeout=1)
    assert service.upload_file.await_count == 1
    assert exc_info.value.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert exc_info.value.detail == "Too many concurrent uploads"

    active.cancel()
    with pytest.raises(asyncio.CancelledError):
        await active
    assert file_service_module._UPLOAD_SLOTS.acquire(blocking=False)
    file_service_module._UPLOAD_SLOTS.release()


@pytest.mark.asyncio
async def test_cancelled_cloud_worker_keeps_slot_after_offload_wait_expires(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A cancelled request cannot admit another transfer until its worker ends."""
    monkeypatch.setattr(file_service_module, "_UPLOAD_SLOTS", BoundedSemaphore(1))
    monkeypatch.setenv("THREAD_OFFLOAD_CANCEL_MAX_WAIT_SECONDS", "0.02")
    spool = tmp_path / "upload.bin"
    spool.write_bytes(b"content")
    entered = Event()
    release = Event()
    cleaned = Event()
    service = object.__new__(FileService)
    service._delete_stored_object = Mock(side_effect=lambda *_args: cleaned.set())

    def slow_upload(_file: Any) -> str:
        entered.set()
        release.wait(5)
        return "stored-key"

    async def submit() -> None:
        with file_service_module.admit_upload_transfer() as permit:
            await service._upload_off_loop(
                lambda key: ("supabase", key, f"supabase://{key}"),
                str(spool),
                slow_upload,
                upload_permit=permit,
            )

    active = asyncio.create_task(submit())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active

        with pytest.raises(HTTPException) as exc_info:
            with file_service_module.admit_upload_transfer():
                pass
        assert exc_info.value.status_code == status.HTTP_429_TOO_MANY_REQUESTS

        release.set()
        assert await asyncio.to_thread(cleaned.wait, 5)
        for _ in range(100):
            try:
                with file_service_module.admit_upload_transfer():
                    break
            except HTTPException:
                await asyncio.sleep(0.01)
        else:
            pytest.fail("worker completion did not release the upload slot")
        service._delete_stored_object.assert_called_once()
    finally:
        release.set()


@pytest.mark.asyncio
async def test_private_upload_metadata_stays_out_of_info_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    user = _user()
    user.email = "private-uploader@example.test"
    user.organization.name = "Private research group"
    title = "Confidential acquisition plan"
    description = "Target company and secret pricing"
    tags = "secret-project,internal-only"
    document = SimpleNamespace(
        id=uuid4(),
        title=title,
        filename="sample.txt",
        document_type=DocumentType.TEXT,
        file_size_bytes=7,
        file_size_mb=0.000007,
        mime_type="text/plain",
        processing_status=ProcessingStatus.PENDING,
        created_at=datetime(2026, 12, 10, tzinfo=timezone.utc),
    )
    service = SimpleNamespace(upload_file=AsyncMock(return_value=document))

    with caplog.at_level(logging.INFO, logger=files_module.logger.name):
        response = await files_module.upload_file(
            file=cast(Any, _upload()),
            title=title,
            description=description,
            tags=tags,
            is_public=False,
            processing_priority="normal",
            enable_quality_check=True,
            custom_metadata=None,
            current_user=cast(Any, user),
            db=MagicMock(),
            file_service=cast(Any, service),
        )

    assert response.document_id == str(document.id)
    service.upload_file.assert_awaited_once()
    for private_value in (title, description, tags, user.email, user.organization.name):
        assert private_value not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_type", [FileValidationError, FileStorageError, RuntimeError]
)
async def test_private_upload_failure_metadata_stays_out_of_logs(
    caplog: pytest.LogCaptureFixture, error_type: type[Exception]
) -> None:
    user = _user()
    user.email = "private-uploader@example.test"
    user.organization.name = "Private research group"
    title = "Confidential acquisition plan"
    description = "Target company and secret pricing"
    tags = "secret-project,internal-only"
    private_values = (title, description, tags, user.email, user.organization.name)
    service = SimpleNamespace(
        upload_file=AsyncMock(side_effect=error_type(" ".join(private_values)))
    )

    with caplog.at_level(logging.WARNING, logger=files_module.logger.name):
        with pytest.raises(HTTPException) as exc_info:
            await files_module.upload_file(
                file=cast(Any, _upload()),
                title=title,
                description=description,
                tags=tags,
                is_public=False,
                processing_priority="normal",
                enable_quality_check=True,
                custom_metadata=None,
                current_user=cast(Any, user),
                db=MagicMock(),
                file_service=cast(Any, service),
            )

    assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
    assert caplog.records
    assert all(record.exc_info is None for record in caplog.records)
    for private_value in private_values:
        assert private_value not in caplog.text


@pytest.mark.asyncio
async def test_upload_storage_failure_uses_safe_public_detail() -> None:
    user = _user()
    service = SimpleNamespace(
        upload_file=AsyncMock(
            side_effect=FileStorageError(
                "provider credentials leaked in this internal exception"
            )
        )
    )

    with pytest.raises(HTTPException) as exc_info:
        await files_module.upload_file(
            file=cast(Any, _upload()),
            title="Sample",
            description=None,
            tags=None,
            is_public=False,
            processing_priority="normal",
            enable_quality_check=True,
            custom_metadata=None,
            current_user=cast(Any, user),
            db=MagicMock(),
            file_service=cast(Any, service),
        )

    assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
    assert exc_info.value.detail == "File upload failed"
    assert "provider credentials" not in exc_info.value.detail


@pytest.mark.asyncio
async def test_upload_validation_error_is_genericized() -> None:
    """I8: FileValidation text stays server-side; client gets a stable message."""
    user = _user()
    service = SimpleNamespace(
        upload_file=AsyncMock(
            side_effect=FileValidationError("File extension '.zip' is not allowed")
        )
    )

    with pytest.raises(HTTPException) as exc_info:
        await files_module.upload_file(
            file=cast(Any, _upload()),
            title="Sample",
            description=None,
            tags=None,
            is_public=False,
            processing_priority="normal",
            enable_quality_check=True,
            custom_metadata=None,
            current_user=cast(Any, user),
            db=MagicMock(),
            file_service=cast(Any, service),
        )

    assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
    assert exc_info.value.detail == "File validation failed"
    assert ".zip" not in exc_info.value.detail


@pytest.mark.asyncio
async def test_upload_preserves_safe_http_error() -> None:
    user = _user()
    service = SimpleNamespace(
        upload_file=AsyncMock(
            side_effect=HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Identical file already exists in this organization",
            )
        )
    )

    with pytest.raises(HTTPException) as exc_info:
        await files_module.upload_file(
            file=cast(Any, _upload()),
            title="Sample",
            description=None,
            tags=None,
            is_public=False,
            processing_priority="normal",
            enable_quality_check=True,
            custom_metadata=None,
            current_user=cast(Any, user),
            db=MagicMock(),
            file_service=cast(Any, service),
        )

    assert exc_info.value.status_code == status.HTTP_409_CONFLICT
    assert exc_info.value.detail == "Identical file already exists in this organization"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("public_detail", "expected"),
    [
        ("i8-arbitrary-private-detail", "File validation failed"),
        ("File type is not allowed", "File type is not allowed"),
        (
            "File exceeds the maximum allowed size",
            "File exceeds the maximum allowed size",
        ),
        ("Insufficient storage quota", "Insufficient storage quota"),
        (
            "Document exceeds the text processing size limit",
            "Document exceeds the text processing size limit",
        ),
        (
            "Archive uploads are not supported; extract and upload the files",
            "Archive uploads are not supported; extract and upload the files",
        ),
        (
            "Legacy XLS files are unsupported; save as XLSX or CSV",
            "Legacy XLS files are unsupported; save as XLSX or CSV",
        ),
        (
            "Spreadsheet exceeds the processing size limit",
            "Spreadsheet exceeds the processing size limit",
        ),
    ],
)
async def test_upload_validation_error_returns_curated_public_detail(
    public_detail: str, expected: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Codex P2 on #1733: actionable validation reasons survive via public_detail."""
    user = _user()
    service = SimpleNamespace(
        upload_file=AsyncMock(
            side_effect=FileValidationError("private", public_detail=public_detail)
        )
    )

    with pytest.raises(HTTPException) as exc_info:
        await files_module.upload_file(
            file=cast(Any, _upload()),
            title="Sample",
            description=None,
            tags=None,
            is_public=False,
            processing_priority="normal",
            enable_quality_check=True,
            custom_metadata=None,
            current_user=cast(Any, user),
            db=MagicMock(),
            file_service=cast(Any, service),
        )

    assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
    assert exc_info.value.detail == expected
    assert "private" not in exc_info.value.detail
    assert "private" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


@pytest.mark.parametrize(
    ("filename", "size", "expected"),
    [
        ("big.txt", 10_000, "File exceeds the maximum allowed size"),
        (
            "bundle.zip",
            7,
            "Archive uploads are not supported; extract and upload the files",
        ),
        ("tool.exe", 7, "File type is not allowed"),
        (
            "legacy.xls",
            7,
            "Legacy XLS files are unsupported; save as XLSX or CSV",
        ),
    ],
)
def test_validate_file_sets_curated_public_detail(
    filename: str, size: int, expected: str
) -> None:
    from src.services.documents.file_service import FileService

    upload = SimpleNamespace(filename=filename, size=size, file=io.BytesIO(b"x"))
    org = SimpleNamespace(
        max_file_size_bytes=1_000,
        storage_available_gb=10.0,
        can_upload_file=lambda _size: True,
    )

    with pytest.raises(FileValidationError) as exc_info:
        FileService.validate_file(
            cast(Any, MagicMock()), cast(Any, upload), cast(Any, None), cast(Any, org)
        )

    assert exc_info.value.public_detail == expected


def test_validate_file_quota_sets_curated_public_detail() -> None:
    from src.services.documents.file_service import FileService

    upload = SimpleNamespace(filename="a.txt", size=7, file=io.BytesIO(b"x"))
    org = SimpleNamespace(
        max_file_size_bytes=1_000,
        storage_available_gb=0.0,
        can_upload_file=lambda _size: False,
    )

    with pytest.raises(FileValidationError) as exc_info:
        FileService.validate_file(
            cast(Any, MagicMock()), cast(Any, upload), cast(Any, None), cast(Any, org)
        )

    assert exc_info.value.public_detail == "Insufficient storage quota"
