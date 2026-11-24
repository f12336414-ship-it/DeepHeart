import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from deepheart.capabilities.browser import attended, attended_runtime
from deepheart.capabilities.browser.attended_runtime import AttendedRuntime
from deepheart.runtime.state import task_lock
from deepheart.workflows.runtime_gc import collect_runtime


def test_gc_recovers_only_expired_owned_and_closed_attended_directories(tmp_path):
    state = (tmp_path / "state").resolve()
    with attended_runtime.attended_runtime(state, 10) as expired:
        expired.write_lease(10, "closed")
    with attended_runtime.attended_runtime(state, 20) as unexpired:
        pass
    with attended_runtime.attended_runtime(state, 10) as unknown:
        unknown.write_lease(10, "launching")
    with attended_runtime.attended_runtime(state, 10) as malformed:
        malformed.marker.write_text('{"kind": "deepheart-attended-browser/v1"}', encoding="ascii")
    legacy = state / "attended-browser-legacyxyz"
    legacy.mkdir()
    unmarked = state / ("attended-browser-" + "0" * 32)
    unmarked.mkdir()
    with attended_runtime.attended_runtime(state, 10) as active:
        assert collect_runtime(state, now=15).attended_browser_dirs_removed == 1
        assert active.directory.is_dir()
    assert not expired.directory.exists() and not expired.marker.exists()
    assert all(path.is_dir() for path in (unexpired.directory, unknown.directory, malformed.directory, legacy, unmarked))


@pytest.mark.skipif(sys.platform != "linux", reason="Linux file locks retain their path on release")
def test_repeated_attended_gc_does_not_leave_per_session_lock_files(tmp_path):
    state = (tmp_path / "state").resolve()
    with task_lock(state, "unrelated-existing-task"):
        pass
    existing_task_locks = set((state / "locks").iterdir())
    for _ in range(3):
        for _ in range(12):
            with attended_runtime.attended_runtime(state, 5) as runtime:
                runtime.write_lease(5, "closed")
        assert attended_runtime.collect_attended_runtime(state, now=10) == 12
        assert set((state / "locks").iterdir()) == existing_task_locks
        assert {entry.name for entry in (state / "attended-browser-leases").iterdir()} <= {"registry.lock"}


def test_concurrent_attended_creators_and_guarded_reads_survive_gc(tmp_path):
    state = (tmp_path / "state").resolve()
    created = Barrier(3, timeout=5)
    release = Barrier(3, timeout=5)

    def create():
        with attended_runtime.attended_runtime(state, 5) as runtime:
            created.wait()
            release.wait()
            runtime.write_lease(5, "closed")
            return runtime

    with ThreadPoolExecutor(max_workers=2) as pool:
        windows = [pool.submit(create) for _ in range(2)]
        created.wait()
        assert attended_runtime.collect_attended_runtime(state, now=10) == 0
        release.wait()
        first, second = (item.result(timeout=5) for item in windows)
    assert first.directory != second.directory
    with first.guard("process"):
        assert attended_runtime.collect_attended_runtime(state, now=10) == 1
        assert first.directory.exists() and first.metadata.exists()
        assert not second.directory.exists() and not second.metadata.exists()
    assert attended_runtime.collect_attended_runtime(state, now=10) == 1
    with pytest.raises((OSError, ValueError)):
        with first.guard("controller"):
            pytest.fail("a stale scan must not recreate deleted metadata")
    assert not first.metadata.exists()


def test_flat_v1_lease_does_not_use_v2_locks(tmp_path):
    state = (tmp_path / "state").resolve()
    identifier = "e" * 32
    base = state / "attended-browser-leases"
    with task_lock(state, f"attended-browser-process:{identifier}") as old_process:
        base.mkdir(mode=0o700)
        old_marker = base / f"{identifier}.json"
        old_marker.write_text(
            '{"kind": "deepheart-attended-browser/v1", "id": "%s", "phase": "closed", "expires_at": 5}' % identifier,
            encoding="ascii",
        )
        old_directory = state / f"attended-browser-{identifier}"
        old_directory.mkdir(mode=0o700)
        assert attended_runtime.collect_attended_runtime(state, now=10) == 0
        assert old_marker.exists() and old_directory.exists() and Path(old_process.lock_file).exists()


def test_gc_does_not_follow_linked_runtime_roots(tmp_path):
    state = (tmp_path / "state").resolve()
    with attended_runtime.attended_runtime(state, 10) as runtime:
        runtime.directory.rmdir()
        external = tmp_path / "unrelated"
        external.mkdir()
        keep = external / "fixture.txt"
        keep.write_text("external fixture", encoding="ascii")
        try:
            runtime.directory.symlink_to(external, target_is_directory=True)
        except OSError:
            pytest.skip("host does not allow test symlinks")
    assert collect_runtime(state, now=15).attended_browser_dirs_removed == 0
    assert keep.read_text(encoding="ascii") == "external fixture"
    assert runtime.marker.exists() and runtime.directory.is_symlink()


def test_failed_partial_removal_preserves_lease_for_the_next_gc(tmp_path, monkeypatch):
    state = (tmp_path / "state").resolve()
    with attended_runtime.attended_runtime(state, 10) as runtime:
        runtime.write_lease(10, "closed")
        partial = runtime.directory / "already removed"
        partial.touch()
        remaining = runtime.directory / "still present"
        remaining.touch()
    rmtree = attended_runtime.shutil.rmtree

    def fail_once(path, *args, **kwargs):
        if path == runtime.directory:
            partial.unlink()
            raise PermissionError("simulated filesystem lock")
        return rmtree(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(attended_runtime.shutil, "rmtree", fail_once)
        assert collect_runtime(state, now=15).attended_browser_dirs_removed == 0
    assert not partial.exists() and remaining.exists() and runtime.marker.exists()
    assert collect_runtime(state, now=15).attended_browser_dirs_removed == 1
    assert not runtime.directory.exists() and not runtime.marker.exists()


def test_launch_failure_releases_owned_empty_storage(tmp_path, monkeypatch):
    state = (tmp_path / "state").resolve()

    def fail(*args, **kwargs):
        raise OSError("failed to launch test process")

    monkeypatch.setattr(subprocess, "Popen", fail)
    with pytest.raises(OSError, match="failed to launch test process"):
        with attended._launch_browser(state, Path(sys.executable), "test-only", 10, pytest.fail):
            pytest.fail("the simulated browser should not open")
    assert not list(state.glob("attended-browser-*" + "[0-9a-f]"))
    assert not list((state / "attended-browser-leases").glob("*/lease.json"))


def test_failed_initial_lease_does_not_leave_the_empty_runtime(tmp_path, monkeypatch):
    state = (tmp_path / "state").resolve()

    def fail(*args):
        raise OSError("failed to write lease")

    monkeypatch.setattr(AttendedRuntime, "write_lease", fail)
    with pytest.raises(OSError, match="failed to write lease"):
        with attended_runtime.attended_runtime(state, 10):
            pytest.fail("a lease is required before launch")
    assert not list(state.glob("attended-browser-*" + "[0-9a-f]"))


def test_browser_executable_failure_is_reported_and_collected(tmp_path, monkeypatch):
    state = (tmp_path / "state").resolve()
    supervisor_command = attended_runtime.browser_supervisor_command
    monkeypatch.setattr(attended_runtime, "browser_supervisor_command", lambda runtime, _, **options: supervisor_command(
        runtime, [str(tmp_path / "missing-browser")], **options,
    ))
    with attended._launch_browser(state, Path(sys.executable), "synthetic", 10, pytest.fail) as (process, config):
        root = config.parent.parent
        assert process.wait(timeout=10) != 0
    assert not root.exists()
    assert not list((state / "attended-browser-leases").glob("*/lease.json"))


def test_lost_supervisor_leaves_unproved_browser_runtime_pending(tmp_path, monkeypatch):
    state = (tmp_path / "state").resolve()
    pending = []
    monkeypatch.setattr(attended_runtime, "browser_supervisor_command", lambda *args, **kwargs: [
        sys.executable, "-c", "import os; os._exit(81)",
    ])

    def prepare(runtime):
        config = runtime.directory / "launch.json"
        (runtime.directory / "profile").mkdir()
        return [sys.executable], config

    launch = attended_runtime.launch_browser_process(state, 10, pending.append, prepare, stop_with_controller=True)
    with launch as (process, config):
        assert process.wait(timeout=10) == 81
        root = config.parent
    assert pending == [root] and (root / "profile").is_dir()
    identifier = root.name.removeprefix("attended-browser-")
    assert AttendedRuntime(state, identifier).lease()["phase"] == "launching"
    assert collect_runtime(state, now=11).attended_browser_dirs_removed == 0
    assert (root / "profile").is_dir()


@pytest.mark.skipif(sys.platform != "linux", reason="SIGTERM may be ignored on Linux")
def test_explicit_controller_stop_is_bounded_when_browser_ignores_sigterm(tmp_path, monkeypatch):
    state = (tmp_path / "state").resolve()
    fixture = """
import signal
import sys
import time
from pathlib import Path

signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path(sys.argv[1]).touch()
time.sleep(12)
"""
    supervisor_command = attended_runtime.browser_supervisor_command
    monkeypatch.setattr(attended_runtime, "browser_supervisor_command", lambda runtime, _, **options: supervisor_command(
        runtime, [sys.executable, "-c", fixture, str(runtime.directory / "ready")], **options,
    ))
    with attended._launch_browser(state, Path(sys.executable), "synthetic", 10, pytest.fail) as (process, config):
        root = config.parent.parent
        deadline = time.monotonic() + 8
        while not (root / "ready").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (root / "ready").exists()
        closing = time.monotonic()
    assert time.monotonic() - closing < 8
    assert process.poll() is not None and not root.exists()


@pytest.mark.skipif(sys.platform not in {"linux", "win32"}, reason="kernel browser subtree supervision")
def test_hard_controller_exit_keeps_orphaned_browser_child_and_collects_after_it_exits(tmp_path):
    state = (tmp_path / "state").resolve()
    release = tmp_path / "release"
    browser = tmp_path / "browser_fixture.py"
    browser.write_text("""
import os
import subprocess
import sys
from pathlib import Path

if len(sys.argv) == 4:
    root, release = map(Path, sys.argv[1:3])
    (root / 'child-ready').touch()
    # Bounded even if a failed test forgets to release the fixture.
    import time
    deadline = time.monotonic() + 25
    while not release.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
else:
    subprocess.Popen([sys.executable, __file__, *sys.argv[1:], 'child'], start_new_session=os.name == 'posix')
    os._exit(0)
""", encoding="utf-8")
    controller = """
import os
import sys
import time
from pathlib import Path
from deepheart.capabilities.browser import attended, attended_runtime
from deepheart.capabilities.browser.attended_runtime import browser_supervisor_command

state, browser, release = map(Path, sys.argv[1:])
attended_runtime.browser_supervisor_command = lambda runtime, _, **options: browser_supervisor_command(
    runtime, [sys.executable, str(browser), str(runtime.directory), str(release)], **options,
)
with attended._launch_browser(state, Path(sys.executable), 'synthetic', 10, lambda _: None) as (_, config):
    root = config.parent.parent
    print(root, flush=True)
    deadline = time.monotonic() + 15
    while not (root / 'child-ready').exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    os._exit(71 if (root / 'child-ready').exists() else 72)
"""
    try:
        exited = subprocess.run([sys.executable, "-c", controller, str(state), str(browser), str(release)],
                                capture_output=True, text=True, timeout=22)
        assert exited.returncode == 71, exited.stderr
        root = Path(exited.stdout.strip())
        identifier = root.name.removeprefix("attended-browser-")
        runtime = AttendedRuntime(state, identifier)
        assert runtime.lease()["phase"] == "launching"
        assert collect_runtime(state, now=11).attended_browser_dirs_removed == 0
        assert (root / "child-ready").exists()
    finally:
        release.touch()

    deadline = time.monotonic() + 10
    while runtime.lease()["phase"] != "closed" and time.monotonic() < deadline:
        time.sleep(0.05)
    assert runtime.lease()["phase"] == "closed"
    assert collect_runtime(state, now=9).attended_browser_dirs_removed == 0
    assert collect_runtime(state, now=11).attended_browser_dirs_removed == 1
    assert not root.exists() and not runtime.marker.exists()


def test_supervise_writes_closed_lease_even_when_launch_wait_errors(tmp_path, monkeypatch):
    from contextlib import nullcontext

    from deepheart.capabilities.browser.attended_runtime import _supervise, attended_runtime

    state = tmp_path / "state"
    expires = time.time() + 60
    with attended_runtime(state, expires) as runtime:
        runtime.write_lease(expires, "launching")
        monkeypatch.setattr("deepheart.capabilities.browser.attended_runtime._single_process_job", lambda: nullcontext(), raising=False)
        with pytest.raises(OSError):
            _supervise(runtime, [str(tmp_path / "missing-browser-exe")])
        assert runtime.lease()["phase"] == "closed"
