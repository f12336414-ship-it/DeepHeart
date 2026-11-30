"""Render a paginated, searchable PDF with an embedded CJK TrueType font."""

import hashlib
from io import BytesIO
import os
from pathlib import Path
from threading import Lock
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate


_FONT_LOCK = Lock()


def _font_path() -> Path:
    custom = os.getenv("DEEPHEART_PDF_FONT")
    if custom:
        path = Path(custom)
        if path.is_file() and path.is_absolute():
            return path
        raise ValueError("DEEPHEART_PDF_FONT 需要指向可读取的中文 TrueType 字体文件。")
    candidates = [
        Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
        Path("/usr/share/fonts/truetype/arphic/uming.ttc"),
        Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/msyh.ttc",
    ]
    for path in candidates:
        if path.is_file():
            return path
    raise ValueError("缺少可嵌入的中文字体，请在 DeepHeart worker 安装 fonts-wqy-zenhei。")


def _embedded_font() -> str:
    path = _font_path()
    name = "DeepHeart-" + hashlib.sha256(os.fsencode(path)).hexdigest()[:16]
    with _FONT_LOCK:
        if name not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(name, str(path), subfontIndex=0))
    return name


def _literal(value: str) -> str:
    # Platypus Paragraph supports markup. Treat model and attachment text as literal.
    return "<br/>".join(escape(line) for line in value.splitlines())


def render_pdf(draft) -> bytes:
    font = _embedded_font()
    out = BytesIO()
    pdf = SimpleDocTemplate(out, pagesize=A4, title=draft.title, author="DeepHeart",
                            leftMargin=23*mm, rightMargin=23*mm, topMargin=23*mm, bottomMargin=23*mm)
    body = ParagraphStyle("Body", fontName=font, fontSize=11, leading=17, wordWrap="CJK",
                          spaceAfter=8, textColor=colors.HexColor("#1C2834"), allowWidows=0, allowOrphans=0)
    title = ParagraphStyle("Title", parent=body, fontSize=20, leading=28, spaceAfter=16,
                           textColor=colors.HexColor("#12263A"), alignment=TA_CENTER, keepWithNext=1)
    heading = ParagraphStyle("Heading", parent=body, fontSize=14, leading=21, spaceBefore=7,
                             spaceAfter=5, textColor=colors.HexColor("#19475D"), keepWithNext=1)
    story = [Paragraph(_literal(draft.title), title)]
    if draft.introduction.strip():
        story.append(Paragraph(_literal(draft.introduction), body))
    for section in draft.sections:
        story.append(Paragraph(_literal(section.heading), heading))
        story.extend(Paragraph(_literal(text), body) for text in section.paragraphs if text.strip())

    def page_number(canvas, doc):
        canvas.saveState()
        canvas.setFont(font, 9)
        canvas.setFillColor(colors.HexColor("#465A66"))
        canvas.drawCentredString(A4[0]/2, 11*mm, str(doc.page))
        canvas.restoreState()

    pdf.build(story, onFirstPage=page_number, onLaterPages=page_number)
    return out.getvalue()
