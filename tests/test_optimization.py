import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest

from deepheart.bots.lifecycle.optimization import OptimizationStore, ReplayCase
from deepheart.bots.lifecycle.performance import PerformanceSample, PerformanceStore
from deepheart.bots.registry import BotCard, BotRegistry
from deepheart.runtime.storage.store import _json
from deepheart.workflows.reflection import observe_relay_result
from deepheart.workflows.runtime_stores import SQLiteRuntimeStores


def sample(task, version=1, success=True, reworks=0):
    return PerformanceSample(task, "space", "coder", version, success, 1, reworks, 0 if success else 1,
                             success, None, None, 0)


def receipt(task, version=1, *, success=False, space="space"):
    return {
        "task_id": task, "space_id": space, "status": "succeeded" if success else "failed",
        "last_test_returncode": 0 if success else 1,
        "trace": [{"role": "coder", "bot_version": version, "number": 1,
                   "outcome": "approved" if success else "rejected"}],
    }


def test_reviewed_history_and_real_cohort_observations_gate_promotion_and_rollback(tmp_path):
    registry = BotRegistry(tmp_path / "relay.sqlite")
    registry.register(BotCard("coder", "Coder", "Code", "baseline", tools=("code",), permissions={"edit"}))
    optimizer = OptimizationStore(tmp_path)
    draft = optimizer.stage(registry, "coder", "space")
    assert registry.get("coder").version == draft["baseline_version"] == 1
    assert optimizer.assign("coder", "space", "unreviewed", default=1) == 1
    history = PerformanceStore(tmp_path / "reflection.sqlite")
    cases = tuple(ReplayCase(f"history-{index}", f"scenario {index}", "correct") for index in range(3))
    for case in cases:
        history.record(sample(case.task_id))
    queries = []

    def ask(system, question, op):
        queries.append(op)
        return "correct" if "Cite the supporting artifact" in system or question.endswith("0") else "incorrect"

    assert optimizer.evaluate(registry, "coder", "space", cases[:2], corpus_digest="fixture", ask=ask)["phase"] == "draft"
    assert queries == []
    trial = optimizer.evaluate(registry, "coder", "space", cases, corpus_digest="fixture", ask=ask)
    assert trial["phase"] == "canary" and len(set(queries)) == 6
    assert optimizer.assign("coder", "other", "anything", default=1) == 1

    cohorts = {1: [], 2: []}
    for index in range(300):
        task = f"cohort-{index}"
        version = optimizer.assign("coder", "space", task, default=1)
        cohorts[version].append(task)
        if all(len(group) >= 3 for group in cohorts.values()):
            break
    for task in cohorts[1][:3]:
        optimizer.observe(sample(task, 1, success=False, reworks=1))
    for task in cohorts[2][:3]:
        optimizer.observe(sample(task, 2, success=True))
    assert optimizer.trial("coder", "space")["phase"] == "promoted"
    for index in range(3):
        task = f"post-release-{index}"
        assert optimizer.assign("coder", "space", task, default=1) == 2
        optimizer.observe(sample(task, 2, success=False, reworks=2))
    assert optimizer.trial("coder", "space")["phase"] == "rolled_back"
    assert optimizer.assign("coder", "space", "next", default=1) == 1


def test_engine_receipt_harvest_tallies_work_without_storing_raw_transcript(tmp_path):
    registry = BotRegistry(tmp_path / "relay.sqlite")
    registry.register(BotCard("coder", "Coder", "Code", "initial"))
    optimizer = OptimizationStore(tmp_path)
    optimizer.observe(sample("final", success=False))
    assert optimizer.trial("coder", "space") is None
    report = {"task_id": "final", "space_id": "space", "status": "failed", "last_test_returncode": 1,
              "summary": "Sensitive canary string", "trace": [
                  {"role": "coder", "bot_version": 1, "number": 1, "outcome": "rejected", "summary": "Raw source canary"},
              ]}
    assert observe_relay_result(tmp_path, report)[0].test_returncode == 1
    assert observe_relay_result(tmp_path, report)[0].test_returncode == 1
    assert len(PerformanceStore(tmp_path / "reflection.sqlite").samples("coder", "space", 1)) == 1
    trial = optimizer.trial("coder", "space")
    assert trial["phase"] == "draft" and registry.get("coder").version == 1
    assert "canary" not in str(PerformanceStore(tmp_path / "reflection.sqlite").samples("coder", "space", 1))


def test_replaying_prior_performance_sample_preserves_published_evidence(tmp_path):
    import hashlib

    from deepheart.memory.memory import MemoryPrincipal, MemoryStore
    from deepheart.bots.lifecycle.performance import record_relay_result

    db = tmp_path / "reflection.sqlite"
    PerformanceStore(db)
    old = asdict(sample("previous"))
    for field in ("settled_usage", "incomplete_usage_operations", "user_corrections",
                  "model_breakdown", "unattributed_model_hops", "settled_cost_complete"):
        old.pop(field, None)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO relay_performance (task_id, role, version, space_id, sample) VALUES (?, ?, ?, ?, ?)",
                     ("previous", "coder", 1, "space", _json(old)))

    memory = MemoryStore(tmp_path / "memory.sqlite")
    principal = MemoryPrincipal("previous", "coder", "space", can_write=True)
    key = "relay:" + hashlib.sha256(_json(["previous", "coder", 1]).encode("utf-8")).hexdigest()
    original = memory.record_runtime_evidence(principal, key, _json(old), source_ref="checkpoint:previous:coder:v1")
    report = {"task_id": "previous", "space_id": "space", "status": "succeeded", "last_test_returncode": 0,
              "trace": [{"role": "coder", "bot_version": 1, "number": 1, "outcome": "approved"}]}
    assert record_relay_result(tmp_path, report) == [sample("previous")]
    assert memory.recent(principal) == [original]


@pytest.mark.parametrize("history", ["settled", "different-fact", "pending", "missing", "unknown-model"])
def test_legacy_model_enrichment_preserves_original_sample_and_memory(tmp_path, history):
    import hashlib
    import json

    from deepheart.memory.memory import MemoryPrincipal, MemoryStore
    from deepheart.runtime.models.model_router import BudgetStore, ModelSpec, TokenUsage
    from deepheart.bots.lifecycle.performance import record_relay_result

    budget_path = tmp_path / "models.sqlite"
    budget = BudgetStore(budget_path)
    primary = ModelSpec("primary", "old-name", "fixture", "internal", "fast", {"tools"}, 100, 20, "1", "1")
    alternate = replace(primary, id="alternate")

    def bill(hop, sequence, model, cost=None):
        operation = json.dumps(["legacy", hop, "assistance"])
        request = _json([operation, sequence])
        budget.reserve(request, model, TokenUsage(100, 20))
        if cost is not None:
            budget.settle(request, TokenUsage(cost, 0))
        return request

    bill(1, 1, primary, 0)
    bill(1, 2, primary, 3)
    if history != "missing":
        bill(2, 1, primary, 4)
        last = bill(2, 2, alternate, 7)
    if history == "pending":
        bill(2, 3, primary)
    if history == "unknown-model":
        with sqlite3.connect(budget_path) as conn:
            conn.execute("UPDATE model_billing SET request = 'null' WHERE request_id = ?", (last,))

    old = asdict(PerformanceSample(
        "legacy", "space", "analyst", 1, False, 2, 2 if history == "different-fact" else 1,
        None, False, 3 if history == "missing" else 14, "USD", int(history == "pending"), failed_hops=1,
    ))
    for field in ("settled_usage", "incomplete_usage_operations", "user_corrections",
                  "model_breakdown", "unattributed_model_hops", "settled_cost_complete"):
        old.pop(field, None)
    db = tmp_path / "reflection.sqlite"
    PerformanceStore(db)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO relay_performance VALUES (?, ?, ?, ?, ?, 0)",
                     ("legacy", "analyst", 1, "space", _json(old)))
    optimizer = OptimizationStore(tmp_path)
    with optimizer._db.write() as conn:
        conn.execute("""
            INSERT INTO optimization_trials (id, role, space_id, authority_version, baseline_version, candidate_version, phase)
            VALUES (1, 'analyst', 'space', 1, 1, 2, 'canary')
            """)
        conn.execute("INSERT INTO optimization_assignments VALUES (1, 'legacy', 1, 'canary', ?)", (_json(old),))
    memory = MemoryStore(tmp_path / "memory.sqlite")
    principal = MemoryPrincipal("legacy", "analyst", "space", can_write=True)
    key = "relay:" + hashlib.sha256(_json(["legacy", "analyst", 1]).encode("utf-8")).hexdigest()
    private = memory.record_runtime_evidence(principal, key, _json(old), source_ref="checkpoint:legacy:analyst:v1")
    report = {"task_id": "legacy", "space_id": "space", "status": "failed", "trace": [
        {"role": "analyst", "bot_version": 1, "number": 1, "outcome": "failure"},
        {"role": "analyst", "bot_version": 1, "number": 2, "outcome": "handoff"},
    ]}
    (sample,) = record_relay_result(tmp_path, report)
    if history == "settled":
        assert [(item["model_id"], item["settled_calls"], item["settled_cost"], item["successful_hops"], item["failed_hops"])
                for item in sample.model_breakdown] == [("alternate", 1, 7, 0, 0), ("primary", 3, 7, 0, 1)]
        assert sample.unattributed_model_hops == 1
    else:
        assert sample.model_breakdown is None and sample.unattributed_model_hops is None
    assert sample.settled_cost_complete is None
    assert observe_relay_result(tmp_path, report, strict=True) == [sample]
    assert memory.recent(principal) == [private]
    with optimizer._db.connect() as conn:
        assert conn.execute("SELECT sample FROM optimization_assignments").fetchone()[0] == _json(old)
    with sqlite3.connect(db) as conn:
        values, eligible = conn.execute("SELECT sample, eligible_for_optimization FROM relay_performance").fetchone()
    recorded = json.loads(values)
    assert ("model_breakdown" in recorded) == (history == "settled")
    assert {field: recorded[field] for field in old} == old and eligible == 0


def test_scoped_release_can_run_two_generations_and_roll_back_to_previous(tmp_path):
    registry = BotRegistry(tmp_path / "relay.sqlite")
    registry.register(BotCard("coder", "Coder", "Code", "seed"))
    optimizer = OptimizationStore(tmp_path)
    history = PerformanceStore(tmp_path / "reflection.sqlite")

    for baseline, flag in ((1, "Cite the supporting artifact"), (2, "On rework, identify")):
        draft = optimizer.stage(registry, "coder", "space")
        assert draft["baseline_version"] == baseline
        candidate = draft["candidate_version"]
        cases = tuple(ReplayCase(f"reviewed-{baseline}-{i}", f"case {i}", "correct") for i in range(3))
        for case in cases:
            history.record(sample(case.task_id, baseline))
        trial = optimizer.evaluate(registry, "coder", "space", cases, corpus_digest=f"digest-{baseline}",
                                   ask=lambda system, prompt, _: "correct" if flag in system or prompt.endswith("0") else "incorrect")
        assert trial["phase"] == "canary"
        cohorts = {baseline: [], candidate: []}
        for index in range(300):
            task = f"trial-{baseline}-{index}"
            version = optimizer.assign("coder", "space", task, default=1)
            cohorts[version].append(task)
            if all(len(value) >= 3 for value in cohorts.values()):
                break
        for task in cohorts[baseline][:3]:
            optimizer.observe(sample(task, baseline, success=baseline != 1, reworks=1))
        for task in cohorts[candidate][:3]:
            optimizer.observe(sample(task, candidate))
        assert optimizer.trial("coder", "space")["phase"] == "promoted"
        assert optimizer.assign("coder", "other-space", f"isolated-{baseline}", default=1) == 1

    for index in range(3):
        task = f"degraded-{index}"
        assert optimizer.assign("coder", "space", task, default=1) == 3
        optimizer.observe(sample(task, 3, success=False, reworks=3))
    assert optimizer.trial("coder", "space")["phase"] == "rolled_back"
    assert optimizer.assign("coder", "space", "after-rollback", default=1) == 2
    observe_relay_result(tmp_path, receipt("late-inactive", 3), strict=True)
    observe_relay_result(tmp_path, receipt("late-global", 1), strict=True)
    assert optimizer.trial("coder", "space")["phase"] == "rolled_back"
    observe_relay_result(tmp_path, receipt("after-rollback", 2), strict=True)
    recovered = optimizer.trial("coder", "space")
    assert (recovered["phase"], recovered["baseline_version"], recovered["authority_version"]) == ("draft", 2, 1)


def test_concurrent_stage_is_idempotent_and_isolated_by_project(tmp_path):
    registry = BotRegistry(tmp_path / "relay.sqlite")
    registry.register(BotCard("coder", "Coder", "Code", "seed"))

    def run(space):
        return OptimizationStore(tmp_path).stage(BotRegistry(tmp_path / "relay.sqlite"), "coder", space)

    with ThreadPoolExecutor(max_workers=8) as threads:
        trials = list(threads.map(run, ["space-a", "space-b"] * 4))
    assert len({trial["id"] for trial in trials if trial["space_id"] == "space-a"}) == 1
    assert len({trial["id"] for trial in trials if trial["space_id"] == "space-b"}) == 1
    assert len(registry.list_versions("coder")) == 3


def test_different_measured_failures_form_different_permission_neutral_candidates(tmp_path):
    registry = BotRegistry(tmp_path / "relay.sqlite")
    registry.register(BotCard("coder", "Coder", "Code", "seed", tools=("code",), permissions={"edit"}))
    optimizer = OptimizationStore(tmp_path)
    test_signal = sample("failed-test", success=False)
    review_signal = replace(sample("rework", success=True, reworks=1), space_id="other")
    test = optimizer.stage(registry, "coder", "space", signal=test_signal)
    review = optimizer.stage(registry, "coder", "other", signal=review_signal)
    test_card = registry.get_version("coder", test["candidate_version"], include_candidate=True)
    review_card = registry.get_version("coder", review["candidate_version"], include_candidate=True)
    assert "reproduce the failing test condition" in test_card.system_prompt
    assert "For each review finding" in review_card.system_prompt
    assert test_card.tools == review_card.tools == ("code",)
    assert test_card.permissions == review_card.permissions == {"edit"}
    assert optimizer.evaluate_authorized(registry, "coder", "space")["hold_reason"] == "historical_corpus_not_authorized"


def test_rollback_retries_only_new_stable_failures_and_skips_rejected_recipe(tmp_path):
    registry = BotRegistry(tmp_path / "relay.sqlite")
    original = registry.register(BotCard("coder", "Coder", "Code", "seed", tools=("code",), permissions={"edit"}))
    optimizer = OptimizationStore(tmp_path)
    history = PerformanceStore(tmp_path / "reflection.sqlite")
    original_signal = receipt("original")
    during_draft = receipt("during-draft")
    observe_relay_result(tmp_path, original_signal, strict=True)
    observe_relay_result(tmp_path, during_draft, strict=True)
    first = optimizer.trial("coder", "space")["candidate_version"]
    first_card = registry.get_version("coder", first, include_candidate=True)
    cases = tuple(ReplayCase(f"history-{i}", f"case {i}", "correct") for i in range(3))
    for case in cases:
        history.record(sample(case.task_id))
    qualified = optimizer.evaluate(
        registry, "coder", "space", cases, corpus_digest="fixture",
        ask=lambda system, prompt, _: "correct" if system == first_card.system_prompt or prompt.endswith("0") else "incorrect",
    )
    assert qualified["phase"] == "canary"
    cohorts = {1: [], first: []}
    for i in range(300):
        task = f"canary-{i}"
        cohorts[optimizer.assign("coder", "space", task, default=1)].append(task)
        if all(len(cohort) >= 3 for cohort in cohorts.values()):
            break
    standalone_control = cohorts[1][0]
    optimizer.observe(sample(standalone_control, success=False))
    for task in cohorts[1][1:3]:
        observe_relay_result(tmp_path, receipt(task, success=True), strict=True)
    for task in cohorts[first][:3]:
        observe_relay_result(tmp_path, receipt(task, first), strict=True)
    rolled_back = optimizer.trial("coder", "space")
    assert rolled_back["phase"] == "rolled_back"
    for report in (original_signal, during_draft, receipt(standalone_control), receipt("late-canary", first)):
        observe_relay_result(tmp_path, report, strict=True)
    assert optimizer.trial("coder", "space") == rolled_back
    assert len(registry.list_versions("coder")) == 2

    new_signal = receipt("fresh", optimizer.assign("coder", "space", "fresh", default=1))
    with ThreadPoolExecutor(max_workers=6) as threads:
        reports = [original_signal, new_signal, receipt("other-fresh"), new_signal, during_draft, new_signal]
        assert all(threads.map(lambda report: observe_relay_result(tmp_path, report, strict=True), reports))
    recovered = optimizer.trial("coder", "space")
    assert recovered["phase"] == "draft" and recovered["baseline_version"] == 1
    recovered_card = registry.get_version("coder", recovered["candidate_version"], include_candidate=True)
    assert "For each review finding" in recovered_card.system_prompt
    assert replace(recovered_card, version=1, system_prompt=original.system_prompt) == original
    assert len(registry.list_versions("coder")) == 3

    observe_relay_result(tmp_path, receipt("isolated", space="other"), strict=True)
    other = optimizer.trial("coder", "other")
    assert registry.get_version("coder", other["candidate_version"], include_candidate=True).system_prompt == first_card.system_prompt


def test_legacy_first_receipt_can_resume_without_reusing_legacy_history(tmp_path):
    registry = BotRegistry(tmp_path / "relay.sqlite")
    registry.register(BotCard("coder", "Coder", "Code", "seed"))
    with sqlite3.connect(tmp_path / "reflection.sqlite") as conn:
        conn.execute("""
            CREATE TABLE relay_performance (
                task_id TEXT NOT NULL, role TEXT NOT NULL, version INTEGER NOT NULL, space_id TEXT NOT NULL,
                sample TEXT NOT NULL, PRIMARY KEY (task_id, role, version)
            )
            """)
        for task in ("old-first", "old-later"):
            conn.execute("INSERT INTO relay_performance VALUES (?, 'coder', 1, 'space', ?)",
                         (task, _json(asdict(sample(task, success=False)))))
    observe_relay_result(tmp_path, receipt("old-first"), strict=True)
    optimizer = OptimizationStore(tmp_path)
    assert optimizer.trial("coder", "space")["phase"] == "draft"
    with optimizer._db.write() as conn:
        conn.execute("UPDATE optimization_trials SET phase = 'rolled_back'")
    observe_relay_result(tmp_path, receipt("old-later"), strict=True)
    assert optimizer.trial("coder", "space")["phase"] == "rolled_back"
    observe_relay_result(tmp_path, receipt("current"), strict=True)
    assert optimizer.trial("coder", "space")["phase"] == "draft"


def test_retry_after_registry_proposal_resumes_same_receipt_and_version(tmp_path, monkeypatch):
    registry = BotRegistry(tmp_path / "relay.sqlite")
    registry.register(BotCard("coder", "Coder", "Code", "seed"))
    propose = BotRegistry.propose_version

    def interrupt(self, *args, **kwargs):
        propose(self, *args, **kwargs)
        raise RuntimeError("Interrupted after writing the registry proposal")

    report = receipt("interrupted")
    with monkeypatch.context() as patch:
        patch.setattr(BotRegistry, "propose_version", interrupt)
        with pytest.raises(RuntimeError, match="Interrupted"):
            observe_relay_result(tmp_path, report, strict=True)
    optimizer = OptimizationStore(tmp_path)
    assert optimizer.trial("coder", "space") is None
    assert len(registry.list_versions("coder")) == 2
    observe_relay_result(tmp_path, report, strict=True)
    assert optimizer.trial("coder", "space")["candidate_version"] == 2
    assert len(registry.list_versions("coder")) == 2


@pytest.mark.parametrize("custom_optimization", [True, False])
def test_reflection_supports_injected_stores_with_legacy_public_methods(tmp_path, custom_optimization):
    builtin = SQLiteRuntimeStores(tmp_path)
    builtin.registry().register(BotCard("coder", "Coder", "Code", "seed"))
    ledger = {}
    calls = []
    trial = None

    def record(sample):
        key = (sample.task_id, sample.role, sample.version)
        return ledger.setdefault(key, sample)

    def stage(registry, role, space, *, signal):
        nonlocal trial
        calls.append(("stage", role, space, signal.task_id))
        trial = {"phase": "draft"}
        return trial

    performance = SimpleNamespace(record=record)
    stores = SimpleNamespace(registry=builtin.registry, memory=builtin.memory, performance=lambda: performance)
    if custom_optimization:
        optimizer = SimpleNamespace(
            observe=lambda sample: calls.append(("observe", sample.task_id)),
            trial=lambda role, space: trial,
            stage=stage,
            evaluate_authorized=lambda registry, role, space: calls.append(("evaluate", role, space)),
        )
        stores.optimization = lambda: optimizer

    result = observe_relay_result(tmp_path, receipt("legacy-provider"), strict=True, stores=stores)
    assert result == list(ledger.values()) and len(result) == 1
    if custom_optimization:
        assert calls == [
            ("observe", "legacy-provider"), ("stage", "coder", "space", "legacy-provider"), ("evaluate", "coder", "space"),
        ]
    else:
        assert OptimizationStore(tmp_path).trial("coder", "space")["phase"] == "draft"


def test_canary_origin_null_sample_guard_reviewer_outcomes_replay_429_and_strict_isolation(tmp_path, monkeypatch):
    import json

    from deepheart.runtime.models.model_router import BudgetLimit, BudgetStore, ModelSpec, TokenUsage
    from deepheart.bots.lifecycle.performance import PerformanceStore, record_relay_result
    from deepheart.runtime.storage.store import EffectNotStarted, IndeterminateEffect

    # 1. Canary-origin guard blocks staging when a.sample IS NULL for a canary-assigned task.
    registry = BotRegistry(tmp_path / "relay.sqlite")
    registry.register(BotCard("coder", "Coder", "Code", "baseline", tools=("code",), permissions={"edit"}))
    perf = PerformanceStore(tmp_path / "reflection.sqlite")
    cases = tuple(ReplayCase(f"c-{i}", f"q{i}", "ok") for i in range(3))
    for case in cases:
        perf.record(sample(case.task_id))
    optimizer = OptimizationStore(tmp_path)
    optimizer.stage(registry, "coder", "space")
    trial = optimizer.evaluate(
        registry, "coder", "space", cases, corpus_digest="dig",
        ask=lambda s, q, o: "ok" if s != "baseline" else "wrong",
    )
    assert trial["phase"] == "canary"
    with optimizer._db.write() as conn:
        conn.execute(
            "INSERT INTO optimization_assignments VALUES (?, 'null-canary-task', 1, 'canary', NULL)",
            (trial["id"],),
        )
        conn.execute("UPDATE optimization_trials SET phase = 'rolled_back' WHERE id = ?", (trial["id"],))
    failed_sample = sample("null-canary-task", 1, success=False, reworks=1)
    assert optimizer.observe_and_stage(registry, failed_sample) is True
    with optimizer._db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM optimization_trials WHERE phase = 'draft'").fetchone()[0] == 0

    # 2. Reviewer valid outcomes (rejected/tests_failed) are not reviewer failures.
    budget = BudgetStore(tmp_path / "models.sqlite")
    spec = ModelSpec(
        id="rev-m", name="RevM", provider="p-a", protocol="internal", tier="fast",
        capabilities=frozenset({"tools"}), context_tokens=8192, max_output_tokens=512,
        input_per_million="1", output_per_million="1", priority=1,
    )
    res = budget.reserve('["rev-op", 1]', spec, TokenUsage(10, 10))
    budget.settle(res.id, TokenUsage(5, 5))
    report = {
        "task_id": "rev-task", "space_id": "space", "status": "succeeded", "last_test_returncode": 0,
        "trace": [
            {"role": "reviewer", "bot_version": 1, "number": 1, "outcome": "rejected"},
            {"role": "reviewer", "bot_version": 1, "number": 2, "outcome": "tests_failed"},
        ],
    }
    recorded = record_relay_result(tmp_path, report)
    assert len(recorded) == 1 and recorded[0].failed_hops == 0 and recorded[0].reworks == 0

    # 3. OptimizationStore.replay_with_budget maps BudgetLimit and 429 from model.invoke to EffectNotStarted.
    replay_dir = tmp_path / "replay"
    replay_dir.mkdir()
    cfg = tmp_path / "router.json"
    cfg.write_text(json.dumps({
        "billing": {"currency": "USD"},
        "models": [{
            "id": "rep-m", "name": "rep-m", "provider": "p-a", "protocol": "internal", "tier": "fast",
            "capabilities": ["tools"], "context_tokens": 8192, "max_output_tokens": 512,
            "input_per_million": "1", "output_per_million": "1", "priority": 1,
        }],
    }), encoding="utf-8")
    monkeypatch.setenv("DEEPHEART_MODEL_ROUTER_CONFIG", str(cfg))
    replay_reg = BotRegistry(replay_dir / "relay.sqlite")
    replay_reg.register(BotCard("coder", "Coder", "Code", "baseline", tools=("code",), permissions={"edit"}))
    replay_perf = PerformanceStore(replay_dir / "reflection.sqlite")
    for case in cases:
        replay_perf.record(sample(case.task_id))
    replay_opt = OptimizationStore(replay_dir)
    replay_opt.stage(replay_reg, "coder", "space")
    for exc_obj in (BudgetLimit("cap"), type("Rate429", (RuntimeError,), {"status_code": 429})("429")):
        class FailingModel:
            def invoke(self, *_args, **_kwargs):
                raise exc_obj

        monkeypatch.setattr("deepheart.runtime.models.client.configured_model", lambda **_kw: FailingModel())
        with pytest.raises(EffectNotStarted):
            replay_opt.replay_with_budget(replay_reg, "coder", "space", cases, digest="dig")

    # 4. observe_relay_result isolates IndeterminateEffect per role and finishes second role before re-raising.
    seen_roles = []
    perf_rows = {}
    registry.register(BotCard("analyst", "Analyst", "Analyze", "seed"))
    stores = SimpleNamespace(
        registry=lambda: registry,
        memory=lambda: SQLiteRuntimeStores(tmp_path).memory(),
        performance=lambda: SimpleNamespace(record=lambda s: perf_rows.setdefault((s.role, s.version), s)),
        optimization=lambda: SimpleNamespace(
            observe=lambda s: seen_roles.append(("obs", s.role)),
            trial=lambda r, sp: {"phase": "canary"},
            stage=lambda *_a, **_kw: None,
            evaluate_authorized=lambda _reg, r, _sp: (_ for _ in ()).throw(IndeterminateEffect("indet")) if r == "coder" else seen_roles.append(("eval", r)),
        ),
    )
    multi = {
        "task_id": "multi-role", "space_id": "space", "status": "succeeded", "last_test_returncode": 0,
        "trace": [
            {"role": "coder", "bot_version": 1, "number": 1, "outcome": "candidate"},
            {"role": "analyst", "bot_version": 1, "number": 2, "outcome": "finish"},
        ],
    }
    with pytest.raises(IndeterminateEffect, match="indet"):
        observe_relay_result(tmp_path, multi, stores=stores, strict=True)
    assert ("eval", "analyst") in seen_roles
