import json
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import PurePosixPath
from threading import Event

import pytest

from deepheart.capabilities.coding.runner import CodeResult, ReviewResult, TestResult as RunTestResult, ToolBlockedError, ToolExecutionError
from deepheart.entrypoints.cli import _run_worker, main
from deepheart.runtime import workspace as workspace_module
from deepheart.runtime.errors import RelayError
from deepheart.runtime.state import task_lock
from deepheart.scheduling.scheduler import TaskConflict, queue_for
from deepheart.workflows.engine import RelayEngine
from deepheart.workflows.worker import CodingWorker, submit_coding_task

from test_workspace import git, repo


class FixtureRunner:
    """Model decisions are fixtures. The test command really runs in the candidate."""

    def __init__(self):
        self.code_sessions = []
        self.reviews = []
        self.test_calls = 0
        self.block_test_once = False
        self.lose_result = False
        self.approve_bad_candidate = False

    def preflight(self):
        pass

    def set_cancel_event(self, cancel_event):
        self.cancel_event = cancel_event

    def code(self, prompt, worktree, inputs=None, session_id=None, *, rules=None, memory=None):
        self.code_sessions.append(session_id)
        if self.lose_result:
            raise ToolExecutionError("lost the code tool result after start")
        if session_id:
            assert "repair the wrong value" in prompt
            assert len(list(inputs.rglob("review-result.json"))) == 1
        else:
            assert not list(inputs.iterdir())
        value = 2 if session_id else 1
        (worktree / "answer.txt").write_bytes(f"{value}\n".encode())
        return CodeResult(summary="Implement the answer", session_id="coder-session")

    def test(self, worktree, test_command, inputs=None):
        self.test_calls += 1
        if self.block_test_once:
            self.block_test_once = False
            raise ToolBlockedError("test runner failed before launch")
        assert not (worktree / ".git").exists()
        result = subprocess.run(test_command, cwd=worktree, check=False, capture_output=True, text=True)
        (worktree / "answer.txt").write_text("changed by the test\n", encoding="utf-8")
        return RunTestResult(returncode=result.returncode, summary=result.stdout)

    def review(self, prompt, worktree, inputs=None, *, rules=None, memory=None):
        value = (worktree / "answer.txt").read_text(encoding="utf-8").strip()
        self.reviews.append(value)
        assert not (worktree / ".git").exists()
        assert "coder-session" not in prompt
        brief = json.loads(prompt.rsplit("\n\n", 1)[1])
        evidence = brief["review_evidence"]
        patch, test_report = (PurePosixPath(evidence[key]).relative_to("/inputs")
                              for key in ("candidate_patch", "test_result"))
        assert patch == PurePosixPath(brief["handoff"]["artifact_ids"][0], "candidate.patch")
        assert test_report == PurePosixPath(brief["handoff"]["artifact_ids"][1], "test-result.json")
        assert f"+{value}" in (inputs / patch).read_text(encoding="utf-8")
        assert json.loads((inputs / test_report).read_text())["exit_code"] == evidence["test_returncode"] == int(value != "2")
        if self.approve_bad_candidate or value == "2":
            return ReviewResult(decision="approve", summary="Looks correct", session_id=None)
        return ReviewResult(decision="reject", summary="Please repair the wrong value", session_id=None)


_TEST = [
    sys.executable,
    "-c",
    "from pathlib import Path; print('check the answer'); raise SystemExit(Path('answer.txt').read_text().strip() != '2')",
]


def test_relay_restarts_with_fresh_reviewer_then_returns_to_coder_session(tmp_path, repo):
    state = tmp_path / "state"
    runner = FixtureRunner()
    first = RelayEngine(state, lambda: runner).start(repo, "Set the answer", _TEST, task_id="relay", hops=1)
    assert first["status"] == "paused"
    assert first["next_role"] == "reviewer"
    assert first["last_test_returncode"] == 1
    assert not runner.reviews
    assert first["approved_patch_id"] is None
    read_only = RelayEngine(state)
    assert read_only.status("relay") == first
    with pytest.raises(RelayError, match="no approved patch"):
        read_only.approved_patch("relay")

    completed = RelayEngine(state, lambda: runner).resume("relay")
    assert completed["status"] == "succeeded"
    assert completed["next_role"] is None
    assert completed["last_test_returncode"] == 0
    assert [hop["role"] for hop in completed["trace"]] == ["coder", "reviewer", "coder", "reviewer"]
    assert [hop["outcome"] for hop in completed["trace"]] == ["candidate", "rejected", "candidate", "approved"]
    assert runner.code_sessions == [None, "coder-session"]
    assert runner.reviews == ["1", "2"]
    assert runner.test_calls == 2
    assert b"+2\n" in read_only.approved_patch("relay")
    assert not (repo / "answer.txt").exists()
    assert read_only.resume("relay") == completed
    with pytest.raises(RelayError, match="already exists"):
        read_only.start(repo, "Duplicate task", _TEST, task_id="relay")


def test_review_approval_cannot_override_failing_tests(tmp_path, repo):
    runner = FixtureRunner()
    runner.approve_bad_candidate = True
    engine = RelayEngine(tmp_path / "state", lambda: runner)
    report = engine.start(repo, "Set the answer", _TEST, max_hops=2)
    assert report["status"] == "failed"
    assert report["trace"][-1]["outcome"] == "tests_failed"
    assert report["approved_patch_id"] is None


def test_resume_reuses_review_receipt_without_evidence_paths(tmp_path, repo):
    task_id = "legacy-review"
    runner = FixtureRunner()
    engine = RelayEngine(tmp_path / "state", lambda: runner)
    first = engine.start(repo, "Check the answer", [sys.executable, "-c", "pass"], task_id=task_id, hops=1)
    assert first["next_role"] == "reviewer"
    with engine._graph() as graph:
        state = graph.get_state({"configurable": {"thread_id": task_id}}).values
    brief = {"user_request": state["user_request"], "handoff": state["baton"]}
    card = engine._registry.get("reviewer", task_id=task_id)
    legacy_prompt = card.system_prompt + "\n\n" + json.dumps(brief, ensure_ascii=False)
    tree = state["candidate"]["tree"]
    report = {"tree": tree, "decision": "approve", "summary": "Recorded by the previous worker"}
    artifact_id = engine._artifacts.put(task_id, "review-result.json", json.dumps(report))
    engine._effects.execute(engine._operation_id(state, "review"), {"tree": tree, "prompt": legacy_prompt},
                            lambda _: {**report, "artifact_id": artifact_id})

    completed = engine.resume(task_id)
    assert completed["status"] == "succeeded"
    assert not runner.reviews
    assert completed["trace"][-1]["summary"] == report["summary"]


def test_unknown_external_result_never_replays_coder(tmp_path, repo):
    runner = FixtureRunner()
    runner.lose_result = True
    state = tmp_path / "state"
    initial = RelayEngine(state, lambda: runner).start(repo, "Set the answer", _TEST, task_id="uncertain")
    assert initial["status"] == "blocked"
    assert "lost the code tool result" in initial["summary"]
    assert RelayEngine(state).status("uncertain")["status"] == "blocked"
    resumed = RelayEngine(state, lambda: runner).resume("uncertain")
    assert resumed["status"] == "blocked"
    assert "unresolved outcome" in resumed["summary"]
    assert runner.code_sessions == [None]
    assert not runner.test_calls


def test_known_prelaunch_failure_can_retry_without_repeating_completed_code(tmp_path, repo):
    runner = FixtureRunner()
    runner.block_test_once = True
    state = tmp_path / "state"
    initial = RelayEngine(state, lambda: runner).start(repo, "Set the answer", _TEST, task_id="blocked")
    assert initial["status"] == "blocked"
    assert "before launch" in initial["summary"]
    resumed = RelayEngine(state, lambda: runner).resume("blocked", hops=1)
    assert resumed["status"] == "paused"
    assert resumed["next_role"] == "reviewer"
    assert runner.code_sessions == [None]
    assert runner.test_calls == 2


def test_cli_approved_patch_is_exported_without_running_tools(tmp_path, repo, capsys):
    from unittest.mock import patch

    from deepheart.runtime.storage.store import ArtifactStore

    state = tmp_path / "state"
    runner = FixtureRunner()
    common = ["--state-dir", str(state)]
    assert main(
        [*common, "start", "--repo", str(repo), "--request", "Set the answer",
         "--task-id", "cli", "--hops", "1", "--test", *_TEST],
        runner_factory=lambda _path: runner,
    ) == 0
    assert json.loads(capsys.readouterr().out)["next_role"] == "reviewer"
    assert main([*common, "resume", "cli"], runner_factory=lambda _path: runner) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "succeeded"
    assert main([*common, "status", "cli"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["status"] == "succeeded"
    artifacts = ArtifactStore(state / "relay.sqlite")
    # This fixture is already expired when the CLI starts collection.
    with patch("deepheart.runtime.storage.store.time") as store_clock:
        store_clock.time.return_value = 0
        orphan = artifacts.put("cli", "unused.txt", "unreferenced bytes")
    assert main([*common, "bot", "gc", "--retention", "0"]) == 0
    assert json.loads(capsys.readouterr().out)["artifacts_removed"] >= 1
    with pytest.raises(KeyError):
        artifacts.read("cli", orphan)
    assert artifacts.read("cli", status["approved_patch_id"]).content
    target = tmp_path / "reviewed.patch"
    assert main([*common, "export", "cli", "--output", str(target)]) == 0
    assert b"+2\n" in target.read_bytes()
    git(repo, "apply", "--check", str(target))
    assert main([*common, "export", "cli", "--output", str(target)]) == 1


def test_finalized_relay_schedules_p3_reflection_and_reflection_failure_cannot_change_delivery(tmp_path, repo, monkeypatch):
    from deepheart.bots.lifecycle.performance import PerformanceStore
    from deepheart.scheduling.scheduler import queue_for
    from deepheart.workflows.worker import CodingWorker

    state = tmp_path / "state"
    runner = FixtureRunner()
    engine = RelayEngine(state, lambda: runner)
    result = engine.start(repo, "Set the answer", _TEST, task_id="source")
    assert result["status"] == "succeeded"
    queue = queue_for(state)
    (reflection,) = queue.list_tasks(status="queued")
    assert reflection.priority == 3 and reflection.pool == "light"
    assert reflection.payload == {"kind": "reflection", "thread": "source"}
    worker = CodingWorker(state, "light-worker", lambda: pytest.fail("Reflection may not launch a tool"), pool="light")

    def failure(*args):
        raise RuntimeError("injected observer failure")

    with monkeypatch.context() as patch:
        patch.setattr(PerformanceStore, "record", failure)
        paused = worker.run_once()
    assert paused.status == "paused"
    assert engine.status("source")["status"] == "succeeded"
    assert b"+2\n" in engine.approved_patch("source")
    queue.resume(reflection.task_id, pause_version=paused.pause_version)
    observed = worker.run_once()
    assert observed.status == "completed"
    assert {sample["role"] for sample in observed.result["samples"]} == {"coder", "reviewer"}


def test_reflection_sweep_closes_crash_after_queue_delivery(tmp_path, repo, monkeypatch):
    from deepheart.workflows import worker as worker_module

    state = tmp_path / "state"
    queue = worker_module.queue_for(state)
    runner = FixtureRunner()
    worker_module.submit_coding_task(state, repo, "Set the answer", _TEST, task_id="source", priority=1, max_hops=6)

    def interrupted(*args, **kwargs):
        raise SystemExit(17)

    with monkeypatch.context() as patch:
        patch.setattr(worker_module, "enqueue_reflection", interrupted)
        with pytest.raises(SystemExit):
            worker_module.CodingWorker(state, "code-worker", lambda: runner).run_once()
    assert queue.get("source").status == "completed"
    assert not queue.list_tasks(status="queued")
    recovery = worker_module.CodingWorker(state, "light-worker", lambda: pytest.fail("No outside tool"), pool="light")
    reflected = recovery.run_once()
    assert reflected.status == "completed"
    assert reflected.payload == {"kind": "reflection", "thread": "queue:source"}
    assert queue.get("source").status == "completed"
    assert recovery.run_once() is None


def test_authorized_p3_replays_once_with_bounded_usage_after_worker_recovery(tmp_path, repo, monkeypatch):
    import hashlib
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from deepheart.runtime.models.model_router import ModelRouter
    from deepheart.bots.lifecycle.optimization import OptimizationStore
    from deepheart.bots.lifecycle.performance import PerformanceSample, PerformanceStore

    state = tmp_path / "state"
    report = RelayEngine(state, FixtureRunner).start(repo, "Set the answer", _TEST, task_id="source")
    assert report["status"] == "succeeded"
    space = report["space_id"]
    history = PerformanceStore(state / "reflection.sqlite")
    cases = [{"task_id": f"history-{i}", "prompt": f"check case {i}", "expected": "correct"} for i in range(3)]
    for case in cases:
        history.record(PerformanceSample(case["task_id"], space, "coder", 1, True, 1, 0, 0, True, None, None, 0))
    corpus = json.dumps(cases).encode()
    optimizer = OptimizationStore(state)
    optimizer.authorize_corpus("coder", space, corpus, digest=hashlib.sha256(corpus).hexdigest(), allowance=720, reviewer="owner")
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"billing": {"daily": "0.001"}, "models": [{
        "id": "qa", "name": "qa", "provider": "fixture", "protocol": "internal", "tier": "fast", "capabilities": [],
        "context_tokens": 100, "max_output_tokens": 20, "input_per_million": "1", "output_per_million": "1",
    }]}), encoding="utf-8")
    monkeypatch.setenv("DEEPHEART_MODEL_ROUTER_CONFIG", str(prices))
    monkeypatch.setenv("DEEPHEART_MODEL_API_KEY", "fixture-key")
    requests = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            request = json.dumps(body)
            requests.append(request)
            text = "correct" if "For each review finding" in request or "check case 0" in request else "incorrect"
            data = json.dumps({"id": "resp_fixture", "object": "response", "created_at": 1, "status": "completed", "model": "qa",
                               "output": [{"id": "msg_fixture", "type": "message", "role": "assistant", "status": "completed",
                                           "content": [{"type": "output_text", "annotations": [], "text": text}]}],
                               "usage": {"input_tokens": 10, "input_tokens_details": {"cached_tokens": 0},
                                         "output_tokens": 2, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 12}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    evaluate = OptimizationStore.evaluate

    def drop_release_before_ack(self, registry, role, space_id, *args, **kwargs):
        result = evaluate(self, registry, role, space_id, *args, **kwargs)
        if role == "coder" and result["phase"] == "canary":
            with self._db.write() as conn:
                conn.execute("UPDATE optimization_trials SET phase = 'draft', replay_receipt = NULL WHERE id = ?", (result["id"],))
            raise RuntimeError("injected loss after durable model receipts")
        return result

    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        monkeypatch.setenv("DEEPHEART_MODEL_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
        try:
            with monkeypatch.context() as patch:
                patch.setattr(OptimizationStore, "evaluate", drop_release_before_ack)
                paused = CodingWorker(state, "first-light", FixtureRunner, pool="light").run_once()
            assert paused.status == "paused" and len(requests) == 6
            queue_for(state).resume(paused.task_id, pause_version=paused.pause_version)
            recovered = CodingWorker(state, "new-light", FixtureRunner, pool="light").run_once()
            assert recovered.status == "completed" and len(requests) == 6
        finally:
            server.shutdown()
            thread.join()
    assert OptimizationStore(state).trial("coder", space)["phase"] == "canary"
    assert ModelRouter.from_environment(state / "models.sqlite").budget.status().day_reserved_or_spent == 72
    assert all("Set the answer" not in request for request in requests)


def test_live_relay_pins_qualified_canary_version_only_in_its_project(tmp_path, repo):
    from deepheart.memory.memory import MemoryStore
    from deepheart.bots.lifecycle.optimization import OptimizationStore, ReplayCase
    from deepheart.bots.lifecycle.performance import PerformanceSample, PerformanceStore

    state = tmp_path / "state"
    engine = RelayEngine(state, FixtureRunner)
    space = MemoryStore.space_for_repo(repo)
    optimizer = OptimizationStore(state)
    draft = optimizer.stage(engine._registry, "coder", space)
    cases = tuple(ReplayCase(f"history-{index}", f"test case {index}", "correct") for index in range(3))
    history = PerformanceStore(state / "reflection.sqlite")
    for case in cases:
        history.record(PerformanceSample(case.task_id, space, "coder", 1, True, 1, 0, 0, True, None, None, 0))
    report = optimizer.evaluate(
        engine._registry, "coder", space, cases, corpus_digest="fixture",
        ask=lambda system, prompt, _: "correct" if "Cite the supporting artifact" in system or prompt.endswith("0") else "incorrect",
    )
    assert report["phase"] == "canary"
    candidate = draft["candidate_version"]
    ids = (f"live-trial-{index}" for index in range(300))
    task = next(task for task in ids if optimizer.assign("coder", space, task, default=1) == candidate)
    assert optimizer.assign("coder", "other-space", task, default=1) == 1
    result = engine.start(repo, "Set the answer", _TEST, task_id=task, hops=1)
    assert result["trace"][0]["bot_version"] == candidate
    resumed = RelayEngine(state, FixtureRunner).status(task)
    assert resumed["trace"][0]["bot_version"] == candidate


def test_submit_and_worker_recover_queue_from_blocked_test(tmp_path, repo, capsys):
    state = tmp_path / "state"
    runner = FixtureRunner()
    runner.block_test_once = True
    common = ["--state-dir", str(state)]

    assert main(
        [*common, "submit", "--repo", str(repo), "--request", "Set the answer", "--task-id", "queued",
         "--test", *_TEST],
        runner_factory=lambda _path: pytest.fail("submission must not start a tool"),
    ) == 0
    queued = json.loads(capsys.readouterr().out)
    assert queued["status"] == "queued"
    assert queued["payload"]["base_commit"] == git(repo, "rev-parse", "HEAD")
    assert not (state / "workspaces").exists()
    (repo / "later.txt").write_text("head advanced\n", encoding="utf-8")
    git(repo, "add", "later.txt")
    git(repo, "-c", "user.email=fixture@example.invalid", "-c", "user.name=Fixture", "commit", "-m", "advance")

    assert main([*common, "worker", "--once"], runner_factory=lambda _: runner) == 1
    blocked = json.loads(capsys.readouterr().out)
    assert blocked["status"] == "paused"
    assert blocked["pause_detail"]["base_commit"] == queued["payload"]["base_commit"]
    assert main([*common, "resume", "queued", "--pause-version", str(blocked["pause_version"])]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "queued"
    assert main([*common, "worker", "--once"], runner_factory=lambda _: runner) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "completed"
    assert runner.code_sessions == [None, "coder-session"]
    assert runner.test_calls == 3
    target = tmp_path / "queued.patch"
    assert main([*common, "export", "queued", "--output", str(target)]) == 0
    assert b"+2\n" in target.read_bytes()


@pytest.mark.parametrize(("signum", "expected"), [(signal.SIGTERM, 0), (signal.SIGINT, 130)])
def test_idle_worker_exits_with_signal_specific_status(signum, expected):
    class IdleWorker:
        stopped = False

        def mark_stopped(self):
            self.stopped = True

        def run_once(self, *, shutdown):
            assert not shutdown.is_set()
            signal.raise_signal(signum)
            assert shutdown.is_set()

    previous = signal.getsignal(signum)
    worker = IdleWorker()
    assert _run_worker(worker, once=False) == expected
    assert worker.stopped
    assert signal.getsignal(signum) is previous


def test_running_task_cancel_signals_tool_and_prevents_delivery(tmp_path, repo):
    state = tmp_path / "state"
    started = Event()

    class CancelRunner(FixtureRunner):
        def code(self, prompt, worktree, inputs=None, session_id=None, *, rules=None, memory=None):
            started.set()
            assert self.cancel_event.wait(10)
            raise ToolExecutionError("active tool stopped")

    task = submit_coding_task(state, repo, "Set the answer", _TEST, task_id=None, priority=1, max_hops=4)
    worker = CodingWorker(state, "watcher", CancelRunner)
    with ThreadPoolExecutor() as threads:
        running = threads.submit(worker.run_once)
        assert started.wait(10)
        assert queue_for(state).cancel(task.task_id).cancel_requested
        assert running.result(timeout=10).status == "cancelled"
    assert worker.run_once() is None


def test_steering_during_approval_reopens_instead_of_delivering_stale_candidate(tmp_path, repo):
    state = tmp_path / "state"
    task = submit_coding_task(state, repo, "Set the answer", _TEST, task_id=None, priority=1, max_hops=4)
    queue = queue_for(state)

    class SteeringRunner(FixtureRunner):
        def code(self, prompt, worktree, inputs=None, session_id=None, *, rules=None, memory=None):
            self.code_sessions.append(session_id)
            if session_id:
                assert "also preserve existing behavior" in prompt
            (worktree / "answer.txt").write_bytes(b"2\n")
            return CodeResult(summary="Implemented", session_id="coder-session")

        def review(self, prompt, worktree, inputs=None, *, rules=None, memory=None):
            self.reviews.append(prompt)
            if len(self.reviews) == 1:
                queue.steer(task.task_id, {"instruction": "also preserve existing behavior"})
            else:
                assert "also preserve existing behavior" in prompt
            return ReviewResult(decision="approve", summary="Reviewed")

    runner = SteeringRunner()
    result = CodingWorker(state, "watcher", lambda: runner).run_once()
    assert result.status == "completed"
    assert result.result["steer_version"] == 1
    assert runner.code_sessions == [None, "coder-session"]
    assert len(runner.reviews) == 2


def test_same_id_cannot_be_created_in_the_other_execution_mode(tmp_path, repo):
    state = tmp_path / "state"
    runner = FixtureRunner()
    engine = RelayEngine(state, lambda: runner)
    engine.start(repo, "Direct request", _TEST, task_id="direct", hops=1)
    with pytest.raises(RelayError, match="already exists as a direct"):
        submit_coding_task(state, repo, "Queued request", _TEST, task_id="direct", priority=1, max_hops=4)
    submit_coding_task(state, repo, "Queued request", _TEST, task_id="queued", priority=1, max_hops=4)
    with pytest.raises(RelayError, match="already exists in the queue"):
        engine.start(repo, "Direct request", _TEST, task_id="queued")


def test_queue_submission_shares_the_task_lock_with_other_processes(tmp_path, repo):
    state = tmp_path / "state"
    with task_lock(state, "shared"):
        submit = subprocess.run(
            [sys.executable, "-m", "deepheart", "--state-dir", str(state), "submit",
             "--repo", str(repo), "--task-id", "shared", "--request", "Set the answer", "--test", *_TEST],
            check=False, text=True, capture_output=True, timeout=20,
        )
    assert submit.returncode == 1
    assert "already running in another process" in submit.stderr
    assert not (state / "queue.sqlite").exists()


@pytest.mark.parametrize("limit", ["_MAX_PATCH_BYTES", "_MAX_FILE_BYTES"])
def test_candidate_limit_records_a_terminal_failure_without_replaying_the_coder(tmp_path, repo, monkeypatch, limit):
    monkeypatch.setattr(workspace_module, limit, 8)
    state = tmp_path / "state"
    runner = FixtureRunner()
    initial = RelayEngine(state, lambda: runner).start(repo, "Set the answer", _TEST, task_id="limited")
    assert initial["status"] == "failed"
    assert initial["trace"][-1]["outcome"] == "resource_limit"
    assert "exceeds 8 bytes" in initial["summary"]
    assert initial["approved_patch_id"] is None
    assert RelayEngine(state, lambda: runner).resume("limited") == initial
    assert runner.code_sessions == [None]
    assert runner.test_calls == 0


def test_resubmitting_same_coding_request_reuses_the_first_source_base(tmp_path, repo):
    state = tmp_path / "state"
    first = submit_coding_task(state, repo, "Set the answer", _TEST, task_id="pinned", priority=1, max_hops=4)
    (repo / "later.txt").write_bytes(b"later\n")
    git(repo, "add", "later.txt")
    git(repo, "-c", "user.email=fixture@example.invalid", "-c", "user.name=Fixture", "commit", "-m", "later")
    assert git(repo, "rev-parse", "HEAD") != first.payload["base_commit"]
    assert submit_coding_task(state, repo, "Set the answer", _TEST, task_id="pinned", priority=1, max_hops=4) == first
    with pytest.raises(TaskConflict):
        submit_coding_task(state, repo, "Set the answer", ["different-test"], task_id="pinned", priority=1, max_hops=4)
    with pytest.raises(TaskConflict):
        submit_coding_task(
            state, repo, "Set the answer", _TEST, task_id="pinned", priority=1, max_hops=4,
            publish_remote=str(tmp_path / "different.git"), publish_branch="main",
        )


def test_follow_up_steer_rollback_on_cancel_watchdog_and_cli_model_preflight(tmp_path, repo, monkeypatch):
    import sqlite3
    from types import SimpleNamespace

    from deepheart.entrypoints import cli as cli_mod
    from deepheart.runtime.errors import RelayCancelled
    from deepheart.runtime.storage.store import EffectStore
    from deepheart.scheduling.scheduler import TaskControl, TaskQueue

    # 1. Steer after review approval during follow_up re-routes to coder and hides approved_tree/patch.
    state = tmp_path / "steer_state"
    steered_flag = {"active": False}

    class ApprovingRunner(FixtureRunner):
        def code(self, prompt, worktree, inputs=None, session_id=None, *, rules=None, memory=None):
            result = super().code(prompt, worktree, inputs, session_id, rules=rules, memory=memory)
            (worktree / "answer.txt").write_bytes(b"2\n")
            return result

        def review(self, prompt, worktree, inputs=None, *, rules=None, memory=None):
            return ReviewResult(decision="approve", summary="Approved")

    class SteerableEngine(RelayEngine):
        pass

    runner = ApprovingRunner()
    paused = RelayEngine(
        state, lambda: runner,
    ).start(repo, "Set the answer", _TEST, task_id="follow-steer", follow_up="Write notes", hops=2)
    assert paused["next_role"] == "aux-delivery"

    control = lambda: TaskControl(False, 1 if steered_flag["active"] else 0, {"instruction": "fix edge case"} if steered_flag["active"] else None)
    steered_flag["active"] = True
    redirected = SteerableEngine(state, lambda: runner, control=control).resume("follow-steer", hops=1)
    assert redirected["next_role"] == "coder"
    assert redirected["approved_tree"] is None and redirected["approved_patch_id"] is None

    stale_snapshot = SimpleNamespace(
        values={
            "task_id": "stale-report",
            "outcome": "succeeded",
            "steer_version": 1,
            "current_role": "aux-delivery",
            "trace": [],
            "final_summary": "done",
            "base_commit": "0" * 40,
            "space_id": "space",
            "candidate": {"tree": "t" * 40, "patch_id": "p" * 64, "test_returncode": 0, "steer_version": 0},
            "error": None,
        },
        next=(),
        tasks=(),
    )
    stale_report = RelayEngine._report(stale_snapshot)
    assert stale_report["approved_tree"] is None and stale_report["approved_patch_id"] is None

    # 2. EffectStore.execute with rollback_on resets pending operation back to ready and re-raises RelayCancelled.
    effects = EffectStore(tmp_path / "effects.sqlite")
    with pytest.raises(RelayCancelled, match="cancelled mid-op"):
        effects.execute(
            "op-cancel",
            {"step": 1},
            lambda _op: (_ for _ in ()).throw(RelayCancelled("cancelled mid-op")),
            rollback_on=(RelayCancelled,),
        )
    assert effects.operation_status("op-cancel") == "ready"
    assert effects.operations_count("", status="pending") == 0

    # 3. CodingWorker._watch tolerates transient OperationalError up to _WATCHDOG_SQL_RETRIES and stops on threshold.
    q_state = tmp_path / "watch_state"
    queue = queue_for(q_state)
    queue.submit({"kind": "assistance"}, task_id="watch-task", pool="light")
    lease = queue.claim("w")
    worker = CodingWorker(q_state, "w", lambda: None, pool="light")
    calls = {"n": 0}
    cancel_ev = Event()
    done_ev = Event()

    def flaky_control(_lease):
        calls["n"] += 1
        if calls["n"] >= 2:
            done_ev.set()
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(worker.queue, "control", flaky_control)
    worker._watch(lease, done_ev, cancel_ev, None)
    assert not cancel_ev.is_set()

    cancel_ev2 = Event()
    done_ev2 = Event()
    monkeypatch.setattr(worker.queue, "control", lambda _l: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    worker._watch(lease, done_ev2, cancel_ev2, None)
    assert cancel_ev2.is_set()

    # 4. cli request pre-validates --model before calling resolve_request.
    cfg = tmp_path / "models.json"
    cfg.write_text(json.dumps({
        "billing": {"currency": "USD"},
        "models": [{"id": "valid-m", "name": "valid-m", "tier": "fast", "provider": "p", "protocol": "codex",
                    "priority": 1, "input_per_million": "1", "output_per_million": "1",
                    "context_tokens": 8192, "max_output_tokens": 512, "capabilities": ["tools"]}],
    }), encoding="utf-8")
    monkeypatch.setenv("DEEPHEART_MODEL_ROUTER_CONFIG", str(cfg))
    monkeypatch.setattr(cli_mod, "resolve_request", lambda *_a, **_kw: pytest.fail("resolve_request should not run"))
    assert main(["--state-dir", str(tmp_path / "cli_state"), "request", "--repo", str(repo),
                 "--request", "Edit", "--model", "coder=nonexistent-model", "--test", *_TEST]) == 1
