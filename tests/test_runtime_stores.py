import json
import subprocess
from contextlib import contextmanager, nullcontext
from uuid import uuid4

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from deepheart.bots.lifecycle.optimization import OptimizationStore
from deepheart.bots.skills.skill_catalog import SkillCatalog
from deepheart.capabilities.coding.runner import ToolRunner
from deepheart.entrypoints.cli import main
from deepheart.runtime.models.model_router import BudgetStore, ModelRouter, ModelSpec, TokenUsage
from deepheart.runtime.sandbox import ProcessResult
from deepheart.workflows.engine import RelayEngine
from deepheart.workflows.runtime_gc import collect_runtime
from deepheart.workflows.runtime_stores import RuntimeStoreExtensions, SQLiteRuntimeStores
from test_assistance import _Scripted, call
from test_relay import FixtureRunner, _TEST
from test_skill_catalog import _local_smoke, _location, _manifest, _skill
from test_workspace import repo


class NativeMemoryCheckpoints:
    def __init__(self):
        self.outer = InMemorySaver()
        self.inner = InMemorySaver()

    def relay(self):
        return nullcontext(self.outer)

    def agents(self):
        return nullcontext(self.inner)

    def has_relay(self):
        return next(self.outer.list(None), None) is not None

    def task_threads(self, *, after="", limit=None):
        threads = {
            part.config["configurable"]["thread_id"] for part in self.outer.list(None)
            if not part.config["configurable"].get("checkpoint_ns")
        }
        return tuple(sorted(thread for thread in threads if thread > after)[:limit])


@pytest.mark.parametrize("legacy", [False, True])
def test_normal_cli_resume_uses_injected_native_checkpoint_provider(tmp_path, repo, capsys, legacy):
    state = tmp_path / "state"
    checkpoints = NativeMemoryCheckpoints()
    stores = SQLiteRuntimeStores(state, checkpoints=checkpoints)
    if legacy:
        original = stores
        stores = type("OriginalProvider", (), {})()
        for name in ("checkpoints", "registry", "artifacts", "effects", "memory", "queue", "has_registry",
                     "has_artifacts", "has_memory", "has_queue"):
            setattr(stores, name, getattr(original, name))
    runner = FixtureRunner()
    flags = ["--state-dir", str(state)]
    assert main([*flags, "start", "--repo", str(repo), "--request", "Set the answer", "--task-id", "custom-storage",
                 "--hops", "1", "--test", *_TEST], stores=stores, runner_factory=lambda _: runner) == 0
    assert json.loads(capsys.readouterr().out)["next_role"] == "reviewer"
    assert main([*flags, "resume", "custom-storage"], stores=stores, runner_factory=lambda _: runner) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "succeeded"
    reader = RelayEngine(state, stores=stores)
    assert reader.runtime_checkpoint_threads() == ("custom-storage",)
    patch = tmp_path / "approved.patch"
    assert main([*flags, "export", "custom-storage", "--output", str(patch)], stores=stores) == 0
    assert b"+2\n" in patch.read_bytes()
    assert not (state / "checkpoints.sqlite").exists()
    assert (state / "relay.sqlite").is_file()
    before = list(checkpoints.outer.list({"configurable": {"thread_id": "custom-storage"}}))
    assert collect_runtime(state, retention_seconds=0, stores=stores).relay_histories_pruned == 0
    assert list(checkpoints.outer.list({"configurable": {"thread_id": "custom-storage"}})) == before
    assert reader.approved_patch("custom-storage") == patch.read_bytes()


def test_cli_coding_and_reflection_use_external_runtime_ledgers(tmp_path, repo, monkeypatch, capsys):
    state, ledger = tmp_path / "controller", tmp_path / "persistence"
    assigned = []
    routed = []
    budget = BudgetStore(ledger / "models.sqlite", daily="1")
    models = [
        ModelSpec(role, f"wire-{role}", "fixture", "codex", tier, {"tools", "structured"}, 1024, 32, "1", "1")
        for role, tier in (("coding-fixture", "workhorse"), ("review-fixture", "reasoning"))
    ]
    router = ModelRouter(models, budget)

    class RecordingOptimizer(OptimizationStore):
        def assign(self, role, space, task, *, default):
            assigned.append((role, task))
            return super().assign(role, space, task, default=default)

    class ExternalStores(SQLiteRuntimeStores):
        def model_router(self):
            return router

        def optimization(self):
            return RecordingOptimizer(ledger, stores=self)

    stores = ExternalStores(ledger)
    stores.optimization()  # Enable assignment using the external ledger's presence.
    monkeypatch.delenv("DEEPHEART_MODEL_ROUTER_CONFIG", raising=False)
    monkeypatch.setenv("DEEPHEART_CODER_TOOL", "codex")
    monkeypatch.setenv("DEEPHEART_REVIEWER_TOOL", "codex")
    monkeypatch.setenv("DEEPHEART_MODEL_API_KEY", "synthetic")
    monkeypatch.setenv("DEEPHEART_MODEL_BASE_URL", "http://127.0.0.1:1/v1")

    @contextmanager
    def fixture_gateway(_endpoint, model, _timeout, *, spend):
        assert spend.router is router
        routed.append(model)
        _, reservation = spend.reserve(0, b"{}", path="/v1/responses")
        budget.settle(reservation.id, TokenUsage(2, 3))
        yield tmp_path / "fixture.sock", tmp_path

    monkeypatch.setattr("deepheart.capabilities.coding.runner._model_capability", fixture_gateway)
    monkeypatch.setattr("deepheart.memory.memory_mcp.memory_stdio_socket", lambda *args, **kwargs: nullcontext())
    executable = tmp_path / "codex"
    executable.write_bytes(b"\x7fELF")

    class FixtureSandbox:
        def preflight(self, *, model_capability):
            assert model_capability

        def _executable(self, path):
            return path

        def run(self, command, workspace, *, writable, **mounts):
            if "agent" not in mounts:
                result = subprocess.run(command, cwd=workspace, capture_output=True, text=True)
                return ProcessResult(result.returncode, result.stdout)
            if writable:
                (workspace / "answer.txt").write_bytes(b"2\n")
                summary = "Edited the test fixture"
            else:
                assert (workspace / "answer.txt").read_bytes() == b"2\n"
                summary = json.dumps({"decision": "approve", "summary": "Verified the fixture change"})
            return ProcessResult(0, "\n".join(map(json.dumps, [
                {"type": "thread.started", "thread_id": str(uuid4())},
                {"type": "item.completed", "item": {"type": "agent_message", "text": summary}},
                {"type": "turn.completed"},
            ])))

    class FixtureNativeAdapter(ToolRunner):
        def _prepare_state(self):
            self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            return self.state_dir

    args = ["--state-dir", str(state)]
    assert main([*args, "submit", "--task-id", "external", "--repo", str(repo), "--request", "Set the fixture answer",
                 "--model", "coder=coding-fixture", "--model", "reviewer=review-fixture", "--test", *_TEST],
                stores=stores) == 0
    assert main([*args, "worker", "--once"], stores=stores, runner_factory=lambda directory:
                FixtureNativeAdapter(directory, FixtureSandbox(), executable, "", "")) == 0
    capsys.readouterr()
    assert routed == ["wire-coding-fixture", "wire-review-fixture"]
    assert assigned == [("coder", "queue:external"), ("reviewer", "queue:external")]
    assert main([*args, "worker", "--pool", "light", "--once"], stores=stores) == 0
    reflection = json.loads(capsys.readouterr().out)
    assert reflection["status"] == "completed"
    assert [(sample["role"], sample["settled_cost"]) for sample in reflection["result"]["samples"]] == [
        ("coder", 5), ("reviewer", 5),
    ]
    assert [sample["settled_usage"]["total_tokens"] for sample in reflection["result"]["samples"]] == [5, 5]
    assert [[(row["model_id"], row["settled_cost"]) for row in sample["model_breakdown"]]
            for sample in reflection["result"]["samples"]] == [[("coding-fixture", 5)], [("review-fixture", 5)]]
    for filename in ("models.sqlite", "optimization.sqlite", "reflection.sqlite"):
        assert (ledger / filename).is_file()
        assert not tuple(state.glob(filename + "*"))


def test_legacy_external_charge_reader_keeps_authority_without_assuming_usage(tmp_path):
    class LegacyCharges(SQLiteRuntimeStores):
        def model_charges(self, operations):
            assert list(operations) == ["external-op"]
            return 21, "CNY", 1

    ledger = LegacyCharges(tmp_path / "remote")
    extensions = RuntimeStoreExtensions(tmp_path / "local", ledger)
    accounting = extensions.model_accounting(["external-op"])
    assert (accounting.settled_cost, accounting.currency, accounting.unresolved_bills) == (21, "CNY", 1)
    assert accounting.settled_usage is None and accounting.incomplete_usage_operations is None
    assert accounting.bills_by_operation is None


def test_assistance_worker_uses_external_skill_binding(tmp_path, capsys):
    state, ledger = tmp_path / "controller", tmp_path / "persistence"
    root = tmp_path / "reviewed"
    approval = _skill(root, "release-summary", "Use the approved headings.")
    manifest = _manifest(tmp_path, local=[_location(root, "local", {"release-summary": approval})])

    class ExternalStores(SQLiteRuntimeStores):
        def skills(self):
            return SkillCatalog(ledger, manifest, smoke=_local_smoke)

    stores = ExternalStores(ledger)
    bot_id = f"aux-skill-{approval['sha256'][:20]}"
    models = iter([
        _Scripted(responses=[
            call("lookup_registry", "lookup", keyword="release-summary"),
            call("handoff_bot", "handoff", to_bot_id=bot_id, goal="Use the approved headings",
                 summary="Selected the reviewed specialist", artifact_ids=[]),
        ]),
        _Scripted(responses=[call("finish_task", "delivery", summary="Reviewed headings applied", artifact_ids=[])]),
    ])
    args = ["--state-dir", str(state)]
    assert main([*args, "submit-assist", "--task-id", "skill", "--request", "Prepare a release summary"], stores=stores) == 0
    capsys.readouterr()
    assert main([*args, "worker", "--pool", "light", "--once"], stores=stores,
                assistant_model_factory=lambda: next(models)) == 0
    task = json.loads(capsys.readouterr().out)
    assert task["status"] == "completed"
    assert task["result"]["trace"][-1]["role"] == bot_id
    assert stores.skills().binding("queue:skill", bot_id).sha256 == approval["sha256"]
    assert (ledger / "skills.sqlite").is_file()
    assert not tuple(state.glob("skills.sqlite*"))
