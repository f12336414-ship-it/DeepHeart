import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from threading import Event, Timer

import pytest

from fastbot.capabilities.documents import document_view, document_viewer
from fastbot.entrypoints.channels import LocalChannels
from fastbot.capabilities.browser.desktop_view import DesktopDisplay
from fastbot.workflows.engine import task_lock
from fastbot.runtime.storage.runtime_stores import SQLiteRuntimeStores
from fastbot.runtime.storage.runtime_gc import collect_runtime
from fastbot.runtime.sandbox import LinuxSandbox
from fastbot.scheduling.worker import relay_thread
from test_documents import _pdf_fixture


def _queued_pdf(tmp_path, *, name="ordinary-pdf"):
    source = tmp_path / f"{name}.pdf"
    source.write_bytes(_pdf_fixture())
    state = tmp_path / "state"
    job = LocalChannels(state).submit_readonly("Inspect the local fixture", [source], task_id=name)
    return state, job.payload["snapshot_ids"][0], source


def test_only_same_task_approved_pdf_survives_source_replacement(tmp_path):
    state, identifier, source = _queued_pdf(tmp_path)
    store = SQLiteRuntimeStores(state)
    source.unlink()
    assert document_view._approved_pdf(state, "ordinary-pdf", identifier, store).content == _pdf_fixture()
    with pytest.raises(PermissionError, match="outside this task"):
        document_view._approved_pdf(state, "another-task", identifier, store)
    hidden_id = store.artifacts().put(relay_thread("ordinary-pdf"), "unapproved.pdf", _pdf_fixture())
    with pytest.raises(PermissionError, match="approved"):
        document_view._approved_pdf(state, "ordinary-pdf", hidden_id, store)
    unsupported = tmp_path / "misleading.pdf"
    unsupported.write_text("This is no PDF", encoding="utf-8")
    bad = LocalChannels(state).submit_readonly("Check the format", [unsupported], task_id="invalid")
    with pytest.raises(ValueError, match="not a PDF"):
        document_view._approved_pdf(state, "invalid", bad.payload["snapshot_ids"][0], store)


def test_abrupt_view_exit_reclaims_only_expired_abandoned_storage(tmp_path):
    state, _, source = _queued_pdf(tmp_path)
    expires_at = time.time() + 30
    crashed = subprocess.run([sys.executable, "-c", """
import os
import sys
from pathlib import Path
from fastbot.capabilities.documents.document_view import _view_storage
with _view_storage(Path(sys.argv[1]), 'ordinary-pdf', float(sys.argv[3])) as view:
    (view / 'source.pdf').write_bytes(Path(sys.argv[2]).read_bytes())
    (view / 'page-1.png').write_bytes(b'Synthetic rendered page')
    print(view, flush=True)
    os._exit(71)
""", str(state), str(source), str(expires_at)], capture_output=True, text=True, timeout=20, check=False)
    assert crashed.returncode == 71, crashed.stderr
    abandoned = Path(crashed.stdout.strip())
    assert (abandoned / "source.pdf").read_bytes() == _pdf_fixture()
    unrelated = state / "document-views" / ("a" * 32)
    unrelated.mkdir(mode=0o700)
    (unrelated / "notes.txt").write_text("Unrelated fixture", encoding="utf-8")
    assert collect_runtime(state, now=expires_at - 1).document_views_removed == 0
    with document_view._view_storage(state, "ordinary-pdf", expires_at) as live:
        (live / "source.pdf").write_bytes(_pdf_fixture())
        assert collect_runtime(state, now=expires_at + 1).document_views_removed == 1
        assert not abandoned.exists() and (live / "source.pdf").is_file()
    assert not live.exists() and (unrelated / "notes.txt").is_file()


@pytest.mark.skipif(os.name != "posix", reason="directory flock is POSIX-specific")
def test_repeated_pdf_views_leave_no_per_view_locks(tmp_path):
    state, _, _ = _queued_pdf(tmp_path)
    with task_lock(state, "existing-task-lock"):
        pass
    before = set((state / "locks").iterdir())
    for _ in range(32):
        with document_view._view_storage(state, "ordinary-pdf", 5) as directory:
            assert directory.name.startswith("view-")
            (directory / "page-1.png").touch()
    assert document_view.collect_document_views(state, now=10) == 0
    assert not list((state / "document-views").iterdir())
    assert set((state / "locks").iterdir()) == before


def test_pdf_gc_keeps_two_active_views_and_can_recover_a_legacy_view(tmp_path):
    state, _, _ = _queued_pdf(tmp_path)
    base = state / "document-views"
    base.mkdir(mode=0o700)
    legacy = base / ("c" * 32)
    with task_lock(state, f"document-view:{legacy.name}"):
        legacy.mkdir(mode=0o700)
        (legacy / "lease.json").write_text(json.dumps({
            "kind": "fastbot-local-pdf-view/v1", "task": hashlib.sha256(b"ordinary-pdf").hexdigest(), "expires_at": 5,
        }), encoding="ascii")
        (legacy / "page-1.png").touch()
        with document_view._view_storage(state, "ordinary-pdf", 5) as first:
            with document_view._view_storage(state, "ordinary-pdf", 5) as second:
                assert first != second
                assert document_view.collect_document_views(state, now=10) == 0
                assert {first, second, legacy} <= set(base.iterdir())
            assert not second.exists() and first.exists() and legacy.exists()
        assert not first.exists()
    assert document_view.collect_document_views(state, now=10) == 1
    assert not legacy.exists()


@pytest.mark.skipif(os.name != "posix", reason="directory flock is POSIX-specific")
def test_pdf_directory_lock_rejects_a_replaced_path(tmp_path, monkeypatch):
    import fcntl

    base = tmp_path.resolve()
    directory = base / "view"
    directory.mkdir(mode=0o700)
    flock = fcntl.flock

    def replace_before_lock(descriptor, flags):
        directory.rename(base / "original")
        directory.mkdir(mode=0o700)
        flock(descriptor, flags)

    monkeypatch.setattr(fcntl, "flock", replace_before_lock)
    with pytest.raises(ValueError, match="changed while acquiring"):
        with document_view._view_directory_lock(base, directory):
            pytest.fail("the lock belongs to the original inode")
    assert directory.is_dir()


@pytest.mark.skipif(os.name != "posix", reason="directory flock is POSIX-specific")
@pytest.mark.parametrize("change", ["none", "nonempty", "replaced"])
def test_pdf_open_lock_failure_only_removes_the_new_empty_directory(tmp_path, monkeypatch, change):
    state = (tmp_path / "state").resolve()
    error = OSError("synthetic flock failure")

    def fail(base, directory):
        if change == "nonempty":
            (directory / "fixture.pdf").touch()
        elif change == "replaced":
            directory.rename(base / "original")
            directory.mkdir(mode=0o700)
        raise error

    monkeypatch.setattr(document_view, "_view_directory_lock", fail)
    with pytest.raises(OSError) as raised:
        with document_view._view_storage(state, "ordinary-pdf", 5):
            pytest.fail("the view should not start when its lock fails")
    assert raised.value is error
    base = state / "document-views"
    candidates = list(base.glob("view-*"))
    assert len(candidates) == (0 if change == "none" else 1)
    if change == "nonempty":
        assert (candidates[0] / "fixture.pdf").exists()
    elif change == "replaced":
        assert (base / "original").is_dir()


@pytest.mark.skipif(os.name != "posix", reason="directory lease is POSIX-specific")
def test_pdf_partial_cleanup_keeps_the_lease_for_gc_retry(tmp_path, monkeypatch):
    state, _, _ = _queued_pdf(tmp_path)
    rmtree = document_view.shutil.rmtree

    def blocked(path, *args, **kwargs):
        if path == pages:
            (pages / "partial.png").unlink(missing_ok=True)
            raise PermissionError("synthetic removal failure")
        return rmtree(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(document_view.shutil, "rmtree", blocked)
        with pytest.raises(PermissionError, match="synthetic removal failure"):
            with document_view._view_storage(state, "ordinary-pdf", 5) as directory:
                pages = directory / "pages"
                pages.mkdir()
                (pages / "partial.png").touch()
                (pages / "remaining.png").touch()
        assert document_view.collect_document_views(state, now=10) == 0
        assert (directory / "lease.json").exists()
        assert not (pages / "partial.png").exists() and (pages / "remaining.png").exists()
    assert document_view.collect_document_views(state, now=10) == 1
    assert not directory.exists()


def _native_pdf(monkeypatch):
    bwrap = os.getenv("FASTBOT_TEST_BWRAP_BIN") or shutil.which("bwrap")
    converter = os.getenv("FASTBOT_TEST_PDFTOPPM_BIN") or shutil.which("pdftoppm")
    if sys.platform != "linux" or os.getuid() == 0 or not bwrap or not converter or not Path("/usr/bin/systemctl").is_file():
        pytest.skip("requires native Linux sandbox and Poppler pdftoppm")
    monkeypatch.setenv("FASTBOT_BWRAP_BIN", bwrap)
    monkeypatch.setenv("FASTBOT_PDFTOPPM_BIN", converter)
    if libraries := os.getenv("FASTBOT_TEST_POPPLER_LIBDIR"):
        monkeypatch.setenv("FASTBOT_POPPLER_LIBDIR", libraries)
    return LinuxSandbox(bwrap=Path(bwrap))


def test_real_poppler_renders_only_the_selected_page(tmp_path, monkeypatch):
    sandbox = _native_pdf(monkeypatch)
    source, pages = tmp_path / "source", tmp_path / "pages"
    source.mkdir()
    pages.mkdir()
    (source / "source.pdf").write_bytes(_pdf_fixture())
    assert document_view._raster_pages(sandbox, source, pages, 2, 2, 15) == ["page-2.png"]
    assert len(list(pages.iterdir())) == 1


def _native_desktop(monkeypatch):
    sandbox = _native_pdf(monkeypatch)
    if not os.getenv("FASTBOT_QA_PARENT_DISPLAY_SOCKET"):
        pytest.skip("requires the private synthetic parent display")
    for name in ("XEPHYR_BIN", "XKBCOMP_BIN", "XEPHYR_LIBRARY_DIR", "TK_RUNTIME_DIR", "TK_LIBRARY_DIR"):
        if value := os.getenv(f"FASTBOT_TEST_{name}"):
            monkeypatch.setenv(f"FASTBOT_{name}", value)
    monkeypatch.setenv("FASTBOT_PARENT_X11_SOCKET", os.environ["FASTBOT_QA_PARENT_DISPLAY_SOCKET"])
    return sandbox


def test_native_pdf_view_turns_pages_zooms_and_returns_without_other_mounts(tmp_path, monkeypatch):
    sandbox = _native_desktop(monkeypatch)
    source, pages, workspace = (tmp_path / name for name in ("source", "pages", "workspace"))
    for folder in (source, pages, workspace):
        folder.mkdir()
    (source / "source.pdf").write_bytes(_pdf_fixture())
    names = document_view._raster_pages(sandbox, source, pages, 1, 2, 15)
    (pages / "viewer.py").write_bytes(Path(document_viewer.__file__).read_bytes())
    controller = tmp_path / "controller_secret.txt"
    controller.write_text("Synthetic private controller data", encoding="utf-8")
    # Exercise actual Tk widgets within the sandbox, with direct callbacks in
    # the test process. This does not send X11 keyboard or mouse events.
    command = f"""
import os, runpy, sys
from pathlib import Path
assert not Path('/inputs/source.pdf').exists()
assert not Path({str(controller)!r}).exists()
assert len(list(Path('/tmp/.X11-unix').iterdir())) == 1
assert 'WAYLAND_DISPLAY' not in os.environ
if runtime := os.getenv('FASTBOT_TK_PYTHON'):
    sys.path[:0] = [runtime, runtime + '/lib-dynload']
import tkinter as tk
from tkinter import ttk
viewer = runpy.run_path('/inputs/viewer.py')
root = tk.Tk()
viewer['display_pages'](root, Path('/inputs'), 1, {names!r}, 8000)
root.update()
assert root.winfo_ismapped()
toolbar, body = root.winfo_children()
button = {{item['text']: item for item in toolbar.winfo_children() if isinstance(item, ttk.Button)}}
label = next(item for item in toolbar.winfo_children() if isinstance(item, ttk.Label))
canvas = next(item for item in body.winfo_children() if isinstance(item, tk.Canvas))
assert 'Page 1' in label['text']
button['Next page'].invoke()
assert 'Page 2' in label['text']
before = canvas.bbox('all')[2]
button['Zoom in'].invoke()
assert canvas.bbox('all')[2] > before
button['Previous page'].invoke()
assert 'Page 1' in label['text']
button['Return to FastBot'].invoke()
"""
    desktop = DesktopDisplay.from_environment(sandbox)
    with desktop.open("synthetic-pdf", time.time() + 15) as display:
        libraries = os.getenv("FASTBOT_TK_LIBRARY_DIR")
        mounts = replace(display.mounts, tk_runtime=Path(os.getenv("FASTBOT_TK_RUNTIME_DIR", "/usr")),
                         tk_libraries=Path(libraries) if libraries else None)
        result = sandbox.run(["/usr/bin/python3", "-I", "-S", "-c", command], workspace, inputs=pages,
                             display=mounts, timeout=10)
        assert result.returncode == 0 and "fastbot-document-view:returned" in result.output, result.output
    assert display.closed.is_set() and not display.socket.exists()


def test_native_pdf_view_deadline_and_cancel(tmp_path, monkeypatch):
    _native_desktop(monkeypatch)
    state, identifier, _ = _queued_pdf(tmp_path)
    result = document_view.open_view(state, "ordinary-pdf", identifier, first=2, last=2, timeout=6)
    assert result == {"task_id": "ordinary-pdf", "artifact_id": identifier, "first_page": 2, "last_page": 2,
                      "status": "timed_out"}
    cancel = Event()
    timer = Timer(2, cancel.set)
    timer.start()
    try:
        result = document_view.open_view(state, "ordinary-pdf", identifier, timeout=12, cancel=cancel)
        assert result["status"] == "cancelled"
    finally:
        timer.cancel()
        timer.join()
