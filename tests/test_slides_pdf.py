from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

from pptx import Presentation
from pptx.util import Inches
import pytest
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

from deepheart.capabilities.documents.pdf_output import _embedded_font, render_pdf
from deepheart.capabilities.documents.slides import Slide, SlideDeck, read_slides, render_slides


def test_slide_deck_is_editable_paginates_and_preserves_last_point(tmp_path):
    deck = SlideDeck(title="季度项目复盘", slides=[
        Slide(title="关键进展", bullets=["完成 274 笔人工复核", "跨部门交接记录归档。" * 40, "末项：核对回执"]),
        Slide(title="下一阶段", bullets=["下周三复查库存"]),
    ])
    path = tmp_path / "复盘.pptx"
    path.write_bytes(render_slides(deck))
    presentation = Presentation(path)
    assert len(presentation.slides) > len(deck.slides)
    assert presentation.core_properties.title == deck.title
    assert all(any(shape.has_text_frame for shape in s.shapes) for s in presentation.slides)
    text = read_slides(path)
    assert "完成 274 笔人工复核" in text and "（续）" in text
    assert text.index("末项：核对回执") < text.index("下周三复查库存")
    with pytest.raises(ValueError, match="需要 2 页"):
        render_slides(deck, slide_count=2)


def test_slide_reader_returns_table_cells_even_without_title(tmp_path):
    incoming = Presentation()
    table = incoming.slides.add_slide(incoming.slide_layouts[6]).shapes.add_table(
        2, 2, Inches(1), Inches(1), Inches(6), Inches(2)).table
    table.cell(0, 0).text = "班别"
    table.cell(0, 1).text = "单数"
    table.cell(1, 0).text = "夜班"
    table.cell(1, 1).text = "38"
    path = tmp_path / "原始数据.pptx"
    incoming.save(path)
    assert "班别\t单数\n夜班\t38" in read_slides(path)


def test_text_pdf_embeds_glyphs_and_keeps_markup_literal(tmp_path):
    try:
        font = _embedded_font()
    except ValueError as err:
        pytest.skip(str(err))
    assert isinstance(pdfmetrics.getFont(font), TTFont)
    draft = SimpleNamespace(title="门店月报", introduction="真实读取中文", sections=[
        SimpleNamespace(heading="复核结果", paragraphs=["事项 274，<b>原样显示</b> & 已核对。"] * 55),
        SimpleNamespace(heading="后续计划", paragraphs=["最后一段"]),
    ])
    data = render_pdf(draft)
    assert data.startswith(b"%PDF-") and b"/FontFile2" in data and b"/ToUnicode" in data
    path = tmp_path / "报告.pdf"
    path.write_bytes(data)
    binary = shutil.which("pdftotext")
    if binary:
        text = subprocess.check_output([binary, "-enc", "UTF-8", str(path), "-"]).decode("utf-8")
        assert text.count("\f") >= 2
        assert "门店月报" in text and "事项 274" in text and "最后一段" in text
        assert "<b>原样显示</b> &" in text


def test_missing_configured_pdf_font_reports_the_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPHEART_PDF_FONT", str(Path(tmp_path) / "missing.ttf"))
    with pytest.raises(ValueError, match="DEEPHEART_PDF_FONT"):
        render_pdf(SimpleNamespace(title="a", introduction="", sections=[]))
