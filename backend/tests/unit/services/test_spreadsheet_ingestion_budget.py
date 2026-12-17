"""Compressed workbooks stay bounded before either ingestion path expands them."""

import io
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from openpyxl import Workbook
from openpyxl.utils import get_column_letter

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


def test_duplicate_cells_in_related_worksheet_rejected_before_parser(
    tmp_path: Path,
) -> None:
    base = tmp_path / "base.xlsx"
    path = tmp_path / "duplicate-cells.xlsx"
    _workbook(base, [[1]])
    cells = b"".join(
        b'<c r="A1"><v>' + str(number).encode() + b"</v></c>"
        for number in range(200_000)
    )
    with (
        zipfile.ZipFile(base) as source,
        zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive,
    ):
        for name in source.namelist():
            content = source.read(name)
            target = name
            if name == "xl/worksheets/sheet1.xml":
                before, separator, remaining = content.partition(b"<sheetData>")
                assert separator
                _, separator, after = remaining.partition(b"</sheetData>")
                assert separator
                content = (
                    before
                    + b'<sheetData><row r="1">'
                    + cells
                    + b"</row></sheetData>"
                    + after
                )
                target = "xl/custom/actual-sheet.xml"
            elif name == "xl/_rels/workbook.xml.rels":
                content = content.replace(
                    b"/xl/worksheets/sheet1.xml", b"/xl/custom/actual-sheet.xml"
                )
            archive.writestr(target, content)

    with zipfile.ZipFile(path) as archive:
        sheet = archive.getinfo("xl/custom/actual-sheet.xml")
        assert sheet.file_size < budget.MAX_XLSX_MEMBER_BYTES
        assert sheet.file_size < sheet.compress_size * budget.MAX_XLSX_COMPRESSION_RATIO
    assert path.stat().st_size < 1_000_000

    with patch("openpyxl.load_workbook") as parser:
        with pytest.raises(budget.SpreadsheetLimitExceeded, match="columns"):
            budget.extract_bounded_spreadsheet_text(str(path))
    parser.assert_not_called()


def test_spoofed_sheet_relationship_cannot_hide_duplicate_cells(
    tmp_path: Path,
) -> None:
    base = tmp_path / "base.xlsx"
    path = tmp_path / "spoofed-relation.xlsx"
    _workbook(base, [[1]])
    with (
        zipfile.ZipFile(base) as source,
        zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive,
    ):
        for name in source.namelist():
            content = source.read(name)
            if name == "xl/workbook.xml":
                content = content.replace(
                    b'r:id="rId1"',
                    b'xmlns:x="urn:attacker" x:id="rIdSafe" r:id="rId1"',
                )
            elif name == "xl/_rels/workbook.xml.rels":
                content = content.replace(
                    b"</Relationships>",
                    b'<Relationship Type="http://schemas.openxmlformats.org/'
                    b'officeDocument/2006/relationships/worksheet" '
                    b'Target="/xl/worksheets/safe.xml" Id="rIdSafe"/>'
                    b"</Relationships>",
                )
            elif name == "xl/worksheets/sheet1.xml":
                archive.writestr("xl/worksheets/safe.xml", content)
                content = (
                    b'<worksheet xmlns="http://schemas.openxmlformats.org/'
                    b'spreadsheetml/2006/main"><sheetData><row r="1">'
                    + b'<c r="A1"><v>1</v></c>' * (budget.MAX_SPREADSHEET_COLUMNS + 1)
                    + b"</row></sheetData></worksheet>"
                )
            archive.writestr(name, content)

    with patch("openpyxl.load_workbook") as parser:
        with pytest.raises(budget.SpreadsheetLimitExceeded, match="columns"):
            budget.extract_bounded_spreadsheet_text(str(path))
    parser.assert_not_called()


def test_unused_shared_strings_in_manifest_rejected_before_parser(
    tmp_path: Path,
) -> None:
    base = tmp_path / "base.xlsx"
    path = tmp_path / "unused-strings.xlsx"
    _workbook(base, [[1]])
    strings = b"".join(
        b"<si><t>" + str(number).encode() + b"</t></si>" for number in range(200_000)
    )
    with (
        zipfile.ZipFile(base) as source,
        zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive,
    ):
        for name in source.namelist():
            content = source.read(name)
            if name == "[Content_Types].xml":
                content = content.replace(
                    b"</Types>",
                    b'<Override PartName="/xl/custom/strings.xml" ContentType="'
                    + budget.SHARED_STRINGS_CONTENT_TYPE.encode()
                    + b'"/></Types>',
                )
            archive.writestr(name, content)
        archive.writestr(
            "xl/custom/strings.xml",
            b'<sst xmlns="http://schemas.openxmlformats.org/'
            b'spreadsheetml/2006/main">' + strings + b"</sst>",
        )

    with zipfile.ZipFile(path) as archive:
        member = archive.getinfo("xl/custom/strings.xml")
        assert member.file_size < budget.MAX_XLSX_MEMBER_BYTES
        assert (
            member.file_size < member.compress_size * budget.MAX_XLSX_COMPRESSION_RATIO
        )
    assert path.stat().st_size < 1_000_000

    with patch("openpyxl.load_workbook") as parser:
        with pytest.raises(budget.SpreadsheetLimitExceeded, match="strings"):
            budget.extract_bounded_spreadsheet_text(str(path))
    parser.assert_not_called()


@pytest.mark.parametrize("part", ["xl/custom/strings.xml", "custom/strings.xml"])
def test_fifty_thousand_shared_strings_fit_data_part_budget(
    tmp_path: Path, part: str
) -> None:
    base = tmp_path / "base.xlsx"
    path = tmp_path / "boundary-strings.xlsx"
    _workbook(base, [[1]])
    strings = b"".join(
        b"<si><t>" + str(number).encode() + b"</t></si>"
        for number in range(budget.MAX_SPREADSHEET_CELLS)
    )
    with (
        zipfile.ZipFile(base) as source,
        zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive,
    ):
        for name in source.namelist():
            content = source.read(name)
            if name == "[Content_Types].xml":
                content = content.replace(
                    b"</Types>",
                    b'<Override PartName="/'
                    + part.encode()
                    + b'" ContentType="'
                    + budget.SHARED_STRINGS_CONTENT_TYPE.encode()
                    + b'"/></Types>',
                )
            archive.writestr(name, content)
        archive.writestr(
            part,
            b'<sst xmlns="http://schemas.openxmlformats.org/'
            b'spreadsheetml/2006/main">' + strings + b"</sst>",
        )

    budget._check_xlsx_archive(str(path))


def test_unused_styles_in_manifest_rejected_before_parser(tmp_path: Path) -> None:
    base = tmp_path / "base.xlsx"
    path = tmp_path / "unused-styles.xlsx"
    _workbook(base, [[1]])
    styles = b"".join(
        b'<xf numFmtId="' + str(number).encode() + b'"/>' for number in range(100_000)
    )
    with (
        zipfile.ZipFile(base) as source,
        zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive,
    ):
        for name in source.namelist():
            content = source.read(name)
            if name == "xl/styles.xml":
                before, separator, remaining = content.partition(b'<cellXfs count="1">')
                assert separator
                _, separator, after = remaining.partition(b"</cellXfs>")
                assert separator
                content = (
                    before
                    + b'<cellXfs count="100001"><xf numFmtId="0"/>'
                    + styles
                    + b"</cellXfs>"
                    + after
                )
            archive.writestr(name, content)

    with zipfile.ZipFile(path) as archive:
        member = archive.getinfo("xl/styles.xml")
        assert member.file_size < budget.MAX_XLSX_MEMBER_BYTES
        assert (
            member.file_size < member.compress_size * budget.MAX_XLSX_COMPRESSION_RATIO
        )
    assert path.stat().st_size < 1_000_000

    with patch("openpyxl.load_workbook") as parser:
        with pytest.raises(budget.SpreadsheetLimitExceeded, match="styles"):
            budget.extract_bounded_spreadsheet_text(str(path))
    parser.assert_not_called()


def test_canonical_styles_without_manifest_override_still_bounded(
    tmp_path: Path,
) -> None:
    base = tmp_path / "base.xlsx"
    path = tmp_path / "styles-no-override.xlsx"
    _workbook(base, [[1]])
    styles = b"".join(
        b'<xf numFmtId="' + str(number).encode() + b'"/>' for number in range(100_000)
    )
    with (
        zipfile.ZipFile(base) as source,
        zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive,
    ):
        for name in source.namelist():
            content = source.read(name)
            if name == "[Content_Types].xml":
                override = (
                    b'<Override PartName="/xl/styles.xml" ContentType="'
                    + budget.STYLES_CONTENT_TYPE.encode()
                    + b'"/>'
                )
                assert override in content
                content = content.replace(override, b"")
            elif name == "xl/styles.xml":
                before, separator, remaining = content.partition(b'<cellXfs count="1">')
                assert separator
                _, separator, after = remaining.partition(b"</cellXfs>")
                assert separator
                content = (
                    before
                    + b'<cellXfs count="100001"><xf numFmtId="0"/>'
                    + styles
                    + b"</cellXfs>"
                    + after
                )
            archive.writestr(name, content)

    assert path.stat().st_size < 1_000_000
    with patch("openpyxl.load_workbook") as parser:
        with pytest.raises(budget.SpreadsheetLimitExceeded, match="styles"):
            budget.extract_bounded_spreadsheet_text(str(path))
    parser.assert_not_called()


def test_styles_up_to_record_budget_fit_member_budget(tmp_path: Path) -> None:
    base = tmp_path / "base.xlsx"
    path = tmp_path / "boundary-styles.xlsx"
    _workbook(base, [[1]])
    with zipfile.ZipFile(base) as source:
        base_styles = budget._Styles()
        budget.parse_xml(io.BytesIO(source.read("xl/styles.xml")), base_styles)
    added = budget.MAX_XLSX_STYLE_RECORDS - base_styles.records
    assert added > budget.MAX_XLSX_METADATA_ELEMENTS_PER_MEMBER
    styles = b"".join(
        b'<xf numFmtId="' + str(number).encode() + b'"/>' for number in range(added)
    )
    with (
        zipfile.ZipFile(base) as source,
        zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive,
    ):
        for name in source.namelist():
            content = source.read(name)
            if name == "xl/styles.xml":
                before, separator, remaining = content.partition(b'<cellXfs count="1">')
                assert separator
                _, separator, after = remaining.partition(b"</cellXfs>")
                assert separator
                content = (
                    before
                    + b'<cellXfs count="'
                    + str(added + 1).encode()
                    + b'"><xf numFmtId="0"/>'
                    + styles
                    + b"</cellXfs>"
                    + after
                )
            archive.writestr(name, content)

    budget._check_xlsx_archive(str(path))


def _with_styles_block(
    tmp_path: Path, opening: bytes, closing: bytes, block: bytes
) -> Path:
    """Copy a small workbook and replace one styles.xml collection."""
    base = tmp_path / "base.xlsx"
    path = tmp_path / "styles-block.xlsx"
    _workbook(base, [[1]])
    with (
        zipfile.ZipFile(base) as source,
        zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive,
    ):
        for name in source.namelist():
            content = source.read(name)
            if name == "xl/styles.xml":
                before, separator, remaining = content.partition(opening)
                assert separator
                _, separator, after = remaining.partition(closing)
                assert separator
                content = before + block + after
            archive.writestr(name, content)
    return path


def test_record_budget_of_cell_formats_with_children_fits_member_budget(
    tmp_path: Path,
) -> None:
    # A cell format usually carries <alignment>, and often <protection>. The
    # per-member element cap must not reject what the record budget allows.
    # Guard: spreadsheet_ingestion_budget.py _metadata_member_limit, the
    # MAX_XLSX_STYLE_CHILDREN_PER_RECORD term.
    base = tmp_path / "probe.xlsx"
    _workbook(base, [[1]])
    with zipfile.ZipFile(base) as source:
        base_styles = budget._Styles()
        budget.parse_xml(io.BytesIO(source.read("xl/styles.xml")), base_styles)
    added = budget.MAX_XLSX_STYLE_RECORDS - base_styles.records
    # Numbered so the member stays under the compression-ratio cap.
    formats = b"".join(
        b'<xf numFmtId="' + str(number).encode() + b'"><alignment/><protection/></xf>'
        for number in range(added)
    )
    path = _with_styles_block(
        tmp_path,
        b'<cellXfs count="1">',
        b"</cellXfs>",
        b'<cellXfs count="'
        + str(added + 1).encode()
        + b'"><xf numFmtId="0"/>'
        + formats
        + b"</cellXfs>",
    )

    budget._check_xlsx_archive(str(path))


def test_styles_children_over_member_budget_rejected_before_parser(
    tmp_path: Path,
) -> None:
    # Records stay under MAX_XLSX_STYLE_RECORDS, so only the per-member
    # element cap can reject this part. Without it the part is bounded only
    # by the whole-archive element budget.
    # Guard: spreadsheet_ingestion_budget.py _metadata_member_limit, the
    # ``xl/styles.xml`` branch.
    fonts = 30_000
    children_per_font = 5
    assert fonts < budget.MAX_XLSX_STYLE_RECORDS
    assert fonts * (1 + children_per_font) > budget._metadata_member_limit(
        "xl/styles.xml"
    )
    assert fonts * (1 + children_per_font) < budget.MAX_XLSX_XML_ELEMENTS - 1_000
    # Numbered so the member stays under the compression-ratio cap.
    font_records = b"".join(
        b'<font><b/><i/><u/><strike/><sz val="' + str(number).encode() + b'"/></font>'
        for number in range(fonts)
    )
    path = _with_styles_block(
        tmp_path,
        b'<fonts count="1">',
        b"</fonts>",
        b'<fonts count="' + str(fonts).encode() + b'">' + font_records + b"</fonts>",
    )

    with patch("openpyxl.load_workbook") as parser:
        with pytest.raises(budget.SpreadsheetLimitExceeded, match="XML member"):
            budget.extract_bounded_spreadsheet_text(str(path))
    parser.assert_not_called()


def _with_xml_part(tmp_path: Path, part: str, children: int) -> Path:
    """Copy a small workbook and add one XML part with a root and N children."""
    base = tmp_path / "base.xlsx"
    path = tmp_path / "extra-part.xlsx"
    _workbook(base, [[1]])
    cells = b"".join(
        b'<c r="A' + str(number).encode() + b'" i="1"/>'
        for number in range(1, children + 1)
    )
    with (
        zipfile.ZipFile(base) as source,
        zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive,
    ):
        for name in source.namelist():
            archive.writestr(name, source.read(name))
        archive.writestr(
            part,
            b'<calcChain xmlns="http://schemas.openxmlformats.org/'
            b'spreadsheetml/2006/main">' + cells + b"</calcChain>",
        )
    return path


@pytest.mark.parametrize(
    "formula_cells",
    [
        budget.MAX_XLSX_METADATA_ELEMENTS_PER_MEMBER + 1,
        budget.MAX_SPREADSHEET_CELLS,
    ],
)
def test_calc_chain_within_cell_budget_is_accepted(
    tmp_path: Path, formula_cells: int
) -> None:
    path = _with_xml_part(tmp_path, "xl/calcChain.xml", formula_cells)

    budget._check_xlsx_archive(str(path))


def test_calc_chain_over_cell_budget_rejected_before_parser(tmp_path: Path) -> None:
    path = _with_xml_part(
        tmp_path, "xl/calcChain.xml", budget.MAX_SPREADSHEET_CELLS + 1
    )

    with patch("openpyxl.load_workbook") as parser:
        with pytest.raises(budget.SpreadsheetLimitExceeded, match="XML member"):
            budget.extract_bounded_spreadsheet_text(str(path))
    parser.assert_not_called()


@pytest.mark.parametrize(
    "part",
    ["xl/custom/calcChain.xml", "xl/pivotCache/pivotCacheRecords1.xml"],
)
def test_unrelated_metadata_part_keeps_generic_member_cap(
    tmp_path: Path, part: str
) -> None:
    # Root plus MAX children is one element over the generic per-member cap.
    path = _with_xml_part(tmp_path, part, budget.MAX_XLSX_METADATA_ELEMENTS_PER_MEMBER)

    with patch("openpyxl.load_workbook") as parser:
        with pytest.raises(budget.SpreadsheetLimitExceeded, match="XML member"):
            budget.extract_bounded_spreadsheet_text(str(path))
    parser.assert_not_called()


def test_workbook_defined_names_metadata_is_bounded(tmp_path: Path) -> None:
    base = tmp_path / "base.xlsx"
    path = tmp_path / "defined-names.xlsx"
    _workbook(base, [[1]])
    names = b"".join(
        b'<definedName name="n' + str(number).encode() + b'">Sheet!$A$1</definedName>'
        for number in range(100_000)
    )
    with (
        zipfile.ZipFile(base) as source,
        zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive,
    ):
        for name in source.namelist():
            content = source.read(name)
            if name == "xl/workbook.xml":
                assert b"<definedNames/>" in content
                content = content.replace(
                    b"<definedNames/>", b"<definedNames>" + names + b"</definedNames>"
                )
            archive.writestr(name, content)

    assert path.stat().st_size < 1_000_000
    with patch("openpyxl.load_workbook") as parser:
        with pytest.raises(budget.SpreadsheetLimitExceeded, match="defined names"):
            budget.extract_bounded_spreadsheet_text(str(path))
    parser.assert_not_called()


def test_worksheet_relationship_metadata_is_bounded(tmp_path: Path) -> None:
    base = tmp_path / "base.xlsx"
    path = tmp_path / "worksheet-relations.xlsx"
    _workbook(base, [[1]])
    relationships = b"".join(
        b'<Relationship Id="r' + str(number).encode() + b'" Type="x" Target="x"/>'
        for number in range(100_000)
    )
    with (
        zipfile.ZipFile(base) as source,
        zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive,
    ):
        for name in source.namelist():
            archive.writestr(name, source.read(name))
        archive.writestr(
            "xl/worksheets/_rels/sheet1.xml.rels",
            b'<Relationships xmlns="http://schemas.openxmlformats.org/'
            b'package/2006/relationships">' + relationships + b"</Relationships>",
        )

    assert path.stat().st_size < 1_000_000
    with patch("openpyxl.load_workbook") as parser:
        with pytest.raises(budget.SpreadsheetLimitExceeded, match="XML member"):
            budget.extract_bounded_spreadsheet_text(str(path))
    parser.assert_not_called()


@pytest.mark.parametrize("alias_as_strings", [False, True])
def test_ignored_core_metadata_is_bounded(
    tmp_path: Path, alias_as_strings: bool
) -> None:
    base = tmp_path / "base.xlsx"
    path = tmp_path / "core-metadata.xlsx"
    _workbook(base, [[1]])
    elements = b"".join(
        b'<x:n x:id="' + str(number).encode() + b'"/>' for number in range(100_000)
    )
    with (
        zipfile.ZipFile(base) as source,
        zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive,
    ):
        for name in source.namelist():
            content = source.read(name)
            if name == "[Content_Types].xml" and alias_as_strings:
                content = content.replace(
                    b"</Types>",
                    b'<Override PartName="/docProps/core.xml" ContentType="'
                    + budget.SHARED_STRINGS_CONTENT_TYPE.encode()
                    + b'"/></Types>',
                )
            elif name == "docProps/core.xml":
                content = (
                    b'<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/'
                    b'package/2006/metadata/core-properties" xmlns:x="urn:attacker">'
                    + elements
                    + b"</cp:coreProperties>"
                )
            archive.writestr(name, content)

    assert path.stat().st_size < 1_000_000
    with patch("openpyxl.load_workbook") as parser:
        with pytest.raises(budget.SpreadsheetLimitExceeded, match="XML member"):
            budget.extract_bounded_spreadsheet_text(str(path))
    parser.assert_not_called()


def test_xml_node_budget_covers_unreferenced_xml_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "base.xlsx"
    path = tmp_path / "extra-xml.xlsx"
    _workbook(base, [[1]])
    monkeypatch.setattr(budget, "MAX_XLSX_XML_ELEMENTS", 1_000)
    with (
        zipfile.ZipFile(base) as source,
        zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive,
    ):
        for name in source.namelist():
            archive.writestr(name, source.read(name))
        archive.writestr(
            "xl/custom/extra.xml",
            b"<root>"
            + b"".join(
                b'<n id="' + str(number).encode() + b'"/>' for number in range(1_000)
            )
            + b"</root>",
        )

    with patch("openpyxl.load_workbook") as parser:
        with pytest.raises(budget.SpreadsheetLimitExceeded, match="XML"):
            budget.extract_bounded_spreadsheet_text(str(path))
    parser.assert_not_called()


def test_xml_element_budget_bounds_one_rich_shared_string(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "base.xlsx"
    path = tmp_path / "rich-string.xlsx"
    _workbook(base, [[1]])
    monkeypatch.setattr(budget, "MAX_XLSX_XML_ELEMENTS", 100)
    with (
        zipfile.ZipFile(base) as source,
        zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive,
    ):
        for name in source.namelist():
            content = source.read(name)
            if name == "[Content_Types].xml":
                content = content.replace(
                    b"</Types>",
                    b'<Override PartName="/xl/sharedStrings.xml" ContentType="'
                    + budget.SHARED_STRINGS_CONTENT_TYPE.encode()
                    + b'"/></Types>',
                )
            archive.writestr(name, content)
        archive.writestr(
            "xl/sharedStrings.xml",
            b'<sst xmlns="http://schemas.openxmlformats.org/'
            b'spreadsheetml/2006/main"><si>'
            + b"<r><t>x</t></r>" * 100
            + b"</si></sst>",
        )

    with patch("openpyxl.load_workbook") as parser:
        with pytest.raises(budget.SpreadsheetLimitExceeded, match="XML"):
            budget.extract_bounded_spreadsheet_text(str(path))
    parser.assert_not_called()


@pytest.mark.parametrize(
    "part",
    [
        "xl/worksheets/sheet1.xml",
        "xl/custom/actual-sheet.xml",
        "custom/actual-sheet.xml",
    ],
)
def test_fifty_thousand_regular_cells_fit_xml_element_budget(
    tmp_path: Path, part: str
) -> None:
    base = tmp_path / "base.xlsx"
    path = tmp_path / "fifty-thousand.xlsx"
    _workbook(base, [[1]])
    rows = b"".join(
        b'<row r="'
        + str(row).encode()
        + b'">'
        + b"".join(
            b'<c r="'
            + get_column_letter(column).encode()
            + str(row).encode()
            + b'"><v>1</v></c>'
            for column in range(1, 101)
        )
        + b"</row>"
        for row in range(1, 501)
    )
    with (
        zipfile.ZipFile(base) as source,
        zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive,
    ):
        for name in source.namelist():
            content = source.read(name)
            target = name
            if name == "xl/worksheets/sheet1.xml":
                before, separator, remaining = content.partition(b"<sheetData>")
                assert separator
                _, separator, after = remaining.partition(b"</sheetData>")
                assert separator
                content = before + b"<sheetData>" + rows + b"</sheetData>" + after
                target = part
            elif (
                name == "xl/_rels/workbook.xml.rels"
                and part != "xl/worksheets/sheet1.xml"
            ):
                content = content.replace(
                    b"/xl/worksheets/sheet1.xml", b"/" + part.encode()
                )
            archive.writestr(target, content)

    budget._check_xlsx_archive(str(path))


def test_malformed_worksheet_xml_is_safely_rejected_before_parser(
    tmp_path: Path,
) -> None:
    base = tmp_path / "base.xlsx"
    path = tmp_path / "malformed-sheet.xlsx"
    _workbook(base, [[1]])
    with (
        zipfile.ZipFile(base) as source,
        zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive,
    ):
        for name in source.namelist():
            content = source.read(name)
            if name == "xl/worksheets/sheet1.xml":
                content = (
                    b'<!DOCTYPE worksheet [<!ENTITY secret "private">]><worksheet/>'
                )
            archive.writestr(name, content)

    with patch("openpyxl.load_workbook") as parser:
        with pytest.raises(
            budget.SpreadsheetExtractionError, match="Spreadsheet could not be parsed"
        ) as error:
            budget.extract_bounded_spreadsheet_text(str(path))
    parser.assert_not_called()
    assert "private" not in str(error.value)


def test_row_outside_sheet_data_still_counts_before_parser(tmp_path: Path) -> None:
    base = tmp_path / "base.xlsx"
    path = tmp_path / "unwrapped-row.xlsx"
    _workbook(base, [[1]])
    cells = b'<c r="A1"><v>1</v></c>' * (budget.MAX_SPREADSHEET_COLUMNS + 1)
    with (
        zipfile.ZipFile(base) as source,
        zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive,
    ):
        for name in source.namelist():
            content = source.read(name)
            if name == "xl/worksheets/sheet1.xml":
                content = (
                    b'<worksheet xmlns="http://schemas.openxmlformats.org/'
                    b'spreadsheetml/2006/main"><row r="1">'
                    + cells
                    + b"</row></worksheet>"
                )
            archive.writestr(name, content)

    with patch("openpyxl.load_workbook") as parser:
        with pytest.raises(budget.SpreadsheetLimitExceeded, match="columns"):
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
    with patch("openpyxl.load_workbook") as parser:
        with pytest.raises(budget.SpreadsheetLimitExceeded, match="cells"):
            budget.extract_bounded_spreadsheet_text(str(path))
    parser.assert_not_called()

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
