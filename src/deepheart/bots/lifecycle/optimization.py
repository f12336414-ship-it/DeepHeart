from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, replace
from fractions import Fraction
from pathlib import Path

from .performance import PerformanceSample, PerformanceStore
from deepheart.bots.registry import BotCard, BotRegistry, RegistryConflict
from deepheart.runtime.models import client as model_client
from deepheart.runtime.models.model_router import BudgetLimit, ModelRequest, ModelUnavailable
from deepheart.runtime.redaction import redact
from deepheart.runtime.sandbox import ToolBlockedError
from deepheart.runtime.storage.checkpoints import RuntimeStoreProvider, resolve_model_router
from deepheart.runtime.storage.store import EffectNotStarted, EffectStore, _json, _SQLite


_SCHEMA = """
CREATE TABLE IF NOT EXISTS optimization_trials (
    id INTEGER PRIMARY KEY,
    role TEXT NOT NULL,
    space_id TEXT NOT NULL,
    authority_version INTEGER NOT NULL,
    baseline_version INTEGER NOT NULL,
    candidate_version INTEGER NOT NULL,
    phase TEXT NOT NULL CHECK (phase IN ('draft', 'canary', 'promoted', 'rolled_back')),
    replay_receipt TEXT,
    hold_reason TEXT,
    UNIQUE (role, space_id, candidate_version)
);
DROP INDEX IF EXISTS one_live_trial;
CREATE UNIQUE INDEX IF NOT EXISTS one_open_trial ON optimization_trials (role, space_id) WHERE phase IN ('draft', 'canary');
CREATE TABLE IF NOT EXISTS optimization_assignments (
    trial_id INTEGER NOT NULL,
    task_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    phase TEXT NOT NULL,
    sample TEXT,
    PRIMARY KEY (trial_id, task_id)
);
CREATE INDEX IF NOT EXISTS assignment_task ON optimization_assignments(task_id, version);
CREATE INDEX IF NOT EXISTS assignment_cohort ON optimization_assignments(trial_id, version, phase) WHERE sample IS NOT NULL;
CREATE TABLE IF NOT EXISTS optimization_signals (
    role TEXT NOT NULL,
    space_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    PRIMARY KEY (role, space_id, task_id, version)
);
CREATE TABLE IF NOT EXISTS optimization_policies (
    role TEXT NOT NULL,
    space_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    corpus TEXT NOT NULL,
    allowance INTEGER NOT NULL,
    reviewed_by TEXT NOT NULL,
    PRIMARY KEY (role, space_id)
);
"""
_MIN_HISTORY = 3
_CANARY_PERCENT = 10
_WINDOW = 24
_REFINEMENTS = (
    "Before finalizing a decision, check it against the available task evidence. "
    "Review test failures and reviewer feedback before reporting completion. Cite the supporting artifact when available.",
    "On rework, identify the specific failed condition and verify the revised outcome against it before reporting success.",
    "Keep the most recent handoff focused on the remaining requirement, corresponding evidence and the next validation step.",
)
_TEST_FAILURE = (
    "Before reporting completion, reproduce the failing test condition, preserve the failure evidence, and rerun the exact check after the fix."
)
_REVIEW_REWORK = (
    "For each review finding, identify which requirement and artifact it affects. Show how the new change resolves that finding before another handoff."
)
_INCOMPLETE = (
    "If the current evidence cannot support the requested outcome, report the specific remaining requirement and the validation needed to close it."
)


@dataclass(frozen=True, slots=True)
class ReplayCase:
    task_id: str
    prompt: str
    expected: str

    def __post_init__(self) -> None:
        if (any(not isinstance(value, str) for value in (self.task_id, self.prompt, self.expected)) or not self.task_id
                or not self.prompt.strip() or len(self.prompt) > 1600 or not self.expected.strip() or len(self.expected) > 400):
            raise ValueError("Historical replay cases require a task, bounded prompt and exact expected answer")


class OptimizationStore:
    """Project-scoped evaluation, trial assignments and release decisions."""

    def __init__(self, state_dir: Path, *, stores: RuntimeStoreProvider | None = None) -> None:
        self._state_dir = state_dir.resolve()
        self._stores = stores
        self._db = _SQLite(self._state_dir / "optimization.sqlite", _SCHEMA)
        with self._db.write() as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(optimization_trials)")}
            if "authority_version" not in columns:
                conn.execute("ALTER TABLE optimization_trials ADD COLUMN authority_version INTEGER NOT NULL DEFAULT 0")
                conn.execute("UPDATE optimization_trials SET authority_version = baseline_version")
            if "hold_reason" not in columns:
                conn.execute("ALTER TABLE optimization_trials ADD COLUMN hold_reason TEXT")

    def _effects(self) -> EffectStore:
        return self._stores.effects() if self._stores is not None else EffectStore(self._state_dir / "relay.sqlite")

    def _performance(self) -> PerformanceStore:
        if self._stores is not None and callable(getattr(self._stores, "performance", None)):
            return self._stores.performance()
        return PerformanceStore(self._state_dir / "reflection.sqlite")

    def trial(self, role: str, space: str) -> dict | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM optimization_trials WHERE role = ? AND space_id = ? ORDER BY id DESC LIMIT 1",
                (role, space),
            ).fetchone()
        return dict(row) if row else None

    def trials_for_role(self, role: str, *, limit: int = 10) -> list[dict]:
        """List recent project-scoped optimization trials for one role."""
        with self._db.connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM optimization_trials WHERE role = ? ORDER BY id DESC LIMIT ?",
                    (role, max(1, min(int(limit), 50))),
                )
            ]

    def protected_roles(self) -> set[str]:
        with self._db.connect() as conn:
            return {row["role"] for row in conn.execute("SELECT DISTINCT role FROM optimization_trials WHERE phase IN ('draft', 'canary', 'promoted')")}

    def stage(self, registry: BotRegistry, role: str, space: str, *, signal: PerformanceSample | None = None) -> dict:
        with self._db.write() as conn:
            current = registry.get(role)
            base = _stable_version(conn, role, space, current.version)
            return self._stage(conn, registry, current, space, base, signal)

    def _stage(
        self, conn: sqlite3.Connection, registry: BotRegistry, current: BotCard, space: str, base: int,
        signal: PerformanceSample | None,
    ) -> dict:
        role = current.bot_id
        existing = conn.execute(
            "SELECT * FROM optimization_trials WHERE role = ? AND space_id = ? AND phase IN ('draft', 'canary')",
            (role, space),
        ).fetchone()
        if existing and existing["authority_version"] == current.version and existing["baseline_version"] == base:
            return dict(existing)
        prior = conn.execute("SELECT COALESCE(MAX(id), 0) FROM optimization_trials WHERE role = ? AND space_id = ?",
                             (role, space)).fetchone()[0]
        card = registry.get_version(role, base, include_candidate=True)
        rejected = {
            replace(registry.get_version(role, row["candidate_version"], include_candidate=True), version=base)
            for row in conn.execute(
                "SELECT candidate_version FROM optimization_trials WHERE role = ? AND space_id = ? AND phase = 'rolled_back'",
                (role, space),
            )
        }
        for refinement in _suggestions(signal):
            if refinement in card.system_prompt:
                continue
            candidate = replace(card, system_prompt=card.system_prompt + "\n\n" + refinement)
            if candidate not in rejected:
                break
        else:
            raise RegistryConflict("The automatic prompt refinements have already been evaluated for this recipe")
        staged = registry.propose_version(
            candidate, expected_version=current.version,
            operation_id="optimization/" + _digest(_json([role, space, current.version, base, prior, refinement])),
        )
        if existing:
            conn.execute("UPDATE optimization_trials SET phase = 'rolled_back' WHERE id = ?", (existing["id"],))
        row = conn.execute(
            """
            INSERT INTO optimization_trials (role, space_id, authority_version, baseline_version, candidate_version, phase)
            VALUES (?, ?, ?, ?, ?, 'draft') RETURNING *
            """,
            (role, space, current.version, base, staged.card.version),
        ).fetchone()
        return dict(row)

    def evaluate(
        self, registry: BotRegistry, role: str, space: str, cases: Iterable[ReplayCase], *, corpus_digest: str,
        ask: Callable[[str, str, str], str],
    ) -> dict:
        """Replay an approved project corpus against baseline and candidate prompts."""
        cases = tuple(cases)
        if len(cases) > 20:
            raise ValueError("A replay may contain at most 20 approved historical cases")
        trial = self.trial(role, space)
        if trial is None:
            raise RegistryConflict("Stage a candidate before replay")
        if trial["phase"] != "draft":
            return trial
        ids = {case.task_id for case in cases}
        if len(ids) < _MIN_HISTORY or len(ids) != len(cases):
            return {**trial, "reason": "insufficient_distinct_cases"}
        if not self._performance().contains_tasks(role, space, ids):
            raise PermissionError("Every replay case must refer to a verified historical task in this project")
        baseline = registry.get_version(role, trial["baseline_version"], include_candidate=True)
        candidate = registry.get_version(role, trial["candidate_version"], include_candidate=True)
        evidence = []
        effects = self._effects()
        for case in cases:
            answers = []
            for version in (baseline, candidate):
                operation = _json(["replay", trial["id"], corpus_digest, case.task_id, version.version])
                request = {"corpus": corpus_digest, "task_id": case.task_id, "version": version.version,
                           "digest": _digest(_json([case.prompt, case.expected, version.system_prompt]))}
                correct = effects.execute(
                    operation, request,
                    lambda op: _normal(ask(version.system_prompt, case.prompt, op)) == _normal(case.expected),
                )
                answers.append(correct)
            evidence.append({"task": case.task_id, "baseline": answers[0], "candidate": answers[1]})
        receipt = _json({"corpus": corpus_digest, "comparisons": evidence})
        better = sum(row["candidate"] for row in evidence) > sum(row["baseline"] for row in evidence)
        worse = any(row["baseline"] and not row["candidate"] for row in evidence)
        target = "canary" if better and not worse else "draft"
        with self._db.write() as conn:
            active = _promoted(conn, role, space, trial["authority_version"])
            if (active["candidate_version"] if active else trial["authority_version"]) != trial["baseline_version"]:
                return {**trial, "reason": "baseline_changed"}
            row = conn.execute(
                "UPDATE optimization_trials SET phase = ?, replay_receipt = ?, hold_reason = ? WHERE id = ? AND phase = 'draft' RETURNING *",
                (target, receipt, None if target == "canary" else "no_measured_improvement", trial["id"]),
            ).fetchone()
        return dict(row) if row else self.trial(role, space)

    def authorize_corpus(
        self, role: str, space: str, corpus: bytes, *, digest: str, allowance: int, reviewer: str,
    ) -> None:
        cases = corpus_cases(corpus, digest)
        if type(allowance) is not int or not 0 < allowance < 2**63 or not reviewer.strip():
            raise ValueError("A positive evaluation allowance and reviewer are required")
        ids = {case.task_id for case in cases}
        if len(ids) < _MIN_HISTORY or len(ids) != len(cases):
            raise ValueError("Use at least three distinct historical cases")
        if not self._performance().contains_tasks(role, space, ids):
            raise PermissionError("The approved corpus contains cases outside this project's verified history")
        with self._db.write() as conn:
            conn.execute("""
                INSERT INTO optimization_policies VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(role, space_id)
                DO UPDATE SET digest = excluded.digest, corpus = excluded.corpus, allowance = excluded.allowance,
                              reviewed_by = excluded.reviewed_by
                """, (role, space, digest, corpus.decode("utf-8"), allowance, reviewer))

    def evaluate_authorized(self, registry: BotRegistry, role: str, space: str) -> dict | None:
        trial = self.trial(role, space)
        if trial is None or trial["phase"] != "draft":
            return trial
        with self._db.connect() as conn:
            policy = conn.execute("SELECT * FROM optimization_policies WHERE role = ? AND space_id = ?", (role, space)).fetchone()
        if policy is None:
            return self._hold(trial, "historical_corpus_not_authorized")
        if trial["replay_receipt"] and json.loads(trial["replay_receipt"])["corpus"] == policy["digest"]:
            return trial
        cases = corpus_cases(policy["corpus"].encode("utf-8"), policy["digest"])
        try:
            return self.replay_with_budget(registry, role, space, cases, digest=policy["digest"], allowance=policy["allowance"])
        except EffectNotStarted:
            return self._hold(trial, "model_or_evaluation_budget_not_available")

    def _hold(self, trial: dict, reason: str) -> dict:
        with self._db.write() as conn:
            conn.execute("UPDATE optimization_trials SET hold_reason = ? WHERE id = ? AND phase = 'draft'", (reason, trial["id"]))
        return self.trial(trial["role"], trial["space_id"])

    def replay_with_budget(
        self, registry: BotRegistry, role: str, space: str, cases: tuple[ReplayCase, ...], *, digest: str,
        allowance: int | None = None,
    ) -> dict:
        trial = self.trial(role, space)
        if trial is None:
            raise RegistryConflict("Stage a candidate before replay")
        selection_id = _json(["replay-model", trial["id"], digest])
        effects = self._effects()
        router = resolve_model_router(self._state_dir, self._stores)
        if router is None:
            return self._hold(trial, "billing_not_configured")

        def select(_: str) -> str:
            try:
                models = router.candidates(ModelRequest(selection_id, "replay", frozenset(), tier="fast", priority=3), protocol="internal")
                chosen = next((model for model in models if allowance is None or (
                    model.charge(model.upper_bound(model.max_output_tokens)) * 2 * len(cases) <= allowance
                )), None)
                if chosen is None:
                    raise EffectNotStarted("Replay would exceed the authorized project allowance")
                return chosen.id
            except (BudgetLimit, ModelUnavailable) as exc:
                raise EffectNotStarted(str(exc)) from exc

        def ask(system: str, prompt: str, operation_id: str) -> str:
            model_id = effects.execute(selection_id, {}, select, reconcile=select)
            spec = next((model for model in router.models if model.id == model_id), None)
            if spec is None or (allowance is not None and spec.charge(spec.upper_bound(spec.max_output_tokens)) * 2 * len(cases) > allowance):
                raise EffectNotStarted("The bound replay model no longer fits the authorized allowance")
            try:
                model = model_client.configured_model(
                    router=router, routing=ModelRequest(operation_id, "replay", frozenset(), tier="fast", priority=3, explicit_model=model_id),
                )
            except (BudgetLimit, ModelUnavailable, ToolBlockedError) as exc:
                raise EffectNotStarted(str(exc)) from exc
            try:
                answer = model.invoke([{"role": "system", "content": system}, {"role": "user", "content": redact(prompt)}])
            except Exception as exc:
                if isinstance(exc, BudgetLimit) or getattr(exc, "status_code", None) == 429:
                    raise EffectNotStarted(str(exc)) from exc
                raise
            return answer.text

        return self.evaluate(registry, role, space, cases, corpus_digest=digest, ask=ask)

    def assign(self, role: str, space: str, task: str, *, default: int) -> int:
        with self._db.write() as conn:
            active = _promoted(conn, role, space, default)
            baseline = active["candidate_version"] if active else default
            trial = conn.execute(
                """
                SELECT * FROM optimization_trials WHERE role = ? AND space_id = ? AND authority_version = ?
                AND baseline_version = ? AND phase = 'canary'
                """,
                (role, space, default, baseline),
            ).fetchone()
            chosen = baseline
            if trial is not None and task not in _evaluated_tasks(trial["replay_receipt"]):
                bucket = int(_digest(_json([space, role, task, trial["id"]]))[:8], 16) % 100
                chosen = trial["candidate_version"] if bucket < _CANARY_PERCENT else baseline
                chosen = _assign(conn, trial, task, chosen)
            if active is not None and chosen == baseline and task not in _evaluated_tasks(active["replay_receipt"]):
                _assign(conn, active, task, chosen)
            return chosen

    def observe(self, sample: PerformanceSample) -> None:
        """Advance assigned cohorts from a finalized task result."""
        self._observe(sample)

    def observe_and_stage(self, registry: BotRegistry, sample: PerformanceSample) -> bool:
        """Process a reflection receipt atomically when both stores support tracking."""
        # Subclasses may already customize either legacy operation.
        if type(self).observe is not OptimizationStore.observe or type(self).stage is not OptimizationStore.stage:
            return False
        if sample.succeeded_for_role and not sample.reworks:
            self.observe(sample)
            return True
        eligibility = getattr(self._performance(), "optimization_eligibility", None)
        if not callable(eligibility):
            return False
        self._observe(sample, registry=registry, tracked=eligibility(sample))
        return True

    def _observe(
        self, sample: PerformanceSample, *, registry: BotRegistry | None = None,
        tracked: bool | None = None,
    ) -> None:
        with self._db.write() as conn:
            if tracked is not None and not conn.execute(
                "INSERT INTO optimization_signals VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                (sample.role, sample.space_id, sample.task_id, sample.version),
            ).rowcount:
                return
            trials = conn.execute(
                """
                SELECT t.* FROM optimization_assignments a JOIN optimization_trials t ON t.id = a.trial_id
                WHERE t.role = ? AND t.space_id = ? AND a.task_id = ? AND a.version = ? AND a.sample IS NULL
                    AND t.phase IN ('canary', 'promoted') ORDER BY t.id DESC LIMIT 2
                """,
                (sample.role, sample.space_id, sample.task_id, sample.version),
            ).fetchall()
            for trial in trials:
                conn.execute("UPDATE optimization_assignments SET sample = ? WHERE trial_id = ? AND task_id = ?",
                             (_json(asdict(sample)), trial["id"], sample.task_id))
                _consider_release(conn, trial)
            if registry is None or tracked is None:
                return
            if conn.execute("""
                SELECT 1 FROM optimization_assignments a JOIN optimization_trials t ON t.id = a.trial_id
                WHERE a.task_id = ? AND a.version = ? AND t.role = ? AND t.space_id = ?
                    AND a.phase = 'canary' LIMIT 1
                """, (sample.task_id, sample.version, sample.role, sample.space_id)).fetchone():
                return
            if not tracked and conn.execute(
                "SELECT 1 FROM optimization_trials WHERE role = ? AND space_id = ? LIMIT 1",
                (sample.role, sample.space_id),
            ).fetchone():
                return  # Resume an old first draft only when the project has no trial history.
            try:
                current = registry.get(sample.role)
                base = _stable_version(conn, sample.role, sample.space_id, current.version)
                if current.lifecycle == "persistent" and sample.version == base:
                    self._stage(conn, registry, current, sample.space_id, base, sample)
            except (KeyError, RegistryConflict):
                pass


def _promoted(conn, role: str, space: str, authority: int):
    return conn.execute("""
        SELECT * FROM optimization_trials WHERE role = ? AND space_id = ? AND authority_version = ? AND phase = 'promoted'
        ORDER BY id DESC LIMIT 1
        """, (role, space, authority)).fetchone()


def _stable_version(conn: sqlite3.Connection, role: str, space: str, authority: int) -> int:
    active = _promoted(conn, role, space, authority)
    return active["candidate_version"] if active else authority


def _assign(conn, trial, task: str, version: int) -> int:
    existing = conn.execute("SELECT version FROM optimization_assignments WHERE trial_id = ? AND task_id = ?",
                            (trial["id"], task)).fetchone()
    if existing is not None:
        return existing["version"]
    conn.execute("INSERT INTO optimization_assignments VALUES (?, ?, ?, ?, NULL)",
                 (trial["id"], task, version, trial["phase"]))
    return version


def _cohort(conn, trial_id: int, version: int, phase: str) -> list[PerformanceSample]:
    rows = conn.execute("""
        SELECT sample FROM optimization_assignments WHERE trial_id = ? AND version = ? AND phase = ? AND sample IS NOT NULL
        ORDER BY rowid DESC LIMIT ?
        """, (trial_id, version, phase, _WINDOW))
    return [PerformanceSample(**json.loads(row["sample"])) for row in rows]


def _consider_release(conn, trial) -> None:
    active = _promoted(conn, trial["role"], trial["space_id"], trial["authority_version"])
    if trial["phase"] == "promoted" and (active is None or active["id"] != trial["id"]):
        return
    if trial["phase"] == "canary" and trial["baseline_version"] != (active["candidate_version"] if active else trial["authority_version"]):
        return
    control = _cohort(conn, trial["id"], trial["baseline_version"], "canary")
    candidate = _cohort(conn, trial["id"], trial["candidate_version"], trial["phase"])
    if min(len(control), len(candidate)) < _MIN_HISTORY:
        return
    before, after = _score(control), _score(candidate)
    priced = control + candidate
    if (
        all(sample.settled_cost_complete is True and sample.settled_cost is not None and sample.currency
            and not sample.unresolved_bills for sample in priced)
        and len({sample.currency for sample in priced}) == 1
    ):
        before += (Fraction(-sum(sample.settled_cost for sample in control), len(control)),)
        after += (Fraction(-sum(sample.settled_cost for sample in candidate), len(candidate)),)
    if any(new < old for old, new in zip(before, after)):
        state = "rolled_back"
    elif trial["phase"] == "canary" and any(new > old for old, new in zip(before, after)):
        state = "promoted"
    else:
        return
    conn.execute("UPDATE optimization_trials SET phase = ? WHERE id = ? AND phase = ?", (state, trial["id"], trial["phase"]))
    if state == "rolled_back" and trial["phase"] == "promoted":
        conn.execute("""
            UPDATE optimization_trials SET phase = 'rolled_back'
            WHERE role = ? AND space_id = ? AND baseline_version = ? AND phase IN ('draft', 'canary')
            """, (trial["role"], trial["space_id"], trial["candidate_version"]))


def _score(samples: list[PerformanceSample]) -> tuple[Fraction, Fraction]:
    success = Fraction(sum(sample.succeeded_for_role for sample in samples), len(samples))
    rework = Fraction(-sum(sample.reworks for sample in samples), len(samples))
    return success, rework


def _evaluated_tasks(receipt: str) -> set[str]:
    return {row["task"] for row in json.loads(receipt)["comparisons"]}


def _normal(answer: str) -> str:
    return " ".join(answer.casefold().split())


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _suggestions(signal: PerformanceSample | None) -> tuple[str, ...]:
    if signal is None:
        return _REFINEMENTS
    if signal.test_returncode not in {None, 0}:
        return (_TEST_FAILURE, _REVIEW_REWORK, _INCOMPLETE, *_REFINEMENTS)
    if signal.reworks:
        return (_REVIEW_REWORK, _TEST_FAILURE, _INCOMPLETE, *_REFINEMENTS)
    return (_INCOMPLETE, _TEST_FAILURE, _REVIEW_REWORK, *_REFINEMENTS)


def corpus_cases(corpus: bytes, digest: str) -> tuple[ReplayCase, ...]:
    if len(corpus) > 65_536 or hashlib.sha256(corpus).hexdigest() != digest:
        raise PermissionError("Historical corpus does not match its authorized digest or size")
    data = json.loads(corpus)
    if not isinstance(data, list) or len(data) > 20 or any(
        not isinstance(item, dict) or set(item) != {"task_id", "prompt", "expected"} for item in data
    ):
        raise ValueError("Use up to twenty historical task IDs, prompts and exact expected answers")
    return tuple(ReplayCase(**item) for item in data)
