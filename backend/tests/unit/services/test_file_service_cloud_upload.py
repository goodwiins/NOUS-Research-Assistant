"""Regression coverage for lazy cloud upload helper initialization."""

import asyncio
import hashlib
import io
import sys
import tempfile
import threading
import types
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from src.core.config import settings
from src.models.document import DocumentType
from src.services.documents.file_service import (
    FileService,
    FileStorageError,
    FileValidationError,
)

pytestmark = pytest.mark.unit


class _ChunkedUpload:
    def __init__(self, content: bytes, filename: str = "sample.txt"):
        self.filename = filename
        self.size = len(content)
        self.file = io.BytesIO(content)
        self._stream = io.BytesIO(content)

    async def read(self, size: int = -1) -> bytes:
        return self._stream.read(size)

    async def seek(self, offset: int) -> None:
        self._stream.seek(offset)


class _GeneratedUpload:
    """Large upload fixture that refuses an unbounded service read."""

    def __init__(self, size: int, fill: bytes):
        self.filename = "sample.txt"
        self.size = size
        self.fill = fill
        self.remaining = size
        self.read_sizes: list[int] = []

    async def read(self, size: int = -1) -> bytes:
        assert 0 < size <= 1024 * 1024
        self.read_sizes.append(size)
        await asyncio.sleep(0)
        count = min(size, self.remaining)
        self.remaining -= count
        return self.fill * count

    async def seek(self, offset: int) -> None:
        assert offset == 0
        self.remaining = self.size


class _UploadDB:
    """AsyncSession-shaped double: no sync ``.query`` (GOO-333)."""

    def __init__(self, duplicate_row: Any = None) -> None:
        self.commit_calls = 0
        self.rollback_calls = 0
        self.added: list[Any] = []
        self.statements: list[Any] = []
        self.duplicate_row = duplicate_row

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        # upload_file flushes each INSERT before its COMMIT window (IN-3).
        pass

    async def commit(self) -> None:
        self.commit_calls += 1

    async def refresh(self, _obj: Any) -> None:
        pass

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        row = self.duplicate_row
        return SimpleNamespace(rowcount=1, first=lambda: row)

    async def rollback(self) -> None:
        self.rollback_calls += 1


class _S3Recorder:
    instances: list[Any] = []

    def __init__(self) -> None:
        self.uploads: list[Any] = []
        self.threads: list[threading.Thread] = []
        _S3Recorder.instances.append(self)

    def upload_fileobj(self, fileobj: Any, key: str, content_type: str) -> str:
        self.uploads.append((fileobj.read(), key, content_type))
        self.threads.append(threading.current_thread())
        return key


class _SupabaseRecorder:
    instances: list[Any] = []

    def __init__(self) -> None:
        self.uploads: list[Any] = []
        self.threads: list[threading.Thread] = []
        _SupabaseRecorder.instances.append(self)

    def upload_fileobj(
        self, fileobj: Any, bucket: str, key: str, content_type: str
    ) -> str:
        self.uploads.append((fileobj.read(), bucket, key, content_type))
        self.threads.append(threading.current_thread())
        return f"{bucket}/{key}"


def _make_service(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend: str
) -> FileService:
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(settings, "STORAGE_BACKEND", backend)
    monkeypatch.setattr(settings, "SUPABASE_STORAGE_ENABLED", False)

    service = FileService(cast(Any, _UploadDB()))

    def _validate_file(_file: Any, _user: Any, _org: Any) -> dict[str, Any]:
        return {
            "mime_type": "text/plain",
            "file_size": 18,
            "document_type": DocumentType.TEXT,
        }

    setattr(service, "validate_file", _validate_file)
    return service


@pytest.mark.asyncio
async def test_concurrent_large_local_saves_use_bounded_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = _make_service(monkeypatch, tmp_path, "local")
    uploads = [_GeneratedUpload(8 * 1024 * 1024, bytes([65 + i])) for i in range(6)]
    paths = [tmp_path / f"upload_{i}.txt" for i in range(len(uploads))]

    await asyncio.gather(
        *(
            service.save_file(cast(Any, upload), str(path))
            for upload, path in zip(uploads, paths)
        )
    )

    for upload, path in zip(uploads, paths):
        assert path.stat().st_size == upload.size
        assert (
            service.calculate_file_hash(str(path))
            == hashlib.sha256(upload.fill * upload.size).hexdigest()
        )
        assert len(upload.read_sizes) == 9  # eight chunks and EOF
        assert max(upload.read_sizes) == 1024 * 1024


@pytest.mark.asyncio
async def test_local_save_removes_partial_file_on_cancel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = _make_service(monkeypatch, tmp_path, "local")
    started = asyncio.Event()

    class CancelledUpload:
        async def read(self, size: int) -> bytes:
            assert size == 1024 * 1024
            if not started.is_set():
                started.set()
                return b"x" * size
            await asyncio.Event().wait()
            return b""

    path = tmp_path / "cancelled.txt"
    task = asyncio.create_task(
        service.save_file(cast(Any, CancelledUpload()), str(path))
    )
    await started.wait()
    # The second read can block before the first aiofiles write finishes.
    for _ in range(100):
        if path.exists() and path.stat().st_size:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not path.exists()


@pytest.mark.asyncio
async def test_cancelled_cloud_spool_removes_partial_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = _make_service(monkeypatch, tmp_path, "supabase")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    started = asyncio.Event()

    class CancelledUpload:
        def __init__(self) -> None:
            self.calls = 0

        async def read(self, size: int) -> bytes:
            assert size == 1024 * 1024
            self.calls += 1
            if self.calls == 1:
                return b"x" * size
            started.set()
            await asyncio.Event().wait()
            return b""

        async def seek(self, offset: int) -> None:
            assert offset == 0

    task = asyncio.create_task(service._spool_and_hash(cast(Any, CancelledUpload())))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not list(tmp_path.glob("upload_*.bin"))


@pytest.mark.asyncio
async def test_local_hash_failure_removes_saved_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = _make_service(monkeypatch, tmp_path, "local")

    def fail_hash(_path: str) -> str:
        raise OSError("hash failed")

    monkeypatch.setattr(service, "calculate_file_hash", fail_hash)
    with pytest.raises(FileStorageError):
        await service.upload_file(
            cast(Any, _ChunkedUpload(b"large payload")),
            "Sample",
            cast(Any, SimpleNamespace(id=uuid.uuid4())),
            cast(Any, SimpleNamespace(id=uuid.uuid4())),
        )
    assert not [p for p in (tmp_path / "uploads").rglob("*") if p.is_file()]


def _patch_supabase_helper(monkeypatch: pytest.MonkeyPatch, helper_cls: Any) -> None:
    # The repository's root ``supabase/`` migration directory is a namespace
    # package on the test import path, so provide the third-party symbols that
    # ``src.core.supabase_client`` imports before patching its helper class.
    supabase_package = types.ModuleType("supabase")
    setattr(supabase_package, "Client", object)
    setattr(supabase_package, "create_client", MagicMock())
    monkeypatch.setitem(sys.modules, "supabase", supabase_package)
    monkeypatch.setattr("src.core.supabase_client.StorageHelper", helper_cls)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["s3", "supabase"])
async def test_cloud_upload_lazily_constructs_helper_and_streams_bytes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend: str
) -> None:
    payload = b"bytes must arrive intact"
    db = _UploadDB()
    service = _make_service(monkeypatch, tmp_path, backend)
    setattr(service, "db", db)
    user = SimpleNamespace(id=uuid.uuid4())
    organization = SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(
        "src.tasks.processing_tasks.process_document_ingestion", MagicMock()
    )

    if backend == "s3":
        _S3Recorder.instances = []
        monkeypatch.setattr("src.core.s3_client.S3StorageHelper", _S3Recorder)
    else:
        _SupabaseRecorder.instances = []
        _patch_supabase_helper(monkeypatch, _SupabaseRecorder)

    assert service._s3_helper is None
    assert service._storage_helper is None

    document = await service.upload_file(
        cast(Any, _ChunkedUpload(payload)),
        "Sample",
        cast(Any, user),
        cast(Any, organization),
    )

    recorder_cls: Any = _S3Recorder if backend == "s3" else _SupabaseRecorder
    assert len(recorder_cls.instances) == 1
    helper = recorder_cls.instances[0]
    assert helper.uploads[0][0] == payload
    assert (
        service.s3_helper is helper
        if backend == "s3"
        else service.storage_helper is helper
    )
    assert document.storage_backend == backend
    assert not list(tmp_path.glob("upload_*.bin"))
    # GOO-643 IS-1: the blocking SDK upload runs off the event-loop thread.
    assert helper.threads and helper.threads[0] is not threading.current_thread()


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["s3", "supabase"])
async def test_cloud_helper_failure_rolls_back_and_removes_spool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend: str
) -> None:
    payload = b"bytes that fail"
    db = _UploadDB()
    service = _make_service(monkeypatch, tmp_path, backend)
    setattr(service, "db", db)
    user = SimpleNamespace(id=uuid.uuid4())
    organization = SimpleNamespace(id=uuid.uuid4())
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    if backend == "s3":
        _S3Recorder.instances = []

        class FailingS3(_S3Recorder):
            def upload_fileobj(self, fileobj: Any, key: str, content_type: str) -> str:
                self.uploads.append((fileobj.read(), key, content_type))
                raise RuntimeError("provider secret must stay private")

        monkeypatch.setattr("src.core.s3_client.S3StorageHelper", FailingS3)
        recorder_cls: Any = FailingS3
    else:
        _SupabaseRecorder.instances = []

        class FailingSupabase(_SupabaseRecorder):
            def upload_fileobj(
                self, fileobj: Any, bucket: str, key: str, content_type: str
            ) -> str:
                self.uploads.append((fileobj.read(), bucket, key, content_type))
                raise RuntimeError("provider secret must stay private")

        _patch_supabase_helper(monkeypatch, FailingSupabase)
        recorder_cls = FailingSupabase

    with pytest.raises(FileStorageError):
        await service.upload_file(
            cast(Any, _ChunkedUpload(payload)),
            "Sample",
            cast(Any, user),
            cast(Any, organization),
        )

    assert len(recorder_cls.instances) == 1
    assert recorder_cls.instances[0].uploads[0][0] == payload
    assert db.rollback_calls == 1
    assert not list(tmp_path.glob("upload_*.bin"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "safe_error",
    [
        FileValidationError("File extension '.zip' is not allowed"),
        HTTPException(status_code=409, detail="Identical file already exists"),
    ],
)
async def test_safe_upload_errors_survive_service_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, safe_error: Exception
) -> None:
    service = _make_service(monkeypatch, tmp_path, "s3")

    def _raise_safe_error(*_args: Any) -> dict[str, Any]:
        raise safe_error

    setattr(service, "validate_file", _raise_safe_error)

    with pytest.raises(type(safe_error)) as exc_info:
        await service.upload_file(
            cast(Any, _ChunkedUpload(b"safe error")),
            "Sample",
            cast(Any, SimpleNamespace(id=uuid.uuid4())),
            cast(Any, SimpleNamespace(id=uuid.uuid4())),
        )

    assert str(exc_info.value) == str(safe_error)
    assert getattr(service.db, "rollback_calls") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["s3", "supabase", "local"])
async def test_duplicate_upload_returns_409_before_storage_work(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend: str
) -> None:
    """GOO-333: the async session must reach the 409 (was a swallowed .query)."""
    db = _UploadDB(duplicate_row=SimpleNamespace(id=uuid.uuid4()))
    service = _make_service(monkeypatch, tmp_path, backend)
    setattr(service, "db", db)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    _S3Recorder.instances = []
    _SupabaseRecorder.instances = []
    monkeypatch.setattr("src.core.s3_client.S3StorageHelper", _S3Recorder)
    _patch_supabase_helper(monkeypatch, _SupabaseRecorder)

    with pytest.raises(HTTPException) as exc_info:
        await service.upload_file(
            cast(Any, _ChunkedUpload(b"same bytes twice")),
            "Sample",
            cast(Any, SimpleNamespace(id=uuid.uuid4())),
            cast(Any, SimpleNamespace(id=uuid.uuid4())),
        )

    assert exc_info.value.status_code == 409
    assert db.added == [] and db.commit_calls == 0
    assert not any(r.uploads for r in _S3Recorder.instances)
    assert not any(r.uploads for r in _SupabaseRecorder.instances)
    assert not list(tmp_path.glob("upload_*.bin"))
    assert not [p for p in (tmp_path / "uploads").rglob("*") if p.is_file()]


@pytest.mark.asyncio
async def test_duplicate_lookup_is_org_scoped_and_matches_legacy_hash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from sqlalchemy.dialects import postgresql

    db = _UploadDB()
    service = _make_service(monkeypatch, tmp_path, "s3")
    setattr(service, "db", db)

    await service._assert_not_duplicate("a" * 64, str(uuid.uuid4()))

    sql = str(db.statements[0].compile(dialect=postgresql.dialect()))
    assert "documents.organization_id" in sql
    assert "documents.checksum_sha256" in sql
    assert "documents.document_metadata ->> " in sql
    assert "is_deleted IS NOT true" in sql


@pytest.mark.asyncio
@pytest.mark.parametrize("cancels", [1, 2])
@pytest.mark.parametrize("backend", ["s3", "supabase"])
async def test_cancelled_upload_deletes_the_object_once_it_lands(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend: str, cancels: int
) -> None:
    """GOO-643 review: cancelling the request while the upload thread runs
    must not orphan the object the thread goes on to store."""
    import asyncio

    entered = threading.Event()
    release = threading.Event()
    service = _make_service(monkeypatch, tmp_path, backend)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    class SlowS3(_S3Recorder):
        def upload_fileobj(self, fileobj: Any, key: str, content_type: str) -> str:
            entered.set()
            release.wait(timeout=5)
            return super().upload_fileobj(fileobj, key, content_type)

    class SlowSupabase(_SupabaseRecorder):
        def upload_fileobj(
            self, fileobj: Any, bucket: str, key: str, content_type: str
        ) -> str:
            entered.set()
            release.wait(timeout=5)
            return super().upload_fileobj(fileobj, bucket, key, content_type)

    if backend == "s3":
        _S3Recorder.instances = []
        monkeypatch.setattr("src.core.s3_client.S3StorageHelper", SlowS3)
    else:
        _SupabaseRecorder.instances = []
        _patch_supabase_helper(monkeypatch, SlowSupabase)

    deleted: list[tuple[Any, ...]] = []

    def _record_delete(*identity: Any) -> None:
        deleted.append(identity)

    setattr(service, "_delete_stored_object", _record_delete)

    task = asyncio.create_task(
        service.upload_file(
            cast(Any, _ChunkedUpload(b"cancel me mid-upload")),
            "Sample",
            cast(Any, SimpleNamespace(id=uuid.uuid4())),
            cast(Any, SimpleNamespace(id=uuid.uuid4())),
        )
    )
    assert await asyncio.to_thread(entered.wait, 5)
    for _ in range(cancels):  # GOO-693: a second cancel used to skip the delete
        task.cancel()
        await asyncio.sleep(0.05)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(deleted) == 1
    stored_backend, storage_path, _file_path = deleted[0]
    assert stored_backend == backend and storage_path
    assert not list(tmp_path.glob("upload_*.bin"))
