import json
import os
import shutil
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from langchain_core.messages import ToolMessage

from deepheart.capabilities.documents.documents import DocumentError, DocumentSearch, capture_documents
from deepheart.entrypoints.channels import LocalChannels
from deepheart.memory.memory import MemoryPrincipal, MemoryStore
from deepheart.runtime.state import relay_thread
from deepheart.runtime.storage.store import ArtifactStore
from deepheart.workflows.engine import RelayEngine
from deepheart.workflows.reflection import observe_relay_result
from deepheart.workflows.worker import CodingWorker
from test_assistance import _Scripted, call


def _native(monkeypatch):
    bwrap = os.getenv("DEEPHEART_TEST_BWRAP_BIN") or shutil.which("bwrap")
    if (sys.platform != "linux" or os.getuid() == 0 or not bwrap
            or not Path("/usr/bin/rg").is_file() or not Path("/usr/bin/systemctl").is_file()):
        pytest.skip("requires native Linux isolation and ripgrep")
    monkeypatch.setenv("DEEPHEART_BWRAP_BIN", bwrap)


@pytest.mark.skipif(not hasattr(os, "fwalk"), reason="document intake requires Linux file identity checks")
def test_oversized_corpus_rolls_back_source_and_ordinary_attachments(tmp_path):
    state = tmp_path / "state"
    documents = tmp_path / "corpus"
    documents.mkdir()
    ordinary = tmp_path / "notes.txt"
    ordinary.write_text("Ordinary separate input", encoding="utf-8")
    for index in range(65):
        (documents / f"doc-{index}.txt").write_text("Synthetic document", encoding="utf-8")

    channels = LocalChannels(state)
    with pytest.raises(DocumentError, match="64"):
        channels.submit_readonly("Read this selection", [ordinary], task_id="large-corpus", documents=documents)
    assert not channels.queue.list_tasks()
    with sqlite3.connect(state / "relay.sqlite") as conn:
        assert conn.execute("SELECT count(*) FROM artifacts").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM artifact_intake").fetchone()[0] == 0


def test_actual_ripgrep_search_is_scoped_bounded_and_concurrent(tmp_path, monkeypatch):
    _native(monkeypatch)
    state = tmp_path / "private-state"
    project_a = tmp_path / "project-a"
    project_b = tmp_path / "project-b"
    project_a.mkdir()
    project_b.mkdir()
    (project_a / "manual.txt").write_bytes(b"Ordinary synthetic baseline line.\n" * 340_000
                                            + b"Local keyword first.\nLocal keyword second.\n")
    (project_b / "other.txt").write_text("Local keyword project-B-only", encoding="utf-8")
    (project_a / ".hidden.txt").write_text("Local keyword hidden", encoding="utf-8")
    store = ArtifactStore(state / "relay.sqlite")
    manifest_a = capture_documents(store, "task-a", project_a, state_dir=state)
    manifest_b = capture_documents(store, "task-b", project_b, state_dir=state)
    with pytest.raises(KeyError):
        DocumentSearch(store, "task-a", manifest_b, state_dir=state)
    search_a = DocumentSearch(store, "task-a", manifest_a, state_dir=state)
    with pytest.raises(DocumentError, match="outside"):
        search_a.search("Local keyword", file="../project-b/other.txt")
    with ThreadPoolExecutor(2) as pool:
        read_a = pool.submit(search_a.search, "LOCAL KEYWORD", limit=1)
        read_b = pool.submit(DocumentSearch(store, "task-b", manifest_b, state_dir=state).search, "Local keyword")
        hits_a, hits_b = read_a.result(timeout=20), read_b.result(timeout=20)
    assert hits_a["truncated"] is True
    assert len(hits_a["hits"]) == 1
    row = hits_a["hits"][0]
    assert (row["file"], row["line"], row["text"]) == ("manual.txt", 340_001, "Local keyword first.")
    assert hits_b["hits"][0]["file"] == "other.txt"
    (project_a / "linked.txt").symlink_to(project_b / "other.txt")
    with pytest.raises(DocumentError, match="snapshot ordinary document"):
        capture_documents(store, "symlink-attempt", project_a, state_dir=state)


def _pdf_fixture() -> bytes:
    """Two pages with plain text and a standard built-in PDF font."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 6 0 R >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 7 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for label in (b"First page fixture", b"Second page proof is searchable"):
        stream = b"BT /F1 12 Tf 72 700 Td (" + label + b") Tj ET\n"
        objects.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"endstream")
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, value in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += f"{index} 0 obj\n".encode() + value + b"\nendobj\n"
    xref = len(pdf)
    pdf += f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode()
    for offset in offsets[1:]:
        pdf += f"{offset:010d} 00000 n \n".encode()
    pdf += f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(pdf)


def _pdf_tool(monkeypatch):
    poppler = os.getenv("DEEPHEART_TEST_PDFTOTEXT_BIN") or shutil.which("pdftotext")
    if poppler is None:
        pytest.skip("requires Poppler pdftotext")
    monkeypatch.setenv("DEEPHEART_PDFTOTEXT_BIN", poppler)
    libraries = os.getenv("DEEPHEART_TEST_POPPLER_LIBDIR")
    if libraries:
        monkeypatch.setenv("DEEPHEART_POPPLER_LIBDIR", libraries)
    return poppler


def test_actual_poppler_pdf_results_name_the_physical_page(tmp_path, monkeypatch):
    _native(monkeypatch)
    _pdf_tool(monkeypatch)
    pdf = tmp_path / "handbook.pdf"
    pdf.write_bytes(_pdf_fixture())
    state = tmp_path / "state"
    store = ArtifactStore(state / "relay.sqlite")
    manifest = capture_documents(store, "pdf", pdf, state_dir=state)
    row = DocumentSearch(store, "pdf", manifest, state_dir=state).search("page proof")["hits"][0]
    assert (row["file"], row["page"], row["line"], row["text"]) == (
        "handbook.pdf", 2, 1, "Second page proof is searchable",
    )


class _SearchModel(_Scripted):
    expected_text: str = "ledger-marker and original synthetic line"
    def bind_tools(self, tools, **kwargs):
        assert "search_documents" in {adapted.name for adapted in tools}
        return super().bind_tools(tools, **kwargs)

    def _generate(self, messages, *args, **kwargs):
        if self.i:
            tool_message = next(item for item in messages if isinstance(item, ToolMessage) and item.name == "search_documents")
            answer = json.loads(tool_message.content)
            hit = answer["hits"][0]
            assert hit["text"] == self.expected_text
            location = f"{hit['file']}:{hit['page']}:{hit['line']}" if "page" in hit else f"{hit['file']}:{hit['line']}"
            self.responses[1] = call("finish_task", "deliver", summary=location,
                                     artifact_ids=[answer["evidence_id"]])
        return super()._generate(messages, *args, **kwargs)


def _reader():
    search = call("search_documents", "lookup", query="ledger-marker", limit=1)
    return _SearchModel(responses=[search, search])


def test_normal_assistance_recovers_the_snapshot_and_records_statistics_without_document_text(tmp_path, monkeypatch):
    _native(monkeypatch)
    root = tmp_path / "docs"
    root.mkdir()
    source = root / "guide.md"
    source.write_text("ordinary line\nledger-marker and original synthetic line\n", encoding="utf-8")
    opener = _Scripted(responses=[
        call("spawn_bot", "spawn", bot_id="aux-docs", duty="Read approved docs", instructions="Cite authorized evidence"),
        call("handoff_bot", "handoff", to_bot_id="aux-docs", goal="Find the approved line", summary="handoff", artifact_ids=[]),
    ])
    state = tmp_path / "state"
    engine = RelayEngine(state, assistant_model_factory=lambda: opener)
    paused = engine.start_assistance("Find the reference", documents=root, task_id="retained-docs", hops=1)
    assert paused["status"] == "paused"
    assert len(engine.runtime_task("retained-docs").artifact_ids) >= 2
    source.unlink()
    result = RelayEngine(state, assistant_model_factory=_reader).resume("retained-docs")
    assert result["status"] == "succeeded"
    assert result["summary"] == "guide.md:2"
    evidence = ArtifactStore(state / "relay.sqlite").read("retained-docs", result["trace"][-1]["artifact_ids"][0])
    assert json.loads(evidence.content)["hits"][0]["file"] == "guide.md"
    samples = observe_relay_result(state, result, strict=True)
    assert samples and any(sample.role == "aux-docs" for sample in samples)
    memory = MemoryStore(state / "memory.sqlite")
    actor = MemoryPrincipal("retained-docs", "aux-docs", result["space_id"])
    assert memory.recent(actor) and not memory.search(actor, "ledger-marker")


def test_queue_uses_same_task_owned_manifest_after_submitter_source_changes(tmp_path, monkeypatch):
    _native(monkeypatch)
    state = tmp_path / "state"
    source = tmp_path / "guide.md"
    source.write_text("ordinary line\nledger-marker and original synthetic line\n", encoding="utf-8")
    channels = LocalChannels(state)
    task = channels.submit_readonly("Find the reference", documents=source, task_id="queued-docs")
    assert task.payload["document_manifest_id"]
    source.unlink()

    def no_code():
        pytest.fail("Read-only tasks do not load the coding runner")

    worker = CodingWorker(state, "docs-worker", no_code, _reader, pool="light")
    assert worker.run_once().status == "completed"
    assert RelayEngine(state).status(relay_thread(task.task_id))["summary"] == "guide.md:2"


def test_pdf_queue_defers_parsing_and_reuses_the_worker_receipt(tmp_path, monkeypatch):
    _native(monkeypatch)
    poppler = _pdf_tool(monkeypatch)
    state = tmp_path / "state"
    source = tmp_path / "handbook.pdf"
    source.write_bytes(_pdf_fixture())
    channels = LocalChannels(state)
    broken = str(tmp_path / "unavailable-pdftotext")
    monkeypatch.setenv("DEEPHEART_PDFTOTEXT_BIN", broken)
    task = channels.submit_readonly("Find verified PDF evidence", documents=source, task_id="queued-pdf")
    assert task.status == "queued"
    source.write_bytes(b"This later file change cannot affect the captured PDF.")
    monkeypatch.setenv("DEEPHEART_PDFTOTEXT_BIN", poppler)

    def model():
        search = call("search_documents", "lookup", query="page proof", limit=1)
        return _SearchModel(responses=[search, search], expected_text="Second page proof is searchable")

    worker = CodingWorker(state, "pdf-worker", lambda: None, model, pool="light")
    assert worker.run_once().status == "completed"
    thread = relay_thread(task.task_id)
    assert RelayEngine(state).status(thread)["summary"] == "handbook.pdf:2:1"
    monkeypatch.setenv("DEEPHEART_PDFTOTEXT_BIN", broken)
    store = ArtifactStore(state / "relay.sqlite")
    saved = DocumentSearch(store, thread, task.payload["document_manifest_id"], state_dir=state)
    assert saved.search("Second page")['hits'][0]['page'] == 2

    def not_called():
        pytest.fail("An invalid PDF must fail before starting a model")

    monkeypatch.setenv("DEEPHEART_PDFTOTEXT_BIN", poppler)
    invalid = channels.submit_readonly("Invalid PDF fixture", documents=source, task_id="broken-pdf")
    next_worker = CodingWorker(state, "failure-worker", lambda: None, not_called, pool="light")
    failed = next_worker.run_once()
    assert failed.task_id == invalid.task_id and failed.status == "failed"
    assert "Poppler could not extract" in RelayEngine(state).status(relay_thread(invalid.task_id))["summary"]


def test_extract_pdf_rejects_unexpected_extra_files_and_non_regular_output(tmp_path):
    from types import SimpleNamespace

    from deepheart.capabilities.documents.documents import _extract_pdf

    class ExtraOutputSandbox:
        def run(self, _command, output, **_kwargs):
            (output / "document.txt").write_bytes(b"ok")
            (output / "extra.txt").write_bytes(b"unexpected")
            return SimpleNamespace(returncode=0, output="")

    with pytest.raises(DocumentError, match="unexpected output"):
        _extract_pdf(ExtraOutputSandbox(), b"%PDF-1.4\n", "report.pdf")

    class NonRegularOutputSandbox:
        def run(self, _command, output, **_kwargs):
            (output / "document.txt").mkdir()
            return SimpleNamespace(returncode=0, output="")

    with pytest.raises(DocumentError, match="Poppler could not extract|unexpected|document"):
        _extract_pdf(NonRegularOutputSandbox(), b"%PDF-1.4\n", "report.pdf")
