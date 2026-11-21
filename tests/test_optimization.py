from fastbot.optimization import OptimizationStore, ReplayCase
from fastbot.performance import PerformanceSample, PerformanceStore, observe_relay_result
from fastbot.registry import BotCard, BotRegistry
from dataclasses import replace


def sample(task, version=1, success=True, reworks=0):
    return PerformanceSample(task, "space", "coder", version, success, 1, reworks, 0 if success else 1,
                             success, None, None, 0)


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
    report = {"task_id": "final", "space_id": "space", "status": "failed", "last_test_returncode": 1,
              "summary": "Sensitive canary string", "trace": [
                  {"role": "coder", "bot_version": 1, "number": 1, "outcome": "rejected", "summary": "Raw source canary"},
              ]}
    assert observe_relay_result(tmp_path, report)[0].test_returncode == 1
    assert observe_relay_result(tmp_path, report)[0].test_returncode == 1
    assert len(PerformanceStore(tmp_path / "reflection.sqlite").samples("coder", "space", 1)) == 1
    trial = OptimizationStore(tmp_path).trial("coder", "space")
    assert trial["phase"] == "draft" and registry.get("coder").version == 1
    assert "canary" not in str(PerformanceStore(tmp_path / "reflection.sqlite").samples("coder", "space", 1))
from concurrent.futures import ThreadPoolExecutor



def test_replaying_prior_performance_sample_preserves_published_evidence(tmp_path):
    import hashlib
    import sqlite3
    from dataclasses import asdict

    from fastbot.memory import MemoryPrincipal, MemoryStore
    from fastbot.performance import record_relay_result
    from fastbot.store import _json

    db = tmp_path / "reflection.sqlite"
    PerformanceStore(db)
    old = asdict(sample("previous"))
    for field in ("settled_usage", "incomplete_usage_operations", "user_corrections"):
        del old[field]
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO relay_performance VALUES (?, ?, ?, ?, ?)", ("previous", "coder", 1, "space", _json(old)))

    memory = MemoryStore(tmp_path / "memory.sqlite")
    principal = MemoryPrincipal("previous", "coder", "space", can_write=True)
    key = "relay:" + hashlib.sha256(_json(["previous", "coder", 1]).encode("utf-8")).hexdigest()
    original = memory.record_runtime_evidence(principal, key, _json(old), source_ref="checkpoint:previous:coder:v1")
    report = {"task_id": "previous", "space_id": "space", "status": "succeeded", "last_test_returncode": 0,
              "trace": [{"role": "coder", "bot_version": 1, "number": 1, "outcome": "approved"}]}
    assert record_relay_result(tmp_path, report) == [sample("previous")]
    assert memory.recent(principal) == [original]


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
            optimizer.observe(sample(task, baseline, success=True, reworks=1))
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
