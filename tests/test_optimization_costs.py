import json
import sqlite3

import pytest

from deepheart.bots.lifecycle.optimization import OptimizationStore, ReplayCase
from deepheart.bots.lifecycle.performance import PerformanceSample, PerformanceStore
from deepheart.bots.registry import BotCard, BotRegistry
from deepheart.runtime.models.model_router import BudgetStore, ModelSpec, TokenUsage
from deepheart.runtime.storage.store import _json
from deepheart.workflows.reflection import observe_relay_result


def _canary(state):
    registry = BotRegistry(state / "relay.sqlite")
    registry.register(BotCard("coder", "Coder", "Code", "baseline"))
    optimizer = OptimizationStore(state)
    draft = optimizer.stage(registry, "coder", "space")
    candidate = draft["candidate_version"]
    candidate_prompt = registry.get_version("coder", candidate, include_candidate=True).system_prompt
    history = PerformanceStore(state / "reflection.sqlite")
    cases = tuple(ReplayCase(f"history-{i}", f"case {i}", "correct") for i in range(3))
    for case in cases:
        history.record(PerformanceSample(case.task_id, "space", "coder", 1, True, 1, 0, 0, True, None, None, 0))
    assert optimizer.evaluate(
        registry, "coder", "space", cases, corpus_digest="fixture",
        ask=lambda prompt, case, _: "correct" if prompt == candidate_prompt or case.endswith("0") else "incorrect",
    )["phase"] == "canary"
    cohorts = {1: [], candidate: []}
    for i in range(300):
        task = f"canary-{i}"
        version = optimizer.assign("coder", "space", task, default=1)
        if len(cohorts[version]) < 3:
            cohorts[version].append(task)
        if all(len(tasks) == 3 for tasks in cohorts.values()):
            return optimizer, candidate, cohorts
    pytest.fail("The fixture could not create both canary cohorts")


def _observe_cohorts(state, candidate, cohorts, *, missing=None, incomplete_version=None, candidate_cost=100,
                     candidate_quality=True, legacy_baseline=False):
    path = state / "models.sqlite"
    budget = BudgetStore(path)
    model = ModelSpec("model", "Model", "provider", "internal", "workhorse", frozenset({"tools"}), 1024, 32, "1", "1")
    samples = {}
    for version, tasks in cohorts.items():
        for task in tasks:
            for hop in (1, 2):
                if (missing, version, hop) == ("operation", incomplete_version, 2):
                    continue
                operation = json.dumps([task, hop, "code"], ensure_ascii=False)
                request = _json([operation, 0])
                budget.reserve(request, model, TokenUsage(100, 0))
                if (missing, version, hop) == ("released", incomplete_version, 2):
                    budget.release(request)
                    continue
                cost = candidate_cost if version == candidate else 100
                budget.settle(request, TokenUsage(cost, 0))
                if version == incomplete_version and missing in {"actual", "usage"} and hop == 2:
                    with sqlite3.connect(path) as conn:
                        if missing == "actual":
                            conn.execute("UPDATE model_billing SET actual = NULL WHERE request_id = ?", (request,))
                        else:
                            conn.execute("UPDATE model_billing SET usage = NULL WHERE request_id = ?", (request,))
            succeeded = version != candidate or candidate_quality
            report = {"task_id": task, "space_id": "space", "status": "succeeded" if succeeded else "failed",
                      "trace": [{"role": "coder", "bot_version": version, "number": 1, "outcome": "candidate"},
                                {"role": "coder", "bot_version": version, "number": 2,
                                 "outcome": "approved" if succeeded else "rejected"}]}
            samples[version] = observe_relay_result(state, report, strict=True)[0]
            if legacy_baseline and version == 1:
                with sqlite3.connect(state / "optimization.sqlite") as conn:
                    conn.execute("UPDATE optimization_assignments SET sample = json_remove(sample, '$.settled_cost_complete') "
                                 "WHERE task_id = ?", (task,))
    return samples


@pytest.mark.parametrize("missing", ["operation", "actual", "released"])
@pytest.mark.parametrize("partial_side", ["baseline", "candidate"])
def test_partial_cost_cannot_promote_or_roll_back_canary(tmp_path, missing, partial_side):
    optimizer, candidate, cohorts = _canary(tmp_path)
    partial = 1 if partial_side == "baseline" else candidate
    samples = _observe_cohorts(tmp_path, candidate, cohorts, missing=missing, incomplete_version=partial)
    assert optimizer.trial("coder", "space")["phase"] == "canary"
    assert samples[partial].settled_cost == 100 and samples[partial].unresolved_bills == 0
    assert samples[partial].settled_cost_complete is False


def test_known_cost_can_promote_even_when_usage_is_incomplete(tmp_path):
    optimizer, candidate, cohorts = _canary(tmp_path)
    samples = _observe_cohorts(tmp_path, candidate, cohorts, missing="usage", incomplete_version=candidate, candidate_cost=50)
    assert optimizer.trial("coder", "space")["phase"] == "promoted"
    assert samples[candidate].incomplete_usage_operations == 1
    assert samples[candidate].settled_cost_complete is True


def test_legacy_priced_samples_without_coverage_evidence_are_quality_only(tmp_path):
    optimizer, candidate, cohorts = _canary(tmp_path)
    _observe_cohorts(tmp_path, candidate, cohorts, candidate_cost=50, legacy_baseline=True)
    assert optimizer.trial("coder", "space")["phase"] == "canary"


def test_incomplete_cost_does_not_disable_quality_rollback(tmp_path):
    optimizer, candidate, cohorts = _canary(tmp_path)
    _observe_cohorts(tmp_path, candidate, cohorts, missing="operation", incomplete_version=1, candidate_quality=False)
    assert optimizer.trial("coder", "space")["phase"] == "rolled_back"
