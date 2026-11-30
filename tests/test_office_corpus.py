import os
from pathlib import Path
from zipfile import ZipFile

from docx import Document
from openpyxl import Workbook
from pptx import Presentation
from pptx.util import Inches
import pytest

from deepheart.capabilities.documents.documents import DocumentError, DocumentSearch, capture_documents
from deepheart.capabilities.documents.chat_materials import material_text
from deepheart.runtime.storage.store import ArtifactStore
from test_documents import _native


def test_authorized_office_corpus_reads_originals_in_sandbox(tmp_path, monkeypatch):
    _native(monkeypatch)
    state, corpus = tmp_path / "state", tmp_path / "docs"
    corpus.mkdir()
    word = Document()
    word.add_paragraph("协作资料：预算核对")
    word.save(corpus / "说明.docx")
    book = Workbook()
    book.active.append(["协作资料", 38])
    book.save(corpus / "排班.XLSX")
    slides = Presentation()
    slide = slides.slides.add_slide(slides.slide_layouts[6])
    slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(2)).text = "协作资料：验收流程"
    slides.save(corpus / "培训.pptx")
    hidden = tmp_path / "hidden.docx"
    word.save(hidden)
    store = ArtifactStore(state / "relay.sqlite")
    manifest = capture_documents(store, "mine", corpus, state_dir=state)
    search = DocumentSearch(store, "mine", manifest, state_dir=state)
    for item in search.describe_corpus():
        raw = store.read("mine", item["artifact_id"])
        assert raw.filename == "document" + Path(item["file"]).suffix.lower()
        assert raw.content == (corpus / item["file"]).read_bytes()
    (corpus / "说明.docx").write_bytes(b"changed after capture")
    hits = search.search("协作资料")["hits"]
    assert len(hits) == 3
    texts = {hit["file"]: hit["text"] for hit in hits}
    assert "38" in texts["排班.XLSX"] and "预算核对" in texts["说明.docx"] and "验收流程" in texts["培训.pptx"]
    with pytest.raises(KeyError):
        DocumentSearch(store, "another-task", manifest, state_dir=state)
    with pytest.raises(DocumentError):
        search.search("协作资料", file="hidden.docx")
    (corpus / "shortcut.docx").symlink_to(hidden)
    with pytest.raises(DocumentError):
        capture_documents(store, "symlink", corpus, state_dir=state)


@pytest.mark.skipif(not hasattr(os, "fwalk"), reason="intake checks Linux file identity")
def test_malformed_office_snapshot_never_becomes_a_prepared_corpus(tmp_path, monkeypatch):
    _native(monkeypatch)
    state = tmp_path / "state"
    path = tmp_path / "损坏.xlsx"
    path.write_text("arbitrary text masquerading as a workbook", encoding="utf-8")
    store = ArtifactStore(state / "relay.sqlite")
    manifest = capture_documents(store, "broken", path, state_dir=state)
    search = DocumentSearch(store, "broken", manifest, state_dir=state)
    with pytest.raises(DocumentError, match="损坏.xlsx"):
        search.prepare()
    assert not search._load_prepared()


def test_material_reader_validates_xml_inside_office_attachments(tmp_path):
    incoming = tmp_path / "含声明的关系文件.docx"
    with ZipFile(incoming, "w") as archive:
        archive.writestr("_rels/.rels", "<!DOCTYPE Relationships><Relationships/>")
    with pytest.raises(ValueError, match="XML 内容不受支持"):
        material_text(incoming)
