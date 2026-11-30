"""Read bounded workbook tables and create editable Excel files from structured data."""

from contextlib import ExitStack, closing
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
import json
import re
import unicodedata
from pathlib import Path
from typing import Annotated, Literal

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils.cell import get_column_letter, range_boundaries
from pydantic import (
    AfterValidator, BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt,
    field_validator, model_validator,
)

from .office_files import check_office_archive


_SHEETS = 16
_ROWS = 2000
_COLUMNS = 64
_CELLS = 16000
_TEXT_LIMIT = 40000
_CELL_REF = r"\$?[A-Z]{1,3}\$?[1-9][0-9]{0,5}"
_RANGE = rf"{_CELL_REF}(?::{_CELL_REF})?"
_NUMBER = r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)"
_TERM = rf"(?:{_CELL_REF}|{_NUMBER})"
_ARITHMETIC = rf"-?{_TERM}(?:[+*/-]-?{_TERM})*"
_AGGREGATE = rf"(?:SUM|AVERAGE|MIN|MAX|COUNT)\({_RANGE}(?:,{_RANGE})*\)"
_EXPRESSION = rf"(?:{_AGGREGATE}|{_ARITHMETIC})"
_FORMULA = re.compile(rf"=(?:{_EXPRESSION}|ROUND\({_EXPRESSION},[0-9]{{1,2}}\))\Z")

Format = Literal["general", "text", "integer", "number", "money", "percent", "date"]
_NUMERIC_FORMATS = {"integer", "number", "money", "percent"}
_NUMERIC_TEXT = re.compile(r"[+-]?(?:(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]{1,3})?")
_FORMATS = {
    "general": "General", "text": "@", "integer": "#,##0", "number": "#,##0.00##",
    "money": "#,##0.00;[Red](#,##0.00);0.00", "percent": "0.00%", "date": "yyyy-mm-dd",
}
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _xml_text(value: str) -> str:
    if _INVALID_XML.search(value):
        raise ValueError("Excel 文字中包含无效字符")
    return value


Text = Annotated[str, Field(strict=True, max_length=4000), AfterValidator(_xml_text)]
Heading = Annotated[str, Field(strict=True, min_length=1, max_length=160), AfterValidator(_xml_text)]


class Formula(BaseModel):
    """An explicit, same-sheet Excel formula. Examples: =B2*C2, =SUM(D2:D5), =ROUND(B2*C2,2)."""

    model_config = ConfigDict(extra="forbid")
    formula: str = Field(min_length=2, max_length=300)

    @field_validator("formula")
    @classmethod
    def supported_formula(cls, value: str) -> str:
        value = value.replace(" ", "").upper()
        if not _FORMULA.fullmatch(value):
            raise ValueError("公式仅支持本表单元格的四则运算、SUM、AVERAGE、MIN、MAX、COUNT 和 ROUND")
        return value


Cell = Text | StrictBool | StrictInt | StrictFloat | Formula | None


class Worksheet(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    name: Annotated[str, AfterValidator(_xml_text)] = Field(min_length=1, max_length=31)
    headers: list[Heading] = Field(min_length=1, max_length=_COLUMNS)
    rows: list[Annotated[list[Cell], Field(max_length=_COLUMNS)]] = Field(max_length=_ROWS)
    column_formats: list[Format] = Field(default_factory=list, max_length=_COLUMNS,
                                         description="Optional format per column in header order. Supply percentages as fractions and dates as YYYY-MM-DD.")

    @model_validator(mode="after")
    def valid_table(self):
        if (not self.name.strip() or self.name.startswith("'") or self.name.endswith("'")
                or re.search(r"[\\/*?:\[\]\x00-\x1f]", self.name)):
            raise ValueError("无效的 Excel 工作表名")
        columns = len(self.headers)
        if self.column_formats and len(self.column_formats) != columns:
            raise ValueError("列格式数量应和表头一致")
        for i, row in enumerate(self.rows, 2):
            if len(row) != columns:
                raise ValueError(f"第 {i} 行的列数与表头不一致")
            for j, value in enumerate(row, 1):
                if isinstance(value, Formula):
                    for area in re.findall(_RANGE, value.formula):
                        left, top, right, bottom = range_boundaries(area)
                        if right > columns or bottom > len(self.rows) + 1 or top > bottom or left > right:
                            raise ValueError("公式引用超出本表数据范围或区间顺序错误")
                        if left <= j <= right and top <= i <= bottom:
                            raise ValueError("公式不能引用自身")
        return self


class WorkbookDraft(BaseModel):
    """An editable Excel workbook. Row 1 is the header. Keep codes as strings and numbers numeric."""

    model_config = ConfigDict(extra="forbid")
    title: Annotated[str, AfterValidator(_xml_text)] = Field(min_length=1, max_length=100)
    sheets: list[Worksheet] = Field(min_length=1, max_length=_SHEETS)

    @model_validator(mode="after")
    def valid_workbook(self):
        if len({sheet.name.casefold() for sheet in self.sheets}) != len(self.sheets):
            raise ValueError("工作表名称必须唯一")
        if sum((len(s.rows) + 1) * len(s.headers) for s in self.sheets) > _CELLS:
            raise ValueError("工作簿超过单元格上限")
        if sum(len(value) for sheet in self.sheets for row in [sheet.headers, *sheet.rows]
               for value in row if isinstance(value, str)) > 500_000:
            raise ValueError("工作簿文字超过 50 万字")
        return self


def _excel_number(value: str | int | float, fmt: Format) -> int | float | None:
    raw = str(value).strip()
    if not raw:
        return None
    percent = fmt == "percent" and raw.endswith("%")
    raw = raw[:-1].strip() if percent else raw
    if not _NUMERIC_TEXT.fullmatch(raw):
        raise ValueError("数值格式列请填写数字，缺失值请留空，文本请用文本列")
    number = Decimal(raw.replace(",", ""))
    digits = "".join(str(digit) for digit in number.as_tuple().digits).rstrip("0")
    if len(digits) > 15:
        raise ValueError("此数值超出 Excel 的 15 位有效数字精度，不能用于数值列")
    if number.is_zero():
        return 0
    if percent:
        number = number.scaleb(-2)
    if not Decimal("2.2250738585072e-308") <= number.copy_abs() <= Decimal("9.99999999999999e307"):
        raise ValueError("此数值超出 Excel 可存储范围")
    if number == number.to_integral_value() and number.adjusted() < 15:
        return int(number)
    return float(number)


def _set_cell(cell, value, fmt: Format):
    if isinstance(value, Formula):
        cell.value = value.formula
    elif fmt in _NUMERIC_FORMATS and value is not None:
        cell.value = _excel_number(value, fmt)
    elif fmt == "text" and value is not None:
        cell.value = str(value)
        cell.data_type = "s"
    elif isinstance(value, str):
        if fmt == "date" and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            cell.value = date.fromisoformat(value)
        else:
            cell.value = value
            cell.data_type = "s"  # Formula-looking source text stays literal on opening the file.
    elif (type(value) is int and abs(value) >= 10**15 or
          type(value) is float and float(format(value, ".15g")) != value):
        # Excel stores only 15 significant digits. Preserve long identifiers and high-precision values.
        cell.value = str(value)
        cell.data_type = "s"
        fmt = "text"
    else:
        cell.value = value
    cell.number_format = _FORMATS[fmt]


def render_spreadsheet(draft: WorkbookDraft) -> bytes:
    book = Workbook()
    book.remove(book.active)
    book.properties.title = draft.title
    header_fill = PatternFill("solid", fgColor="23415B")
    header_font = Font(name="Calibri", bold=True, color="FFFFFF", size=11)
    for table in draft.sheets:
        sheet = book.create_sheet(table.name)
        sheet.freeze_panes = "A2"
        sheet.sheet_view.showGridLines = True
        sheet.row_dimensions[1].height = 25
        formats = table.column_formats or ["general"] * len(table.headers)
        widths = [10] * len(table.headers)
        for i, row in enumerate([table.headers, *table.rows], 1):
            for j, value in enumerate(row, 1):
                cell = sheet.cell(i, j)
                _set_cell(cell, value, "text" if i == 1 else formats[j - 1])
                if i == 1:
                    cell.font = header_font
                    cell.fill = header_fill
                display = "" if value is None or isinstance(value, Formula) else str(value)
                width = sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in display[:48])
                widths[j - 1] = max(widths[j - 1], min(48, width + 3))
                if width > 45 or "\n" in display:
                    cell.alignment = Alignment(wrap_text=True, vertical="top")
        for j, width in enumerate(widths, 1):
            column = sheet.column_dimensions[get_column_letter(j)]
            column.width = width
            column.number_format = _FORMATS[formats[j - 1]]
        sheet.auto_filter.ref = f"A1:{get_column_letter(len(table.headers))}{len(table.rows) + 1}"
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def _cell_value(source, cached):
    value = source.value
    if source.data_type == "f":
        if not isinstance(value, str):
            return {"cached": cached.value, "formula_type": "array or data table"}
        return {"formula": value, "cached": cached.value}
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def read_spreadsheet(path: Path) -> str:
    """Read original cell types and cached formula results without calculating or resolving external links."""
    check_office_archive(path)
    output = []
    chars = cells = populated = 0
    with ExitStack() as resources:
        def open_book(data_only):
            return resources.enter_context(closing(load_workbook(
                path, read_only=True, data_only=data_only, keep_links=False)))
        book, cached = open_book(False), open_book(True)
        if len(book.worksheets) > _SHEETS:
            raise ValueError("工作簿包含太多工作表")
        for sheet in book.worksheets:
            values = cached[sheet.title]
            # Some producers omit or understate dimensions. Stream real rows and stop at explicit bounds.
            sheet.reset_dimensions()
            values.reset_dimensions()
            label = "工作表 " + json.dumps(sheet.title, ensure_ascii=False)
            output.append(label)
            chars += len(label) + 1
            for i, (row, stored) in enumerate(zip(sheet.rows, values.rows, strict=True), 1):
                cells += len(row)
                if i > _ROWS + 1 or len(row) > _COLUMNS or cells > _CELLS:
                    raise ValueError("工作簿超过可读取的行列或单元格上限")
                if not any(c.value is not None for c in row):
                    continue
                populated += 1
                data = [_cell_value(cell, cached_cell) for cell, cached_cell in zip(row, stored, strict=True)]
                line = f"{i}: " + json.dumps(data, ensure_ascii=False, default=str)
                chars += len(line) + 1
                if chars > _TEXT_LIMIT:
                    raise ValueError("工作簿文字超过 4 万字，请缩小工作表范围")
                output.append(line)
    return "\n".join(output) if populated else ""
