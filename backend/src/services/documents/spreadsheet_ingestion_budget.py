"""Bound spreadsheet expansion before document text extraction.

XLSX is a ZIP archive. Its compressed upload size says little about the XML
and shared strings that a parser will allocate, so inspect and stream every
archive member before opening a read-only workbook. Rows and output are then
bounded while they are rendered, without a full DataFrame.
"""

import csv
import os
import posixpath
import zipfile
from pathlib import Path
from typing import Iterable
from xml.sax.handler import ContentHandler
from xml.sax.xmlreader import AttributesImpl

from defusedxml.sax import parse as parse_xml

MAX_SPREADSHEET_INPUT_BYTES = 8 * 1024 * 1024
MAX_XLSX_EXPANDED_BYTES = 16 * 1024 * 1024
MAX_XLSX_MEMBER_BYTES = 8 * 1024 * 1024
MAX_XLSX_MEMBERS = 128
MAX_XLSX_COMPRESSION_RATIO = 200
MAX_SPREADSHEET_SHEETS = 8
MAX_SPREADSHEET_ROWS_PER_SHEET = 5_000
MAX_SPREADSHEET_COLUMNS = 100
MAX_SPREADSHEET_CELLS = 50_000
MAX_XLSX_XML_ELEMENTS = 300_000
MAX_SPREADSHEET_CELL_BYTES = 64 * 1024
MAX_SPREADSHEET_TEXT_BYTES = 1_000_000
SHARED_STRINGS_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"
)


class SpreadsheetExtractionError(ValueError):
    """A spreadsheet cannot be safely extracted."""


class SpreadsheetLimitExceeded(SpreadsheetExtractionError):
    """A spreadsheet exceeded a processing budget."""


class SpreadsheetParserUnavailable(SpreadsheetExtractionError):
    """The read-only XLSX parser is not installed."""


def _local_name(name: str) -> str:
    return name.rsplit(":", 1)[-1]


class _XmlNodeBudget:
    def __init__(self) -> None:
        self.elements = 0

    def count(self) -> None:
        self.elements += 1
        if self.elements > MAX_XLSX_XML_ELEMENTS:
            raise SpreadsheetLimitExceeded("Spreadsheet XML has too many elements")


class _ContentTypes(ContentHandler):
    def __init__(self, nodes: _XmlNodeBudget) -> None:
        super().__init__()
        self.nodes = nodes
        self.shared_string_parts: list[str] = []

    def startElement(self, name: str, attrs: AttributesImpl) -> None:
        self.nodes.count()
        if (
            _local_name(name) == "Override"
            and attrs.get("ContentType") == SHARED_STRINGS_CONTENT_TYPE
        ):
            part_name = attrs.get("PartName", "")
            if (
                not part_name.startswith("/")
                or ".." in part_name.split("/")
                or not part_name.endswith(".xml")
            ):
                raise SpreadsheetExtractionError("Spreadsheet strings are malformed")
            self.shared_string_parts.append(part_name[1:])


class _SharedStrings(ContentHandler):
    def __init__(self, nodes: _XmlNodeBudget) -> None:
        super().__init__()
        self.nodes = nodes
        self.strings = 0

    def startElement(self, name: str, attrs: AttributesImpl) -> None:
        self.nodes.count()
        if _local_name(name) == "si":
            self.strings += 1
            if self.strings > MAX_SPREADSHEET_CELLS:
                raise SpreadsheetLimitExceeded("Spreadsheet has too many strings")


class _WorkbookSheets(ContentHandler):
    def __init__(self, nodes: _XmlNodeBudget) -> None:
        super().__init__()
        self.nodes = nodes
        self.sheet_ids: list[str] = []

    def startElement(self, name: str, attrs: AttributesImpl) -> None:
        self.nodes.count()
        if _local_name(name) == "sheet":
            if len(self.sheet_ids) >= MAX_SPREADSHEET_SHEETS:
                raise SpreadsheetLimitExceeded("Spreadsheet has too many sheets")
            relationship_id = next(
                (attrs[key] for key in attrs.keys() if key.endswith(":id")), None
            )
            self.sheet_ids.append(relationship_id or "")


class _WorkbookRelationships(ContentHandler):
    def __init__(self, sheet_ids: set[str], nodes: _XmlNodeBudget) -> None:
        super().__init__()
        self.nodes = nodes
        self.sheet_ids = sheet_ids
        self.targets: dict[str, tuple[str, str, str]] = {}

    def startElement(self, name: str, attrs: AttributesImpl) -> None:
        self.nodes.count()
        if _local_name(name) != "Relationship":
            return
        relationship_id = attrs.get("Id")
        if relationship_id not in self.sheet_ids:
            return
        if relationship_id in self.targets:
            raise SpreadsheetExtractionError("Spreadsheet sheet is malformed")
        self.targets[relationship_id] = (
            attrs.get("Type", ""),
            attrs.get("Target", ""),
            attrs.get("TargetMode", ""),
        )


class _WorksheetCells(ContentHandler):
    def __init__(self, total_cells: int, nodes: _XmlNodeBudget) -> None:
        super().__init__()
        self.nodes = nodes
        self.total_cells = total_cells
        self.rows = 0
        self.row_cells = 0

    def startElement(self, name: str, attrs: AttributesImpl) -> None:
        self.nodes.count()
        local_name = _local_name(name)
        # openpyxl recognizes row tags anywhere in worksheet XML, so do not
        # rely on an attacker-controlled sheetData wrapper for this count.
        if local_name == "row":
            self.rows += 1
            if self.rows > MAX_SPREADSHEET_ROWS_PER_SHEET:
                raise SpreadsheetLimitExceeded("Spreadsheet has too many rows")
            self.row_cells = 0
        elif local_name == "c":
            # openpyxl creates a dict for every XML cell before yielding a row.
            # Duplicate coordinates collapse in the yielded tuple, so count
            # raw elements before invoking it.
            self.row_cells += 1
            self.total_cells += 1
            if self.row_cells > MAX_SPREADSHEET_COLUMNS:
                raise SpreadsheetLimitExceeded("Spreadsheet has too many columns")
            if self.total_cells > MAX_SPREADSHEET_CELLS:
                raise SpreadsheetLimitExceeded("Spreadsheet has too many cells")


def _worksheet_part(target: str) -> str:
    if target.startswith("/"):
        part = target[1:]
    else:
        part = posixpath.normpath(posixpath.join("xl", target))
    if not part or part.startswith(("/", "../")) or not part.endswith(".xml"):
        raise SpreadsheetExtractionError("Spreadsheet sheet is malformed")
    return part


def _check_worksheet_cells(archive: zipfile.ZipFile) -> None:
    """Count parser-visible XML nodes with SAX before openpyxl allocates them."""
    nodes = _XmlNodeBudget()
    with archive.open("xl/workbook.xml") as workbook_xml:
        sheets = _WorkbookSheets(nodes)
        parse_xml(workbook_xml, sheets, forbid_dtd=True)
    if not all(sheets.sheet_ids):
        raise SpreadsheetExtractionError("Spreadsheet sheet is malformed")

    with archive.open("[Content_Types].xml") as content_types_xml:
        content_types = _ContentTypes(nodes)
        parse_xml(content_types_xml, content_types, forbid_dtd=True)
    for part in set(content_types.shared_string_parts):
        with archive.open(part) as strings_xml:
            strings = _SharedStrings(nodes)
            parse_xml(strings_xml, strings, forbid_dtd=True)
    with archive.open("xl/_rels/workbook.xml.rels") as relationships_xml:
        relationships = _WorkbookRelationships(set(sheets.sheet_ids), nodes)
        parse_xml(relationships_xml, relationships, forbid_dtd=True)

    total_cells = 0
    scanned_parts: set[str] = set()
    for relationship_id in sheets.sheet_ids:
        relation = relationships.targets.get(relationship_id)
        if relation is None:
            raise SpreadsheetExtractionError("Spreadsheet sheet is malformed")
        kind, target, mode = relation
        if mode == "External" or not target:
            raise SpreadsheetExtractionError("Spreadsheet sheet is malformed")
        if kind.rsplit("/", 1)[-1] == "chartsheet":
            continue
        if kind.rsplit("/", 1)[-1] != "worksheet":
            raise SpreadsheetExtractionError("Spreadsheet sheet is malformed")
        part = _worksheet_part(target)
        if part in scanned_parts:
            raise SpreadsheetExtractionError("Spreadsheet sheet is malformed")
        scanned_parts.add(part)
        with archive.open(part) as worksheet_xml:
            cells = _WorksheetCells(total_cells, nodes)
            parse_xml(worksheet_xml, cells, forbid_dtd=True)
            total_cells = cells.total_cells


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

        _check_worksheet_cells(archive)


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
