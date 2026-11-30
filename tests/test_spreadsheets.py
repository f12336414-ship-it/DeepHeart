from datetime import datetime
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from openpyxl import Workbook, load_workbook
from pydantic import ValidationError

from deepheart.capabilities.documents.spreadsheets import WorkbookDraft, read_spreadsheet, render_spreadsheet


def sales_sheet():
    return {
        "name": "收支", "headers": ["项目", "金额", "占比", "日期"],
        "column_formats": ["text", "money", "percent", "date"],
        "rows": [
            ["甲", 180.51, 0.3, "2026-10-01"],
            ["乙", 219.49, 0.7, "2026-11-02"],
            ["合计", {"formula": "=SUM($B$2:B3)"}, {"formula": "=ROUND(C2+C3,2)"}, None],
        ],
    }


def test_excel_output_preserves_editable_types_and_exact_source_values(tmp_path):
    supplementary = {"name": "标识", "headers": ["=标识", "说明"], "rows": [
        [12345678901234567890123456789001, '=HYPERLINK("example","text")'],
        ["0042", True],
    ]}
    draft = WorkbookDraft(title="收支记录", sheets=[sales_sheet(), supplementary])
    file = tmp_path / "Sales.xlsx"
    file.write_bytes(render_spreadsheet(draft))
    book = load_workbook(file)
    try:
        assert book.sheetnames == ["收支", "标识"]
        sheet = book["收支"]
        assert sheet.freeze_panes == "A2" and sheet.auto_filter.ref == "A1:D4"
        assert sheet["A1"].font.bold and sheet["D2"].value == datetime(2026, 10, 1)
        assert (sheet["B2"].value, sheet["B3"].value) == (180.51, 219.49)
        assert sum(sheet[key].value for key in ("B2", "B3")) == 400
        assert sheet["B4"].data_type == "f" and sheet["B4"].value == "=SUM($B$2:B3)"
        assert sheet["C4"].value == "=ROUND(C2+C3,2)"
        assert sheet["C2"].value == 0.3 and sheet["C2"].number_format == "0.00%"
        ids = book["标识"]
        assert ids["A2"].value == "12345678901234567890123456789001"
        assert ids["A1"].data_type == ids["A2"].data_type == ids["B2"].data_type == "s"
        assert ids["A3"].value == "0042" and ids["B3"].value is True
    finally:
        book.close()
    text = read_spreadsheet(file)
    assert all(value in text for value in ('工作表 "收支"', '工作表 "标识"', '180.51', '219.49', '2026-10-01', '=SUM($B$2:B3)', '0042'))


def test_read_external_workbook_preserves_last_saved_formula_result(tmp_path):
    # openpyxl intentionally leaves formula caches empty. Simulate a sheet saved by a calculating client.
    draft = WorkbookDraft(title="收支", sheets=[sales_sheet()])
    file = tmp_path / "original.xlsx"
    file.write_bytes(render_spreadsheet(draft))
    cached = tmp_path / "calculated.xlsx"
    with ZipFile(file) as source, ZipFile(cached, "w") as target:
        for name in source.namelist():
            data = source.read(name)
            if name == "xl/worksheets/sheet1.xml":
                before = b"<f>SUM($B$2:B3)</f><v></v>"
                assert before in data
                data = data.replace(before, b"<f>SUM($B$2:B3)</f><v>400</v>")
            target.writestr(name, data)
    assert '"formula": "=SUM($B$2:B3)", "cached": 400' in read_spreadsheet(cached)


@pytest.mark.parametrize("expr", [
    "=WEBSERVICE(A2)", "='[other.xlsx]Sheet'!B2", "=SUM(B2:B4)", "=C65", "=SUM(B3:B2)",
])
def test_workbook_rejects_external_self_and_invalid_formula_references(expr):
    table = sales_sheet()
    table["rows"][2][1] = {"formula": expr}
    with pytest.raises(ValidationError):
        WorkbookDraft(title="汇总", sheets=[table])


def test_workbook_rejects_ambiguous_or_unwritable_data():
    with pytest.raises(ValidationError):
        WorkbookDraft(title="汇总", sheets=[sales_sheet(), sales_sheet()])
    for value in [float("nan"), float("inf"), "含\x00空字符"]:
        with pytest.raises(ValidationError):
            WorkbookDraft(title="汇总", sheets=[{"name": "表", "headers": ["金额"], "rows": [[value]]}])
    with pytest.raises(ValidationError):
        WorkbookDraft(title="汇总", sheets=[{"name": "表", "headers": ["金额"], "rows": [[1, 2]]}])


def test_read_empty_and_sparse_oversized_books(tmp_path: Path):
    book = Workbook()
    path = tmp_path / "source.xlsx"
    book.save(path)
    assert read_spreadsheet(path) == ""
    book.active["A50000"] = "超出范围"
    book.save(path)
    with pytest.raises(ValueError, match="上限"):
        read_spreadsheet(path)


def test_uploaded_workbook_uses_hardened_xml_stream_reader():
    from defusedxml import ElementTree
    from openpyxl.reader import strings
    from openpyxl.worksheet import _reader

    # Both streaming entry points used for real workbook input must reject entity expansion.
    assert strings.iterparse is ElementTree.iterparse
    assert _reader.iterparse is ElementTree.iterparse


def test_explicit_financial_column_stores_numeric_text_as_numbers_and_accepts_empty_template():
    draft = WorkbookDraft(title="费用", sheets=[
        {"name": "费用", "headers": ["金额", "百分比"], "column_formats": ["money", "percent"],
         "rows": [["1,206.75", "3.5%"], ["", None], [{"formula": "=SUM(A2:A3)"}, 0.25]]},
        {"name": "空白模板", "headers": ["编号", "日期"], "column_formats": ["text", "date"], "rows": []},
    ])
    book = load_workbook(BytesIO(render_spreadsheet(draft)))
    try:
        sheet = book["费用"]
        assert sheet["A2"].data_type == "n" and sheet["A2"].value == 1206.75
        assert sheet["B2"].data_type == "n" and sheet["B2"].value == 0.035
        assert sheet["A3"].value is None and sheet["A4"].data_type == "f"
        template = book["空白模板"]
        assert list(template.values) == [("编号", "日期")]
        assert template.freeze_panes == "A2"
        assert template.column_dimensions["B"].number_format == "yyyy-mm-dd"
    finally:
        book.close()


@pytest.mark.parametrize("quantity", [12345678901234567, "1000000000000000.08", "1,23.00", "2元"])
def test_explicit_numeric_column_rejects_values_excel_would_silently_drop(quantity):
    draft = WorkbookDraft(title="费用", sheets=[{
        "name": "明细", "headers": ["金额"], "rows": [[quantity]], "column_formats": ["money"],
    }])
    with pytest.raises(ValueError, match="数值"):
        render_spreadsheet(draft)
