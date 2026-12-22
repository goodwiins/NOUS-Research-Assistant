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
from xml.sax.handler import ContentHandler, feature_namespaces
from xml.sax.xmlreader import AttributesImpl, AttributesNSImpl

from defusedxml.sax import make_parser as make_xml_parser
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
MAX_XLSX_METADATA_ELEMENTS_PER_MEMBER = 10_000
MAX_XLSX_STYLE_RECORDS = 50_000
# A cell format (<xf>) is the style record that grows with a workbook. It
# usually carries <alignment>, and often <protection>.
MAX_XLSX_STYLE_CHILDREN_PER_RECORD = 2
MAX_SPREADSHEET_CELL_BYTES = 64 * 1024
MAX_SPREADSHEET_TEXT_BYTES = 1_000_000
SHARED_STRINGS_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"
)
STYLES_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"
)
SHEET_MAIN_NAMESPACE = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
RELATIONSHIP_NAMESPACE = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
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


class _AllXmlNodes(ContentHandler):
    def __init__(self, nodes: _XmlNodeBudget, member_limit: int) -> None:
        super().__init__()
        self.nodes = nodes
        self.member_limit = member_limit
        self.member_elements = 0

    def startElement(self, name: str, attrs: AttributesImpl) -> None:
        self.nodes.count()
        self.member_elements += 1
        if self.member_elements > self.member_limit:
            raise SpreadsheetLimitExceeded(
                "Spreadsheet XML member has too many elements"
            )


def _is_object_metadata_part(name: str) -> bool:
    """Keep parts parsed as workbook metadata on the small SAX budget."""
    return (
        name == "[Content_Types].xml"
        or name in {"xl/workbook.xml", "xl/styles.xml"}
        or name.endswith(".rels")
        or name.startswith(
            (
                "docProps/",
                "xl/theme/",
                "xl/charts/",
                "xl/drawings/",
                "xl/tables/",
                "xl/externalLinks/",
                "xl/comments/",
            )
        )
    )


def _metadata_member_limit(name: str) -> int:
    """Per-member SAX cap for a part that is not a resolved data part.

    Two canonical parts grow with budgets already enforced elsewhere, so the
    generic metadata cap would reject workbooks inside those budgets.
    """
    if name == "xl/calcChain.xml":
        # One attribute-only <c> per formula cell under one <calcChain> root.
        # Formula cells are worksheet cells, so the cell budget bounds it.
        return MAX_SPREADSHEET_CELLS + 1
    if name == "xl/styles.xml":
        # _Styles already caps records at MAX_XLSX_STYLE_RECORDS. Each record
        # may carry MAX_XLSX_STYLE_CHILDREN_PER_RECORD children on average, so
        # a full record budget of cell formats with alignment and protection
        # fits; the generic allowance covers the wrappers around them. Records
        # with more children (fonts, borders) share the same element total.
        return (
            MAX_XLSX_STYLE_RECORDS * (1 + MAX_XLSX_STYLE_CHILDREN_PER_RECORD)
            + MAX_XLSX_METADATA_ELEMENTS_PER_MEMBER
        )
    return MAX_XLSX_METADATA_ELEMENTS_PER_MEMBER


def _scan_xml_nodes(archive: zipfile.ZipFile, data_parts: set[str]) -> None:
    """Bound all XML; metadata gets a tighter per-member object budget."""
    nodes = _XmlNodeBudget()
    for info in archive.infolist():
        if info.is_dir() or not info.filename.lower().endswith((".xml", ".rels")):
            continue
        # Resolved data may live outside xl/. An attacker can also alias a
        # canonical metadata part as data, so that path keeps the small cap.
        member_limit = (
            MAX_XLSX_XML_ELEMENTS
            if info.filename in data_parts
            and not _is_object_metadata_part(info.filename)
            else _metadata_member_limit(info.filename)
        )
        with archive.open(info) as xml:
            parse_xml(xml, _AllXmlNodes(nodes, member_limit), forbid_dtd=True)


def _manifest_part(part_name: str, kind: str) -> str:
    if (
        not part_name.startswith("/")
        or ".." in part_name.split("/")
        or not part_name.endswith(".xml")
    ):
        raise SpreadsheetExtractionError(f"Spreadsheet {kind} are malformed")
    return part_name[1:]


class _ContentTypes(ContentHandler):
    def __init__(self) -> None:
        super().__init__()
        self.elements = 0
        self.shared_string_parts: list[str] = []
        self.style_parts: list[str] = []

    def startElement(self, name: str, attrs: AttributesImpl) -> None:
        self.elements += 1
        if self.elements > MAX_XLSX_METADATA_ELEMENTS_PER_MEMBER:
            raise SpreadsheetLimitExceeded(
                "Spreadsheet XML member has too many elements"
            )
        if _local_name(name) != "Override":
            return
        content_type = attrs.get("ContentType")
        if content_type == SHARED_STRINGS_CONTENT_TYPE:
            self.shared_string_parts.append(
                _manifest_part(attrs.get("PartName", ""), "strings")
            )
        elif content_type == STYLES_CONTENT_TYPE:
            self.style_parts.append(_manifest_part(attrs.get("PartName", ""), "styles"))


class _SharedStrings(ContentHandler):
    def __init__(self) -> None:
        super().__init__()
        self.strings = 0

    def startElement(self, name: str, attrs: AttributesImpl) -> None:
        if _local_name(name) == "si":
            self.strings += 1
            if self.strings > MAX_SPREADSHEET_CELLS:
                raise SpreadsheetLimitExceeded("Spreadsheet has too many strings")


class _Styles(ContentHandler):
    _RECORD_TAGS = {
        "numFmt",
        "font",
        "fill",
        "border",
        "xf",
        "cellStyle",
        "dxf",
        "tableStyle",
        "rgbColor",
    }

    def __init__(self) -> None:
        super().__init__()
        self.records = 0

    def startElement(self, name: str, attrs: AttributesImpl) -> None:
        if _local_name(name) in self._RECORD_TAGS:
            self.records += 1
            if self.records > MAX_XLSX_STYLE_RECORDS:
                raise SpreadsheetLimitExceeded("Spreadsheet has too many styles")


class _WorkbookSheets(ContentHandler):
    def __init__(self) -> None:
        super().__init__()
        self.sheet_ids: list[str] = []
        self.defined_names = 0

    def startElementNS(
        self,
        name: tuple[str | None, str],
        qname: str | None,
        attrs: AttributesNSImpl,
    ) -> None:
        if name == (SHEET_MAIN_NAMESPACE, "sheet"):
            if len(self.sheet_ids) >= MAX_SPREADSHEET_SHEETS:
                raise SpreadsheetLimitExceeded("Spreadsheet has too many sheets")
            # The prefix is arbitrary. Only the OOXML relationship namespace
            # identifies the worksheet that openpyxl will later parse.
            self.sheet_ids.append(attrs.get((RELATIONSHIP_NAMESPACE, "id"), ""))
        elif name == (SHEET_MAIN_NAMESPACE, "definedName"):
            self.defined_names += 1
            if self.defined_names > MAX_XLSX_METADATA_ELEMENTS_PER_MEMBER:
                raise SpreadsheetLimitExceeded("Spreadsheet has too many defined names")


class _WorkbookRelationships(ContentHandler):
    def __init__(self, sheet_ids: set[str]) -> None:
        super().__init__()
        self.sheet_ids = sheet_ids
        self.targets: dict[str, tuple[str, str, str]] = {}
        self.relationships = 0

    def startElement(self, name: str, attrs: AttributesImpl) -> None:
        if _local_name(name) != "Relationship":
            return
        self.relationships += 1
        if self.relationships > MAX_XLSX_METADATA_ELEMENTS_PER_MEMBER:
            raise SpreadsheetLimitExceeded("Spreadsheet has too many relationships")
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
    def __init__(self, total_cells: int) -> None:
        super().__init__()
        self.total_cells = total_cells
        self.rows = 0
        self.row_cells = 0

    def startElement(self, name: str, attrs: AttributesImpl) -> None:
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


def _check_worksheet_cells(archive: zipfile.ZipFile) -> set[str]:
    """Count parser-visible records and identify high-budget data parts."""
    with archive.open("xl/workbook.xml") as workbook_xml:
        sheets = _WorkbookSheets()
        parser = make_xml_parser()
        parser.setFeature(feature_namespaces, True)
        parser.forbid_dtd = True
        parser.setContentHandler(sheets)
        parser.parse(workbook_xml)
    if not all(sheets.sheet_ids):
        raise SpreadsheetExtractionError("Spreadsheet sheet is malformed")

    with archive.open("[Content_Types].xml") as content_types_xml:
        content_types = _ContentTypes()
        parse_xml(content_types_xml, content_types, forbid_dtd=True)
    strings = _SharedStrings()
    data_parts = set(content_types.shared_string_parts)
    for part in data_parts:
        with archive.open(part) as strings_xml:
            parse_xml(strings_xml, strings, forbid_dtd=True)
    styles = _Styles()
    style_parts = set(content_types.style_parts)
    # openpyxl reads this canonical part even when its manifest Override is
    # omitted, so always apply the raw style budget when it exists.
    if "xl/styles.xml" in archive.namelist():
        style_parts.add("xl/styles.xml")
    for part in style_parts:
        with archive.open(part) as styles_xml:
            parse_xml(styles_xml, styles, forbid_dtd=True)
    with archive.open("xl/_rels/workbook.xml.rels") as relationships_xml:
        relationships = _WorkbookRelationships(set(sheets.sheet_ids))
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
        data_parts.add(part)
        with archive.open(part) as worksheet_xml:
            cells = _WorksheetCells(total_cells)
            parse_xml(worksheet_xml, cells, forbid_dtd=True)
            total_cells = cells.total_cells
    return data_parts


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

        data_parts = _check_worksheet_cells(archive)
        _scan_xml_nodes(archive, data_parts)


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
