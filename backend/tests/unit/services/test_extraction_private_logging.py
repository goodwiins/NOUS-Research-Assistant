"""Extraction failures keep private paths and parser text out of shared logs."""

import logging
import sys
import types
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Iterator, cast
from unittest.mock import MagicMock

import pytest

from src.models.document import Document, DocumentType
from src.services.documents import file_service as fs_mod
from src.services.documents.file_service import FileService
from src.services.processing import multimodal_processing_service as multimodal_mod
from src.services.processing.multimodal_processing_service import (
    MultimodalProcessingService,
)

pytestmark = pytest.mark.unit

PRIVATE_PATH = "/tmp/private-client-acquisition.xlsx"
PRIVATE_DETAIL = "private client acquisition terms"


@pytest.mark.parametrize(
    "document_type", [DocumentType.SPREADSHEET, DocumentType.PRESENTATION]
)
def test_parser_failure_keeps_private_path_and_exception_out_of_logs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    document_type: DocumentType,
) -> None:
    service = FileService.__new__(FileService)
    document = cast(Document, SimpleNamespace(id="doc-1", document_type=document_type))
    private_path = (
        PRIVATE_PATH
        if document_type == DocumentType.SPREADSHEET
        else "/tmp/private-client-acquisition.pptx"
    )
    if document_type == DocumentType.SPREADSHEET:
        fake_pandas = MagicMock()
        fake_pandas.read_excel.side_effect = ValueError(PRIVATE_DETAIL)
        monkeypatch.setattr(fs_mod, "PANDAS_AVAILABLE", True)
        monkeypatch.setattr(fs_mod, "pd", fake_pandas)
    else:
        fake_pptx = types.ModuleType("pptx")

        def fail_presentation(_path: str) -> None:
            raise ValueError(PRIVATE_DETAIL)

        setattr(fake_pptx, "Presentation", fail_presentation)
        monkeypatch.setitem(sys.modules, "pptx", fake_pptx)

    with caplog.at_level(logging.ERROR, logger=fs_mod.logger.name):
        with pytest.raises(ValueError, match=PRIVATE_DETAIL):
            service._extract_text_from_path(private_path, document)

    assert "extraction failed" in caplog.text.lower()
    assert private_path not in caplog.text
    assert PRIVATE_DETAIL not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


def test_file_service_outer_failure_keeps_private_exception_out_of_logs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from src.services.documents import storage_utils

    @contextmanager
    def local_file(_document: object) -> Iterator[str]:
        yield PRIVATE_PATH

    monkeypatch.setattr(storage_utils, "local_file_for_document", local_file)

    def fail_parser(_path: str, _document: object) -> str:
        raise ValueError(PRIVATE_DETAIL)

    monkeypatch.setattr(
        FileService, "_extract_text_from_path", staticmethod(fail_parser)
    )
    service = FileService.__new__(FileService)
    document = cast(
        Document, SimpleNamespace(id="doc-1", document_type=DocumentType.PDF)
    )

    with caplog.at_level(logging.WARNING, logger=fs_mod.logger.name):
        with pytest.raises(ValueError, match=PRIVATE_DETAIL):
            service.extract_text_content(document)

    assert "Text extraction failed for document doc-1" in caplog.text
    assert PRIVATE_PATH not in caplog.text
    assert PRIVATE_DETAIL not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


@pytest.mark.asyncio
async def test_multimodal_extraction_failure_keeps_private_exception_out_of_logs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class FailingFileService:
        def __init__(self, _db: object) -> None:
            pass

        def extract_text_content(self, _document: object) -> str:
            raise ValueError(PRIVATE_DETAIL)

    monkeypatch.setattr(fs_mod, "FileService", FailingFileService)
    service = MultimodalProcessingService.__new__(MultimodalProcessingService)
    service.db = MagicMock()
    document = cast(Document, SimpleNamespace(id="doc-1"))

    with caplog.at_level(logging.ERROR, logger=multimodal_mod.logger.name):
        with pytest.raises(ValueError, match=PRIVATE_DETAIL):
            await service.extract_text_content(document, MagicMock())

    assert "Text extraction failed" in caplog.text
    assert PRIVATE_DETAIL not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
