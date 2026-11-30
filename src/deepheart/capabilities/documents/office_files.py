"""Common bounds for Office attachments before opening them with a format library."""

from pathlib import PurePosixPath
from typing import Literal, get_args
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import DefusedXMLParser
from pydantic import BaseModel, ConfigDict, Field

OfficeFormat = Literal["docx", "xlsx", "pptx", "pdf"]
OUTPUT_SUFFIXES = frozenset(f".{fmt}" for fmt in get_args(OfficeFormat))
OOXML_SUFFIXES = OUTPUT_SUFFIXES - {".pdf"}
CHAT_FILE_CHANNELS = {
    "qq": "QQ 可以接收 Bot 生成的文件。Bot 能使用用户发来的文字，也能读取同一私聊里自己已经发出的文件。用户发来的 QQ 附件暂时需要粘贴文字。",
    "weixin": "微信可以接收 Bot 生成的文件，用户也可以发照片、Word、Excel、PowerPoint、带文本层的 PDF 和文本材料。",
}
MAX_MATERIAL_CHARS = 40_000
MAX_DELIVERABLE_BYTES = 8 * 1024**2


class ReadMaterials(BaseModel):
    """Answer using the actual contents of authorized files supplied to this Bot."""
    model_config = ConfigDict(extra="forbid")
    use_last_output: bool = Field(default=False, description="Also read the latest file this Bot delivered in this conversation, if the user refers to it.")


class CreateFile(ReadMaterials):
    """Compose and deliver a real downloadable file using the user's request and supplied materials."""
    format: OfficeFormat
    slide_count: int | None = Field(default=None, ge=1, le=120, description="Exact number of slides only when requested.")
    minimum_chars: int = Field(default=0, ge=0, le=20000, description="Requested minimum body length for Word or PDF.")


FILE_TOOLS = {"document.create_file": CreateFile, "document.read_materials": ReadMaterials}


class OfficeFileError(ValueError):
    """A format validation error safe to return to the attachment owner."""


def check_office_archive(path):
    try:
        with ZipFile(path) as archive:
            members = archive.infolist()
            if len(members) > 2048 or sum(m.file_size for m in members) > 48 * 1024**2:
                raise OfficeFileError("Office 文件解压后过大")
            for member in members:
                name = PurePosixPath(member.filename.replace('\\', '/'))
                if name.is_absolute() or '..' in name.parts or member.flag_bits & 1:
                    raise OfficeFileError("Office 文件包含不支持的路径或加密内容")
                if name.name.lower().endswith((".xml", ".rels")):
                    # A target without callbacks validates the XML without building a second tree.
                    parser = DefusedXMLParser(target=object(), forbid_dtd=True, forbid_entities=True, forbid_external=True)
                    with archive.open(member) as stream:
                        while chunk := stream.read(65536):
                            parser.feed(chunk)
                    parser.close()
    except BadZipFile as exc:
        raise OfficeFileError("Office 文件损坏") from exc
    except (DefusedXmlException, ParseError) as exc:
        raise OfficeFileError("Office 文件的 XML 内容不受支持或已损坏") from exc
