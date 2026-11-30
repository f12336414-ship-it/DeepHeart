"""Write editable PowerPoint slides and read visible slide text in presentation order."""

from collections.abc import Iterator
from io import BytesIO
from pathlib import Path
from typing import Annotated
from unicodedata import east_asian_width

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pptx.oxml.xmlchemy import OxmlElement
from pptx.util import Inches, Pt
from pydantic import BaseModel, Field, StringConstraints

from .office_files import check_office_archive


_Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=96)]
_Point = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=900)]


class Slide(BaseModel):
    title: _Title
    bullets: list[_Point] = Field(min_length=1, max_length=14)


class SlideDeck(BaseModel):
    title: _Title
    slides: list[Slide] = Field(min_length=1, max_length=60)


def _width(text: str) -> int:
    return sum(2 if east_asian_width(char) in ("F", "W") or char.isupper() or char in "mw@%" else 1
               for char in text)


def _lines(text: str, width: int) -> Iterator[str]:
    """Wrap explicitly so a viewer without the author's font cannot clip a long bullet."""
    for line in text.splitlines():
        remaining = line.strip()
        while remaining:
            used = 0
            space = 0
            for index, char in enumerate(remaining):
                used += _width(char)
                if used > width:
                    cut = space if space > index // 2 else index
                    break
                if char.isspace():
                    space = index + 1
            else:
                yield remaining
                break
            yield remaining[:cut].rstrip()
            remaining = remaining[cut:].lstrip()


def _pages(points: list[str]) -> Iterator[list[tuple[str, bool]]]:
    page = []
    for point in points:
        for index, line in enumerate(_lines(point, 66)):
            if len(page) == 8:
                yield page
                page = []
            page.append((line, index == 0))
    if page:
        yield page


def _text(slide, value: str, x: float, y: float, w: float, h: float, size: int, color: str,
          *, bold: bool = False) -> None:
    frame = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h)).text_frame
    frame.word_wrap = False
    frame.margin_left = frame.margin_right = frame.margin_top = frame.margin_bottom = 0
    for i, line in enumerate(value.splitlines()):
        para = frame.add_paragraph() if i else frame.paragraphs[0]
        para.space_after = Pt(0)
        para.line_spacing = 1.05
        run = para.add_run()
        run.text = line
        run.font.name = "Microsoft YaHei"
        run.font.size = Pt(size)
        run.font.bold = bold
        run.font.color.rgb = RGBColor.from_string(color)
        props = run._r.get_or_add_rPr()
        props.set("lang", "zh-CN")
        ea = OxmlElement("a:ea")
        ea.set("typeface", "Microsoft YaHei")
        props.append(ea)


def render_slides(deck: SlideDeck, *, slide_count: int | None = None) -> bytes:
    presentation = Presentation()
    presentation.slide_width, presentation.slide_height = Inches(13.333), Inches(7.5)
    presentation.core_properties.title = deck.title
    deck_label = " ".join(deck.title.split())
    for logical in deck.slides:
        for continuation, lines in enumerate(_pages(logical.bullets)):
            if len(presentation.slides) >= 120:
                raise ValueError("演示文稿排版后超过 120 页，请分成几份。")
            slide = presentation.slides.add_slide(presentation.slide_layouts[6])
            slide.background.fill.solid()
            slide.background.fill.fore_color.rgb = RGBColor.from_string("F8FAFC")
            # Keep the deck identity and heading distinct even for long Chinese headings.
            label_size = 10 if _width(deck_label) > 95 else 14
            _text(slide, "\n".join(_lines(deck_label, 125)), .70, .37, 12.0, .51,
                  label_size, "155E75", bold=True)
            title = " ".join(logical.title.split()) + ("（续）" if continuation else "")
            size = 31 if _width(title) <= 85 else 23
            width = 54 if size == 31 else 71
            _text(slide, "\n".join(_lines(title, width)), .70, .99, 12.0, 1.35, size, "172C45", bold=True)
            for row, (line, first) in enumerate(lines):
                top = 2.53 + row * .51
                if first:
                    _text(slide, "•", .75, top, .28, .40, 20, "087887", bold=True)
                _text(slide, line, 1.17, top, 11.43, .46, 20, "1F3042")
    if slide_count is not None and len(presentation.slides) != slide_count:
        raise ValueError(f"排版得到 {len(presentation.slides)} 页，需要 {slide_count} 页。请调整每页文字量和内容分布。")
    out = BytesIO()
    presentation.save(out)
    return out.getvalue()


def _shape_text(shapes) -> Iterator[str]:
    for shape in shapes:
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            yield from _shape_text(shape.shapes)
        elif shape.has_table:
            for row in shape.table.rows:
                yield "\t".join(cell.text for cell in row.cells if not cell.is_spanned)
        elif shape.has_text_frame:
            yield shape.text_frame.text


def read_slides(path: Path) -> str:
    check_office_archive(path)
    deck = Presentation(path)
    if len(deck.slides) > 200:
        raise ValueError("单份演示文稿超过 200 页")
    parts = []
    total = 0
    for page, slide in enumerate(deck.slides, 1):
        content = "\n".join(text for text in _shape_text(slide.shapes) if text.strip())
        if content:
            part = f"第{page}页\n{content}"
            total += len(part) + 2
            if total > 40000:
                raise ValueError("单份演示文稿超过 4 万字")
            parts.append(part)
    return "\n\n".join(parts)
