"""Compressed workbooks stay bounded before either ingestion path expands them."""

import io
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from openpyxl import Workbook

from src.models.document import Document, DocumentType
from src.services.documents import spreadsheet_ingestion_budget as budget
from src.services.documents.file_service import FileService, FileValidationError
from src.services.processing.processing_service import ProcessingPipeline

pytestmark = pytest.mark.unit


def _workbook(path: Path, rows: list[list[object]]) -> None:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    for row in rows:
        sheet.append(row)
    workbook.save(path)
    workbook.close()


def test_normal_xlsx_uses_same_bounded_text_in_both_worker_paths(
    tmp_path: Path,
) -> None:
    path = tmp_path / "normal.xlsx"
    _workbook(path, [["Quarter", "Revenue"], ["Q1", 42]])
    document = cast(Document, SimpleNamespace(document_type=DocumentType.SPREADSHEET))

    primary = ProcessingPipeline.__new__(ProcessingPipeline)
    primary_text = primary._extract_text_from_spreadsheet(str(path))
    retry_text = FileService._extract_text_from_path(str(path), document)

    assert primary_text == retry_text
    assert "[Sheet: Sheet]" in primary_text
    assert "Quarter\tRevenue" in primary_text
    assert "Q1\t42" in primary_text


def test_expanded_archive_budget_rejects_before_workbook_parser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "expanded.xlsx"
    _workbook(path, [["A" * 2000]])
    with zipfile.ZipFile(path) as archive:
        expanded_bytes = sum(member.file_size for member in archive.infolist())
    assert path.stat().st_size < expanded_bytes
    monkeypatch.setattr(budget, "MAX_XLSX_EXPANDED_BYTES", expanded_bytes - 1)

    with patch("openpyxl.load_workbook") as parser:
        with pytest.raises(budget.SpreadsheetLimitExceeded, match="expands"):
            budget.extract_bounded_spreadsheet_text(str(path))
    parser.assert_not_called()


def test_compact_zip_bomb_rejected_before_parser(tmp_path: Path) -> None:
    path = tmp_path / "bomb.xlsx"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "xl/worksheets/sheet1.xml",
            b"A" * (budget.MAX_XLSX_MEMBER_BYTES + 1),
        )
    assert path.stat().st_size < 100_000

    with patch("openpyxl.load_workbook") as parser:
        with pytest.raises(budget.SpreadsheetLimitExceeded):
            budget.extract_bounded_spreadsheet_text(str(path))
    parser.assert_not_called()


def test_archive_member_count_rejected_before_parser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "too-many-members.xlsx"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for number in range(3):
            archive.writestr(f"xl/worksheets/part{number}.xml", "small")
    monkeypatch.setattr(budget, "MAX_XLSX_MEMBERS", 2)

    with patch("openpyxl.load_workbook") as parser:
        with pytest.raises(budget.SpreadsheetLimitExceeded, match="members"):
            budget.extract_bounded_spreadsheet_text(str(path))
    parser.assert_not_called()


def test_unsupported_archive_compression_rejected_before_parser(tmp_path: Path) -> None:
    path = tmp_path / "lzma.xlsx"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_LZMA) as archive:
        archive.writestr("xl/worksheets/sheet1.xml", "small")

    with patch("openpyxl.load_workbook") as parser:
        with pytest.raises(
            budget.SpreadsheetExtractionError, match="archive compression"
        ):
            budget.extract_bounded_spreadsheet_text(str(path))
    parser.assert_not_called()


def test_declared_sheet_count_rejected_before_parser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "too-many-sheets.xlsx"
    workbook_xml = (
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheets><sheet name='First'/><sheet name='Second'/><sheet name='Third'/>"
        "</sheets></workbook>"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("xl/workbook.xml", workbook_xml)
    monkeypatch.setattr(budget, "MAX_SPREADSHEET_SHEETS", 2)

    with patch("openpyxl.load_workbook") as parser:
        with pytest.raises(budget.SpreadsheetLimitExceeded, match="sheets"):
            budget.extract_bounded_spreadsheet_text(str(path))
    parser.assert_not_called()


def test_malformed_archive_has_stable_error(tmp_path: Path) -> None:
    path = tmp_path / "private-sheet.xlsx"
    path.write_bytes(b"private client acquisition terms")

    with pytest.raises(
        budget.SpreadsheetExtractionError, match="Spreadsheet could not be parsed"
    ) as error:
        budget.extract_bounded_spreadsheet_text(str(path))
    assert "private client" not in str(error.value)


def test_row_and_cell_limits_accept_boundary_then_reject_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "rows.xlsx"
    _workbook(path, [["a", "b"], ["c", "d"]])
    monkeypatch.setattr(budget, "MAX_SPREADSHEET_ROWS_PER_SHEET", 2)
    monkeypatch.setattr(budget, "MAX_SPREADSHEET_CELLS", 4)
    assert "c\td" in budget.extract_bounded_spreadsheet_text(str(path))

    monkeypatch.setattr(budget, "MAX_SPREADSHEET_CELLS", 3)
    with pytest.raises(budget.SpreadsheetLimitExceeded, match="cells"):
        budget.extract_bounded_spreadsheet_text(str(path))

    monkeypatch.setattr(budget, "MAX_SPREADSHEET_CELLS", 10)
    monkeypatch.setattr(budget, "MAX_SPREADSHEET_COLUMNS", 1)
    with pytest.raises(budget.SpreadsheetLimitExceeded, match="columns"):
        budget.extract_bounded_spreadsheet_text(str(path))

    monkeypatch.setattr(budget, "MAX_SPREADSHEET_COLUMNS", 100)
    _workbook(path, [["a", "b"], ["c", "d"], ["e", "f"]])
    with pytest.raises(budget.SpreadsheetLimitExceeded, match="rows"):
        budget.extract_bounded_spreadsheet_text(str(path))


def test_sheet_and_output_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "sheets.xlsx"
    workbook = Workbook()
    first = workbook.active
    assert first is not None
    first["A1"] = "alpha"
    workbook.create_sheet("Second")["A1"] = "beta"
    workbook.save(path)
    workbook.close()

    monkeypatch.setattr(budget, "MAX_SPREADSHEET_SHEETS", 1)
    with pytest.raises(budget.SpreadsheetLimitExceeded, match="sheets"):
        budget.extract_bounded_spreadsheet_text(str(path))

    monkeypatch.setattr(budget, "MAX_SPREADSHEET_SHEETS", 2)
    text = budget.extract_bounded_spreadsheet_text(str(path))
    monkeypatch.setattr(budget, "MAX_SPREADSHEET_TEXT_BYTES", len(text.encode()))
    assert budget.extract_bounded_spreadsheet_text(str(path)) == text
    monkeypatch.setattr(budget, "MAX_SPREADSHEET_TEXT_BYTES", len(text.encode()) - 1)
    with pytest.raises(budget.SpreadsheetLimitExceeded, match="text"):
        budget.extract_bounded_spreadsheet_text(str(path))


def test_csv_streaming_and_input_size_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "rows.csv"
    path.write_text("name,score\nalice,7\n", encoding="utf-8")
    assert budget.extract_bounded_spreadsheet_text(str(path)) == (
        "name\tscore\nalice\t7"
    )

    monkeypatch.setattr(budget, "MAX_SPREADSHEET_ROWS_PER_SHEET", 1)
    with pytest.raises(budget.SpreadsheetLimitExceeded, match="rows"):
        budget.extract_bounded_spreadsheet_text(str(path))
    monkeypatch.setattr(budget, "MAX_SPREADSHEET_INPUT_BYTES", path.stat().st_size - 1)
    with pytest.raises(budget.SpreadsheetLimitExceeded, match="input"):
        budget.extract_bounded_spreadsheet_text(str(path))


@pytest.mark.asyncio
async def test_primary_pipeline_rejects_archive_before_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "oversize.xlsx"
    _workbook(path, [["private text"]])
    with zipfile.ZipFile(path) as archive:
        expanded_bytes = sum(member.file_size for member in archive.infolist())
    monkeypatch.setattr(budget, "MAX_XLSX_EXPANDED_BYTES", expanded_bytes - 1)
    document = cast(
        Document,
        SimpleNamespace(
            id="doc-1",
            document_type=DocumentType.SPREADSHEET,
            storage_backend="local",
            storage_path=None,
            filename=path.name,
            file_path=str(path),
        ),
    )
    pipeline = ProcessingPipeline.__new__(ProcessingPipeline)

    with pytest.raises(budget.SpreadsheetLimitExceeded):
        await pipeline.process_text_extraction(document)


def test_retry_path_raises_budget_failure_instead_of_indexing_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "oversize.xlsx"
    _workbook(path, [["private text"]])
    with zipfile.ZipFile(path) as archive:
        expanded_bytes = sum(member.file_size for member in archive.infolist())
    monkeypatch.setattr(budget, "MAX_XLSX_EXPANDED_BYTES", expanded_bytes - 1)
    document = cast(Document, SimpleNamespace(document_type=DocumentType.SPREADSHEET))

    with pytest.raises(budget.SpreadsheetLimitExceeded):
        FileService._extract_text_from_path(str(path), document)


def test_upload_rejects_large_spreadsheet_before_storage() -> None:
    upload = SimpleNamespace(
        filename="large.xlsx",
        size=budget.MAX_SPREADSHEET_INPUT_BYTES + 1,
        file=io.BytesIO(b"x"),
    )
    organization = SimpleNamespace(
        max_file_size_bytes=32 * 1024 * 1024,
        storage_available_gb=10.0,
        can_upload_file=lambda _size: True,
    )

    with pytest.raises(FileValidationError) as error:
        FileService.validate_file(
            cast(Any, MagicMock()),
            cast(Any, upload),
            cast(Any, None),
            cast(Any, organization),
        )
    assert error.value.public_detail == "Spreadsheet exceeds the processing size limit"


@pytest.mark.parametrize("filename", ["rows.csv", "rows.xlsx"])
def test_upload_routes_spreadsheet_extension_to_bounded_extractor(
    filename: str,
) -> None:
    upload = SimpleNamespace(
        filename=filename,
        size=7,
        file=io.BytesIO(b"a,b\n1,2"),
    )
    organization = SimpleNamespace(
        max_file_size_bytes=32 * 1024 * 1024,
        storage_available_gb=10.0,
        can_upload_file=lambda _size: True,
    )
    service = FileService.__new__(FileService)

    with patch(
        "src.services.documents.file_service.magic.from_buffer",
        return_value="text/plain",
    ):
        result = service.validate_file(
            cast(Any, upload),
            cast(Any, None),
            cast(Any, organization),
        )

    assert result["document_type"] == DocumentType.SPREADSHEET
