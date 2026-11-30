"""Render editable Word reports from a structured narrative."""

from io import BytesIO
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor
from pydantic import BaseModel, Field

class Section(BaseModel):
    heading: str = Field(max_length=120)
    paragraphs: list[str] = Field(min_length=1, max_length=40)


class Draft(BaseModel):
    title: str = Field(default="", max_length=100)
    introduction: str = ""
    sections: list[Section] = Field(default_factory=list, max_length=40)
    minimum_chars: int = Field(default=0, ge=0, le=20000)


def render_word(draft: Draft) -> bytes:
    document = Document()
    section = document.sections[0]
    section.page_height, section.page_width = Cm(29.7), Cm(21)
    section.left_margin = section.right_margin = Cm(2.6)
    for name, font, size in (("Normal", "宋体", 12), ("Title", "黑体", 20), ("Heading 1", "黑体", 15)):
        style = document.styles[name]
        style.font.name, style.font.size, style.font.color.rgb = font, Pt(size), RGBColor(0, 0, 0)
        fonts = style.element.get_or_add_rPr().rFonts
        for attr in ("asciiTheme", "hAnsiTheme", "eastAsiaTheme"):
            fonts.attrib.pop(qn(f"w:{attr}"), None)
        fonts.set(qn("w:eastAsia"), font)
    title = document.styles["Title"]
    title.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.CENTER
    title.paragraph_format.keep_with_next = True
    props = title.element.get_or_add_pPr()
    border = props.find(qn("w:pBdr"))
    if border is not None:
        props.remove(border)
    body = document.styles["Normal"].paragraph_format
    body.line_spacing, body.space_after = 1.5, Pt(6)
    heading = document.styles["Heading 1"].paragraph_format
    heading.space_before, heading.space_after = Pt(11), Pt(4)
    document.core_properties.title = draft.title
    document.add_paragraph(draft.title, style="Title")
    if draft.introduction.strip():
        document.add_paragraph(draft.introduction)
    for part in draft.sections:
        document.add_heading(part.heading, level=1)
        for para in part.paragraphs:
            document.add_paragraph(para)
    stream = BytesIO()
    document.save(stream)
    return stream.getvalue()
