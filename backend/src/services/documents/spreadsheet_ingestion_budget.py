"""Bound spreadsheet expansion before document text extraction.

XLSX is a ZIP archive. Its compressed upload size says little about the XML
and shared strings that a parser will allocate, so inspect and stream every
archive member before opening a read-only workbook. Rows and output are then
bounded while they are rendered, without a full DataFrame.
"""

import csv
import os
import zipfile
from pathlib import Path
from typing import Iterable

from defusedxml.ElementTree import iterparse

MAX_SPREADSHEET_INPUT_BYTES = 8 * 1024 * 1024
MAX_XLSX_EXPANDED_BYTES = 16 * 1024 * 1024
MAX_XLSX_MEMBER_BYTES = 8 * 1024 * 1024
MAX_XLSX_MEMBERS = 128
MAX_XLSX_COMPRESSION_RATIO = 200
MAX_SPREADSHEET_SHEETS = 8
MAX_SPREADSHEET_ROWS_PER_SHEET = 5_000
MAX_SPREADSHEET_COLUMNS = 100
MAX_SPREADSHEET_CELLS = 50_000
MAX_SPREADSHEET_CELL_BYTES = 64 * 1024
MAX_SPREADSHEET_TEXT_BYTES = 1_000_000


class SpreadsheetExtractionError(ValueError):
    """A spreadsheet cannot be safely extracted."""


class SpreadsheetLimitExceeded(SpreadsheetExtractionError):
    """A spreadsheet exceeded a processing budget."""


class SpreadsheetParserUnavailable(SpreadsheetExtractionError):
    """The read-only XLSX parser is not installed."""


def check_spreadsheet_input_size(file_path: str) -> None:
    """Reject large stored files before opening a parser or archive."""
    if os.path.getsize(file_path) > MAX_SPREADSHEET_INPUT_BYTES:
        raise SpreadsheetLimitExceeded("Spreadsheet exceeds the input size limit")


def _check_xlsx_archive(file_path: str) -> None:
    """Verify actual expanded member bytes in bounded chunks."""
    with zipfile.ZipFile(file_path) as archive:
        members = archive.infolist()
        if len(members) > MAX_XLSX_MEMBERS:
            raise SpreadsheetLimitExceeded("Spreadsheet has too many archive members")
        expanded_total = 0
        for info in members:
            if info.is_dir():
                continue
            if info.flag_bits & 0x1:
                raise SpreadsheetExtractionError(
                    "Encrypted spreadsheets are unsupported"
                )
            # ZIP's LZMA/BZIP2 decoders can allocate far more memory than the
            # expanded payload. XLSX uses stored or deflated members.
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise SpreadsheetExtractionError(
                    "Unsupported spreadsheet archive compression"
                )
            if (
                info.file_size > MAX_XLSX_MEMBER_BYTES
                or info.file_size
                > max(info.compress_size, 1) * MAX_XLSX_COMPRESSION_RATIO
            ):
                raise SpreadsheetLimitExceeded(
                    "Spreadsheet archive member is too large"
                )
            expanded_total += info.file_size
            if expanded_total > MAX_XLSX_EXPANDED_BYTES:
                raise SpreadsheetLimitExceeded("Spreadsheet archive expands too far")

            actual = 0
            with archive.open(info) as member:
                while chunk := member.read(64 * 1024):
                    actual += len(chunk)
                    if actual > MAX_XLSX_MEMBER_BYTES:
                        raise SpreadsheetLimitExceeded(
                            "Spreadsheet archive member is too large"
                        )
                    if (
                        expanded_total - info.file_size + actual
                        > MAX_XLSX_EXPANDED_BYTES
                    ):
                        raise SpreadsheetLimitExceeded(
                            "Spreadsheet archive expands too far"
                        )
            if actual != info.file_size:
                raise SpreadsheetExtractionError("Spreadsheet archive is malformed")

        # openpyxl builds the workbook's worksheet list while loading. Count
        # declarations first so an oversized list cannot allocate before the
        # sheet budget is applied. defusedxml rejects entity expansion.
        with archive.open("xl/workbook.xml") as workbook_xml:
            sheet_count = 0
            for event, element in iterparse(workbook_xml, events=("start", "end")):
                if event == "start" and element.tag.rsplit("}", 1)[-1] == "sheet":
                    sheet_count += 1
                    if sheet_count > MAX_SPREADSHEET_SHEETS:
                        raise SpreadsheetLimitExceeded(
                            "Spreadsheet has too many sheets"
                        )
                if event == "end":
                    element.clear()


def _append_line(lines: list[str], values: Iterable[object], size: int) -> int:
    rendered: list[str] = []
    for value in values:
        item = "" if value is None else str(value)
        encoded_size = len(item.encode("utf-8"))
        if encoded_size > MAX_SPREADSHEET_CELL_BYTES:
            raise SpreadsheetLimitExceeded("Spreadsheet cell text is too large")
        rendered.append(item)
    line = "\t".join(rendered).rstrip()
    if not line:
        return size
    size += len(line.encode("utf-8")) + (1 if lines else 0)
    if size > MAX_SPREADSHEET_TEXT_BYTES:
        raise SpreadsheetLimitExceeded("Spreadsheet extracted text is too large")
    lines.append(line)
    return size


def _extract_xlsx(file_path: str) -> str:
    try:
        from openpyxl import load_workbook
    except ImportError:
        raise SpreadsheetParserUnavailable(
            "Spreadsheet parser is unavailable"
        ) from None

    _check_xlsx_archive(file_path)
    workbook = load_workbook(
        file_path, read_only=True, data_only=True, keep_links=False
    )
    try:
        if len(workbook.sheetnames) > MAX_SPREADSHEET_SHEETS:
            raise SpreadsheetLimitExceeded("Spreadsheet has too many sheets")
        lines: list[str] = []
        output_size = 0
        cells_seen = 0
        for worksheet in workbook.worksheets:
            # Ignore attacker-declared dimensions; stop on actual streamed rows.
            worksheet.reset_dimensions()
            output_size = _append_line(
                lines, (f"[Sheet: {worksheet.title}]",), output_size
            )
            for row_count, row in enumerate(worksheet.iter_rows(), start=1):
                if row_count > MAX_SPREADSHEET_ROWS_PER_SHEET:
                    raise SpreadsheetLimitExceeded("Spreadsheet has too many rows")
                if len(row) > MAX_SPREADSHEET_COLUMNS:
                    raise SpreadsheetLimitExceeded("Spreadsheet has too many columns")
                cells_seen += len(row)
                if cells_seen > MAX_SPREADSHEET_CELLS:
                    raise SpreadsheetLimitExceeded("Spreadsheet has too many cells")
                output_size = _append_line(
                    lines, (cell.value for cell in row), output_size
                )
        return "\n".join(lines)
    finally:
        workbook.close()


def _extract_csv(file_path: str) -> str:
    lines: list[str] = []
    output_size = 0
    cells_seen = 0
    with open(file_path, encoding="utf-8-sig", newline="") as source:
        for row_count, row in enumerate(csv.reader(source), start=1):
            if row_count > MAX_SPREADSHEET_ROWS_PER_SHEET:
                raise SpreadsheetLimitExceeded("Spreadsheet has too many rows")
            if len(row) > MAX_SPREADSHEET_COLUMNS:
                raise SpreadsheetLimitExceeded("Spreadsheet has too many columns")
            cells_seen += len(row)
            if cells_seen > MAX_SPREADSHEET_CELLS:
                raise SpreadsheetLimitExceeded("Spreadsheet has too many cells")
            output_size = _append_line(lines, row, output_size)
    return "\n".join(lines)


def extract_bounded_spreadsheet_text(file_path: str) -> str:
    """Extract an XLSX or CSV with fixed archive, parsing, and output budgets."""
    suffix = Path(file_path).suffix.lower()
    if suffix == ".xls":
        raise SpreadsheetExtractionError(
            "Legacy XLS files are unsupported; save as XLSX or CSV"
        )
    if suffix not in {".xlsx", ".csv"}:
        raise SpreadsheetExtractionError("Unsupported spreadsheet format")
    try:
        check_spreadsheet_input_size(file_path)
        if suffix == ".xlsx":
            return _extract_xlsx(file_path)
        return _extract_csv(file_path)
    except SpreadsheetExtractionError:
        raise
    except Exception:
        raise SpreadsheetExtractionError("Spreadsheet could not be parsed") from None
