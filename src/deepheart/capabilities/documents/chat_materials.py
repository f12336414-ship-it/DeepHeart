"""Read documents and photo text supplied by a verified chat participant."""

import os
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from .office_files import MAX_MATERIAL_CHARS, OOXML_SUFFIXES, OfficeFileError, check_office_archive


def read_office_content(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".docx":
        from docx import Document
        from docx.oxml.ns import qn

        check_office_archive(path)
        doc = Document(path)
        text = "\n".join("".join(t.text or "" for t in p.iter(qn("w:t")))
                         for p in doc.element.body.iter(qn("w:p")))
    elif suffix == ".xlsx":
        from .spreadsheets import read_spreadsheet

        text = read_spreadsheet(path)
    elif suffix == ".pptx":
        from .slides import read_slides

        text = read_slides(path)
    else:
        raise OfficeFileError("不支持这个 Office 文件格式")
    if len(text) > MAX_MATERIAL_CHARS:
        raise OfficeFileError("单份材料超过 4 万字")
    return text.strip()


def material_text(path: Path, *, photo=False) -> str:
    from .documents import _extract_office, _extract_pdf, _read_file, _sandbox

    suffix = path.suffix.lower()
    if not photo and suffix in OOXML_SUFFIXES:
        if sys.platform == "linux":
            return _extract_office(_sandbox(), path.read_bytes(), path.name).decode("utf-8")
        return read_office_content(path)
    elif not photo and suffix == ".txt":
        text = path.read_text(encoding="utf-8-sig")
    else:
        sandbox = _sandbox()
        if not photo and suffix == ".pdf":
            text = _extract_pdf(sandbox, path.read_bytes(), path.name)[0].decode("utf-8")
        elif photo or suffix == ".doc":
            with TemporaryDirectory(prefix="deepheart-material-") as work:
                scratch = Path(work)
                if photo:
                    # Only the language models are mounted with the input, never the controller's home.
                    data = Path(os.getenv("TESSDATA_PREFIX", "/usr/share/tesseract-ocr/5/tessdata"))
                    for lang in ("chi_sim", "eng"):
                        shutil.copyfile(data / f"{lang}.traineddata", scratch / f"{lang}.traineddata")
                    command = ["/usr/bin/tesseract", "/inputs/source", "/workspace/read", "-l", "chi_sim+eng",
                               "--tessdata-dir", "/inputs"]
                else:
                    shutil.copyfile("/usr/share/antiword/UTF-8.txt", scratch / "UTF-8.txt")
                    command = ["/usr/bin/env", "ANTIWORDHOME=/inputs", "/usr/bin/antiword", "-m", "UTF-8.txt", "/inputs/source"]
                shutil.copyfile(path, scratch / "source")
                with TemporaryDirectory(prefix="deepheart-extracted-") as output:
                    output_limit = MAX_MATERIAL_CHARS * 4
                    command = ["/usr/bin/prlimit", f"--fsize={output_limit}:{output_limit}", "--", *command]
                    result = sandbox.run(command, Path(output), inputs=scratch, writable=photo, timeout=45)
                    if result.returncode:
                        raise ValueError("未识别出可用文字")
                    if photo:
                        fd = os.open(output, os.O_RDONLY | os.O_DIRECTORY)
                        try:
                            text = _read_file(fd, "read.txt", output_limit).decode("utf-8")
                        finally:
                            os.close(fd)
                    else:
                        text = result.output
        else:
            raise ValueError("不支持这个文件格式")
    if len(text) > MAX_MATERIAL_CHARS:
        raise ValueError("单份材料超过 4 万字")
    return text.strip()
