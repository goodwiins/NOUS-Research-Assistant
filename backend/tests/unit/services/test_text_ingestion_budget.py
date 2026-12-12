"""Plain-text ingestion rejects resource floods before worker expansion."""

import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import pytest

from src.models.document import Document, DocumentType
from src.services.documents.file_service import FileService, FileValidationError
from src.services.documents.text_ingestion_budget import (
    MAX_TEXT_INGESTION_BYTES,
    MAX_TEXT_INGESTION_SENTENCES,
    MAX_TEXT_INGESTION_TOKENS,
    TextIngestionLimitExceeded,
    check_text_density,
    check_text_file_size,
)
from src.services.processing.processing_service import ProcessingPipeline

pytestmark = pytest.mark.unit


def _document(path: Path, *, reported_size: int | None = None) -> Document:
    return cast(
        Document,
        SimpleNamespace(
            id="text-document",
            filename=path.name,
            file_path=str(path),
            file_size_bytes=(
                path.stat().st_size if reported_size is None else reported_size
            ),
            storage_backend="local",
            storage_path=None,
            document_type=DocumentType.TEXT,
        ),
    )


def _validate_text_upload(
    size: int, *, filename: str = "notes.txt", sniffed: str = "text/plain"
) -> dict[str, Any]:
    upload = SimpleNamespace(filename=filename, size=size, file=io.BytesIO(b"text"))
    organization = SimpleNamespace(
        max_file_size_bytes=100 * 1024 * 1024,
        can_upload_file=lambda _size: True,
    )
    with patch(
        "src.services.documents.file_service.magic.from_buffer",
        return_value=sniffed,
    ):
        return cast(
            dict[str, Any],
            FileService.validate_file(
                FileService.__new__(FileService),
                cast(Any, upload),
                cast(Any, None),
                cast(Any, organization),
            ),
        )


@pytest.mark.parametrize(
    ("filename", "sniffed"),
    [
        ("notes.txt", "text/plain"),
        ("notes.doc", "application/msword"),
        ("notes.docx", "application/zip"),
    ],
)
def test_upload_rejects_text_above_worker_budget(filename: str, sniffed: str) -> None:
    with pytest.raises(FileValidationError) as error:
        _validate_text_upload(
            MAX_TEXT_INGESTION_BYTES + 1, filename=filename, sniffed=sniffed
        )
    assert (
        error.value.public_detail == "Document exceeds the text processing size limit"
    )


@pytest.mark.parametrize(
    ("filename", "sniffed"),
    [
        ("notes.txt", "text/plain"),
        ("notes.doc", "application/msword"),
        ("notes.docx", "application/zip"),
    ],
)
def test_upload_accepts_text_at_worker_byte_limit(filename: str, sniffed: str) -> None:
    assert (
        _validate_text_upload(
            MAX_TEXT_INGESTION_BYTES, filename=filename, sniffed=sniffed
        )["document_type"]
        == DocumentType.TEXT
    )
    check_text_file_size(MAX_TEXT_INGESTION_BYTES)


def test_dense_text_limits_are_inclusive() -> None:
    check_text_density("a " * MAX_TEXT_INGESTION_TOKENS)
    check_text_density("a." * MAX_TEXT_INGESTION_SENTENCES)


@pytest.mark.asyncio
async def test_legacy_oversize_remote_text_is_rejected_before_download(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.services.documents import storage_utils

    download = Mock(side_effect=AssertionError("remote download must not start"))
    monkeypatch.setattr(storage_utils, "local_file_for_document", download)
    document = cast(
        Document,
        SimpleNamespace(
            id="old-document",
            document_type=DocumentType.TEXT,
            file_size_bytes=MAX_TEXT_INGESTION_BYTES + 1,
        ),
    )

    with pytest.raises(TextIngestionLimitExceeded, match="size limit"):
        await ProcessingPipeline.__new__(ProcessingPipeline).process_text_extraction(
            document
        )
    download.assert_not_called()


def test_file_service_rejects_legacy_remote_text_before_download(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.services.documents import storage_utils

    download = Mock(side_effect=AssertionError("remote download must not start"))
    monkeypatch.setattr(storage_utils, "local_file_for_document", download)
    document = cast(
        Document,
        SimpleNamespace(
            id="old-document",
            document_type=DocumentType.TEXT,
            file_size_bytes=MAX_TEXT_INGESTION_BYTES + 1,
        ),
    )

    with pytest.raises(TextIngestionLimitExceeded, match="size limit"):
        FileService.__new__(FileService).extract_text_content(document)
    download.assert_not_called()


@pytest.mark.asyncio
async def test_stale_metadata_cannot_bypass_actual_file_size(
    tmp_path: Path,
) -> None:
    path = tmp_path / "old.txt"
    path.write_bytes(b"a" * (MAX_TEXT_INGESTION_BYTES + 1))

    with pytest.raises(TextIngestionLimitExceeded, match="size limit"):
        await ProcessingPipeline.__new__(ProcessingPipeline).process_text_extraction(
            _document(path, reported_size=1)
        )


@pytest.mark.asyncio
async def test_file_growth_between_stat_and_read_is_bounded_by_bytes(
    tmp_path: Path,
) -> None:
    path = tmp_path / "growing.txt"
    path.write_bytes("é".encode("utf-8") * (MAX_TEXT_INGESTION_BYTES // 2 + 1))

    with patch(
        "src.services.documents.text_ingestion_budget.os.path.getsize", return_value=1
    ):
        with pytest.raises(TextIngestionLimitExceeded, match="size limit"):
            await ProcessingPipeline.__new__(
                ProcessingPipeline
            ).process_text_extraction(_document(path, reported_size=1))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "limit_name"),
    [
        (b"a " * (MAX_TEXT_INGESTION_TOKENS + 1), "token limit"),
        (b"a." * (MAX_TEXT_INGESTION_SENTENCES + 1), "sentence limit"),
        (b"!" * (MAX_TEXT_INGESTION_SENTENCES + 1), "sentence limit"),
        (b"?" * (MAX_TEXT_INGESTION_SENTENCES + 1), "sentence limit"),
        (("。" * (MAX_TEXT_INGESTION_SENTENCES + 1)).encode(), "sentence limit"),
        (b"," * (MAX_TEXT_INGESTION_TOKENS + 1), "token limit"),
    ],
    ids=[
        "short-words",
        "short-sentences",
        "bangs",
        "questions",
        "unicode-sentences",
        "commas",
    ],
)
async def test_dense_text_rejected_before_summary_and_quality(
    tmp_path: Path, payload: bytes, limit_name: str
) -> None:
    path = tmp_path / "dense.txt"
    path.write_bytes(payload)
    pipeline = ProcessingPipeline.__new__(ProcessingPipeline)
    with (
        patch.object(
            pipeline, "_generate_text_summary", new_callable=AsyncMock
        ) as summary,
        patch.object(pipeline, "_assess_text_quality", new_callable=Mock) as quality,
    ):
        with pytest.raises(TextIngestionLimitExceeded, match=limit_name):
            await pipeline.process_text_extraction(_document(path))

        summary.assert_not_awaited()
        quality.assert_not_called()


@pytest.mark.asyncio
async def test_normal_text_still_extracts_and_summarizes(tmp_path: Path) -> None:
    path = tmp_path / "normal.txt"
    path.write_text("The researcher studied the result. It was useful.")

    result = await ProcessingPipeline.__new__(
        ProcessingPipeline
    ).process_text_extraction(_document(path))

    assert result["word_count"] == 8
    assert result["summary"] == "The researcher studied the result. It was useful."
    assert result["text_content"] == path.read_text()


@pytest.mark.asyncio
async def test_latin1_fallback_still_extracts(tmp_path: Path) -> None:
    path = tmp_path / "latin1.txt"
    path.write_bytes(b"The caf\xe9 report is readable.")

    result = await ProcessingPipeline.__new__(
        ProcessingPipeline
    ).process_text_extraction(_document(path))

    assert "café" in result["text_content"]
    assert result["word_count"] == 5


def test_file_service_keeps_utf8_only_policy(tmp_path: Path) -> None:
    path = tmp_path / "latin1.txt"
    path.write_bytes(b"The caf\xe9 report is readable.")

    with pytest.raises(UnicodeDecodeError):
        FileService.__new__(FileService).extract_text_content(_document(path))


@pytest.mark.asyncio
async def test_multimodal_retry_path_rejects_dense_text_before_split(
    tmp_path: Path,
) -> None:
    from src.services.processing.multimodal_processing_service import (
        MultimodalProcessingService,
    )

    path = tmp_path / "retry.txt"
    path.write_bytes(b"," * (MAX_TEXT_INGESTION_TOKENS + 1))
    pipeline = MultimodalProcessingService.__new__(MultimodalProcessingService)
    pipeline.db = Mock()

    with patch.object(FileService, "__init__", return_value=None):
        with pytest.raises(TextIngestionLimitExceeded, match="token limit"):
            await pipeline.extract_text_content(_document(path), Mock())
