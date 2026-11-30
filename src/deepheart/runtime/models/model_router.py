from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from deepheart.runtime.storage.store import _json, _SQLite


MODEL_TIERS = ("fast", "workhorse", "reasoning", "vision", "long_context")
MAX_ASSISTANT_MODEL_CANDIDATES = 3
CODING_MODEL_ROLES = frozenset({"coder", "reviewer"})
ASSISTANCE_MODEL_ROLES = frozenset({"analyst"})
_ROLE_MODELS = {"coder": frozenset({"tools"}), "reviewer": frozenset({"tools", "structured"}),
                "analyst": frozenset({"tools"})}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS billing_config (id INTEGER PRIMARY KEY CHECK (id = 1), config TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS model_billing (
    request_id TEXT PRIMARY KEY NOT NULL,
    request TEXT NOT NULL,
    day TEXT NOT NULL,
    month TEXT NOT NULL,
    reserved INTEGER NOT NULL,
    actual INTEGER,
    usage TEXT,
    status TEXT NOT NULL CHECK (status IN ('reserved', 'settled', 'released'))
);
CREATE INDEX IF NOT EXISTS model_billing_day ON model_billing (day);
CREATE INDEX IF NOT EXISTS model_billing_month ON model_billing (month);
-- Match the guarded operation key in the accounting and provider queries.
CREATE INDEX IF NOT EXISTS model_billing_operation_status ON model_billing (
    CASE WHEN json_valid(request_id) THEN json_extract(request_id, '$[0]') END, status
);
CREATE TABLE IF NOT EXISTS model_health (
    model_id TEXT PRIMARY KEY NOT NULL,
    cooling_until REAL NOT NULL
);
"""


class BudgetLimit(RuntimeError):
    """The requested upper bound would exceed a configured spending period."""


class ModelUnavailable(RuntimeError):
    """No enabled model meets the capability, health and scope constraints."""


def acp_model(router: ModelRouter | None, request: ModelRequest, *, fallback: str | None = None) -> str | None:
    """An ACP turn has optional retrospective usage and no enforceable per-turn token ceiling."""
    if router is not None:
        if router.budget.daily is not None or router.budget.monthly is not None:
            raise BudgetLimit("当前 ACP 服务无法在调用前限制费用。启用模型预算时，请为该 Bot 绑定可计费的模型接口。")
        try:
            return router.prepare(request, protocol="acp").spec.name
        except ModelUnavailable:
            # A catalog of other protocols can coexist with a separately bound ACP account.
            # Once ACP entries are declared, their health, capabilities and enabled flags govern the call.
            if request.explicit_model is not None or any(item.protocol == "acp" for item in router.models):
                raise
    elif request.explicit_model is not None:
        raise ModelUnavailable("The task's explicit model requires DEEPHEART_MODEL_ROUTER_CONFIG")
    return fallback


def model_selection(value: Mapping[str, str] | None, roles: Iterable[str]) -> dict[str, dict[str, str]]:
    """Return optional, canonical submission fields without rewriting legacy receipts."""
    if not value:
        return {}
    if not isinstance(value, Mapping) or not value.keys() <= set(roles):
        raise ValueError("Model selections must name a role in this task")
    if any(not isinstance(item, str) or "://" in item or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}", item)
           for item in value.values()):
        raise ValueError("Model selections require configured model IDs")
    return {"model_overrides": dict(value)}


def role_model_requirements(role: str) -> frozenset[str]:
    return _ROLE_MODELS.get(role, frozenset({"tools"}))


def _decimal(value: Decimal | str | int, label: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError(f"Invalid {label}") from error
    if not number.is_finite() or number < 0:
        raise ValueError(f"{label} must be finite and nonnegative")
    return number


@dataclass(frozen=True, slots=True)
class ModelSpec:
    id: str
    name: str
    provider: str
    protocol: str
    tier: str
    capabilities: frozenset[str]
    context_tokens: int
    max_output_tokens: int
    input_per_million: Decimal | str
    output_per_million: Decimal | str
    cached_per_million: Decimal | str | None = None
    cache_write_per_million: Decimal | str | None = None
    priority: int = 0
    enabled: bool = True

    def __post_init__(self) -> None:
        if (not self.id.strip() or not self.name.strip() or not self.provider.strip()
                or self.protocol not in {"codex", "claude", "agy", "acp", "internal"} or self.tier not in MODEL_TIERS):
            raise ValueError("Model ID, provider, protocol and supported tier are required")
        if type(self.context_tokens) is not int or self.context_tokens < 1 or type(self.max_output_tokens) is not int or self.max_output_tokens < 1:
            raise ValueError("Model token limits must be positive integers")
        if isinstance(self.capabilities, str):
            raise ValueError("Specify model capabilities as a list")
        object.__setattr__(self, "capabilities", frozenset(self.capabilities))
        input_rate = _decimal(self.input_per_million, "model input rate")
        output_rate = _decimal(self.output_per_million, "model output rate")
        cache_rate = input_rate if self.cached_per_million is None else _decimal(self.cached_per_million, "cached input rate")
        write_rate = input_rate if self.cache_write_per_million is None else _decimal(self.cache_write_per_million, "cache write rate")
        if cache_rate > input_rate:
            raise ValueError("Cached input rate cannot exceed ordinary input rate")
        object.__setattr__(self, "input_per_million", input_rate)
        object.__setattr__(self, "output_per_million", output_rate)
        object.__setattr__(self, "cached_per_million", cache_rate)
        object.__setattr__(self, "cache_write_per_million", write_rate)

    def charge(self, usage: TokenUsage) -> int:
        amount = _amount(usage, self.input_per_million, self.output_per_million, self.cached_per_million,
                         self.cache_write_per_million)
        return int(amount.to_integral_value(rounding=ROUND_CEILING))

    def upper_bound(self, output_tokens: int) -> TokenUsage:
        written = self.context_tokens if self.cache_write_per_million > self.input_per_million else 0
        return TokenUsage(self.context_tokens, output_tokens, cache_write_tokens=written)


@dataclass(frozen=True, slots=True)
class TokenUsage:
    input_tokens: int
    output_tokens: int
    cached_tokens: int = 0
    cache_write_tokens: int = 0

    def __post_init__(self) -> None:
        counts = (self.input_tokens, self.output_tokens, self.cached_tokens, self.cache_write_tokens)
        if any(type(value) is not int or value < 0 for value in counts) or self.cached_tokens + self.cache_write_tokens > self.input_tokens:
            raise ValueError("Usage needs nonnegative token counts, with cached tokens included in input")


@dataclass(frozen=True, slots=True)
class ModelBill:
    model_id: str | None
    settled_cost: int | None
    unresolved_reserved_cost: int | None


@dataclass(frozen=True, slots=True)
class ModelAccounting:
    settled_cost: int | None
    currency: str | None
    unresolved_bills: int
    settled_usage: TokenUsage | None = None
    incomplete_usage_operations: int | None = None
    bills_by_operation: Mapping[str, tuple[ModelBill, ...]] | None = None


def _billed_model_id(request: str) -> str | None:
    try:
        fields = json.loads(request)
    except (TypeError, ValueError, RecursionError):
        return None
    if isinstance(fields, list) and fields and isinstance(fields[0], str) and fields[0].strip():
        return fields[0]
    return None


def _amount(usage: TokenUsage, input_rate: Decimal, output_rate: Decimal, cache_rate: Decimal, write_rate: Decimal) -> Decimal:
    uncached = usage.input_tokens - usage.cached_tokens - usage.cache_write_tokens
    return (uncached * input_rate + usage.cached_tokens * cache_rate + usage.cache_write_tokens * write_rate
            + usage.output_tokens * output_rate)


@dataclass(frozen=True, slots=True)
class ModelRequest:
    operation_id: str
    role: str
    required: frozenset[str] = frozenset({"tools"})
    tier: str = "workhorse"
    priority: int = 1
    rework: bool = False
    explicit_model: str | None = None
    previous_provider: str | None = None
    min_context: int = 0
    invocation_id: str | None = None

    def __post_init__(self) -> None:
        if not self.operation_id or not self.role or self.tier not in MODEL_TIERS or self.priority not in range(4) or self.min_context < 0:
            raise ValueError("Invalid model routing request")


@dataclass(frozen=True, slots=True)
class BudgetStatus:
    currency: str
    day: str
    month: str
    day_reserved_or_spent: int
    month_reserved_or_spent: int
    daily_limit: int | None
    monthly_limit: int | None


@dataclass(frozen=True, slots=True)
class Reservation:
    id: str
    amount: int
    status: str
    created: bool


class BudgetStore:
    """Account for usage in integer millionths of the configured billing currency."""

    def __init__(
        self, db_path: str | Path, *, timezone: str = "UTC", currency: str = "USD", daily: str | None = None,
        monthly: str | None = None, clock: Callable[[], float] = time.time,
    ) -> None:
        self._db = _SQLite(db_path, _SCHEMA)
        self._zone = ZoneInfo(timezone)
        self._clock = clock
        if len(currency) != 3 or not currency.isascii() or not currency.isalpha() or currency != currency.upper():
            raise ValueError("Billing currency must be a three-letter ISO currency code")
        self.currency = currency
        self.daily = _limit_amount(daily)
        self.monthly = _limit_amount(monthly)
        config = _json([timezone, currency, self.daily, self.monthly])
        with self._db.write() as conn:
            stored = conn.execute("SELECT config FROM billing_config WHERE id = 1").fetchone()
            if stored is None:
                conn.execute("INSERT INTO billing_config VALUES (1, ?)", (config,))
            elif stored["config"] != config:
                raise ValueError("Budget workers must agree on the stored billing timezone, currency and limits")

    def status(self) -> BudgetStatus:
        with self._db.connect() as conn:
            return self._status(conn)

    @staticmethod
    def read_charges(db: Path, operations: Iterable[str]) -> tuple[int | None, str | None, int]:
        """Read past charges without current routing settings or a writable ledger."""
        accounting = BudgetStore.read_accounting(db, operations)
        return accounting.settled_cost, accounting.currency, accounting.unresolved_bills

    @staticmethod
    def read_accounting(db: Path, operations: Iterable[str]) -> ModelAccounting:
        """Read settled usage and charges from the same historical receipts."""
        operations = set(operations)
        if not operations or not db.is_file():
            return ModelAccounting(None, None, 0, incomplete_usage_operations=len(operations))
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.execute("BEGIN")
            config = conn.execute("SELECT config FROM billing_config WHERE id = 1").fetchone()
            if config is None:
                return ModelAccounting(None, None, 0, incomplete_usage_operations=len(operations))
            currency = json.loads(config[0])[1]
            cost, unsettled, settled, missing = 0, 0, 0, 0
            usages = []
            bills_by_operation = {}
            for operation in operations:
                rows = conn.execute(
                    """
                    SELECT request, actual, reserved, usage, status FROM model_billing WHERE status != 'released'
                    AND CASE WHEN json_valid(request_id) THEN json_extract(request_id, '$[0]') END = ?
                    """,
                    (operation,),
                ).fetchall()
                incomplete = not rows
                bills = []
                for request, actual, reserved, usage, status in rows:
                    model_id = _billed_model_id(request)
                    if status == "reserved":
                        bills.append(ModelBill(model_id, None, reserved))
                        unsettled += 1
                        incomplete = True
                        continue
                    bills.append(ModelBill(model_id, actual, None))
                    if actual is not None:
                        cost += actual
                        settled += 1
                    try:
                        counts = json.loads(usage) if usage is not None else None
                        if not isinstance(counts, list) or len(counts) != 4:
                            raise ValueError("Missing settled usage fields")
                        usages.append(TokenUsage(*counts))
                    except (TypeError, ValueError):
                        incomplete = True
                bills_by_operation[operation] = tuple(bills)
                missing += incomplete
        totals = TokenUsage(
            sum(usage.input_tokens for usage in usages), sum(usage.output_tokens for usage in usages),
            sum(usage.cached_tokens for usage in usages), sum(usage.cache_write_tokens for usage in usages),
        ) if usages else None
        return ModelAccounting(cost if settled else None, currency if settled or unsettled else None,
                               unsettled, totals, missing, bills_by_operation)

    def _status(self, conn) -> BudgetStatus:
        day = datetime.fromtimestamp(self._clock(), self._zone).date().isoformat()
        month = day[:7]
        row = conn.execute(
            """
            SELECT COALESCE(SUM(CASE WHEN day = ? THEN COALESCE(actual, reserved) ELSE 0 END), 0) AS daily,
                   COALESCE(SUM(COALESCE(actual, reserved)), 0) AS monthly
            FROM model_billing WHERE month = ? AND status != 'released'
            """,
            (day, month),
        ).fetchone()
        return BudgetStatus(self.currency, day, month, row["daily"], row["monthly"], self.daily, self.monthly)

    def reserve(
        self,
        request_id: str,
        spec: ModelSpec,
        upper_bound: TokenUsage,
        *,
        fingerprint: str = "",
        allow_reopen_released: bool = False,
    ) -> Reservation:
        if not request_id:
            raise ValueError("A budget request ID is required")
        config = _json([spec.id, str(spec.input_per_million), str(spec.output_per_million), str(spec.cached_per_million),
                        str(spec.cache_write_per_million), upper_bound.input_tokens, upper_bound.output_tokens,
                        upper_bound.cached_tokens, upper_bound.cache_write_tokens, fingerprint, spec.provider])
        maximum = spec.charge(upper_bound)
        with self._db.write() as conn:
            stored = conn.execute("SELECT * FROM model_billing WHERE request_id = ?", (request_id,)).fetchone()
            current = self._status(conn)
            if stored is not None:
                if allow_reopen_released and stored["status"] == "released":
                    if not _fits(current, maximum):
                        raise BudgetLimit(f"Model request would exceed the configured {self.currency} budget")
                    conn.execute(
                        """
                        UPDATE model_billing
                        SET request = ?, day = ?, month = ?, reserved = ?, actual = NULL, usage = NULL, status = 'reserved'
                        WHERE request_id = ? AND status = 'released'
                        """,
                        (config, current.day, current.month, maximum, request_id),
                    )
                    return Reservation(request_id, maximum, "reserved", True)
                if stored["request"] != config:
                    raise ValueError("Budget reservation ID already belongs to a different model request")
                return Reservation(request_id, stored["reserved"], stored["status"], False)
            if not _fits(current, maximum):
                raise BudgetLimit(f"Model request would exceed the configured {self.currency} budget")
            conn.execute(
                "INSERT INTO model_billing (request_id, request, day, month, reserved, status) VALUES (?, ?, ?, ?, ?, 'reserved')",
                (request_id, config, current.day, current.month, maximum),
            )
        return Reservation(request_id, maximum, "reserved", True)

    def settle(self, request_id: str, usage: TokenUsage) -> int:
        encoded = _json([usage.input_tokens, usage.output_tokens, usage.cached_tokens, usage.cache_write_tokens])
        with self._db.write() as conn:
            row = self._known_reservation(conn, request_id)
            if row["status"] == "settled":
                if row["usage"] != encoded:
                    raise ValueError("Budget request already settled with different usage")
                return row["actual"]
            if row["status"] != "reserved":
                raise ValueError("Released budget requests cannot be settled")
            _, input_rate, output_rate, cache_rate, write_rate, *_ = json.loads(row["request"])
            amount = _amount(usage, Decimal(input_rate), Decimal(output_rate), Decimal(cache_rate), Decimal(write_rate))
            charge = int(amount.to_integral_value(rounding=ROUND_CEILING))
            conn.execute(
                "UPDATE model_billing SET status = 'settled', actual = ?, usage = ? WHERE request_id = ?",
                (charge, encoded, request_id),
            )
        return charge

    def release(self, request_id: str) -> None:
        """Release a reservation after a trusted dispatch or admission refusal."""
        with self._db.write() as conn:
            row = self._known_reservation(conn, request_id)
            if row["status"] == "settled":
                raise ValueError("A settled model request cannot be released")
            conn.execute("UPDATE model_billing SET status = 'released' WHERE request_id = ?", (request_id,))

    @staticmethod
    def _known_reservation(conn, request_id: str):
        row = conn.execute("SELECT * FROM model_billing WHERE request_id = ?", (request_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown model reservation {request_id!r}")
        return row


def _limit_amount(value: str | None) -> int | None:
    if value is None:
        return None
    return int((_decimal(value, "billing period limit") * 1_000_000).to_integral_value(rounding=ROUND_FLOOR))


def _fits(status: BudgetStatus, amount: int) -> bool:
    return ((status.daily_limit is None or status.day_reserved_or_spent + amount <= status.daily_limit)
            and (status.monthly_limit is None or status.month_reserved_or_spent + amount <= status.monthly_limit))


def is_count_tokens_path(path: str) -> bool:
    """Return True when the upstream HTTP path is a non-generative token counting endpoint."""
    base = path.split("?", 1)[0]
    return base.endswith(":countTokens") or base.endswith("/messages/count_tokens")


@dataclass(frozen=True, slots=True)
class ModelSpend:
    router: ModelRouter
    spec: ModelSpec
    operation_id: str
    invocation_id: str | None = None

    def reserve(
        self,
        sequence: int | str,
        body: bytes,
        *,
        path: str,
        allow_reopen_released: bool = False,
    ) -> tuple[bytes, Reservation]:
        if is_count_tokens_path(path):
            usage_bound = TokenUsage(0, 0)
        else:
            payload = json.loads(body)
            params = payload.setdefault("generationConfig", {}) if self.spec.protocol == "agy" else payload
            cap_key = {"codex": "max_output_tokens", "internal": "max_output_tokens",
                       "claude": "max_tokens", "agy": "maxOutputTokens"}[self.spec.protocol]
            maximum = min(params.get(cap_key, self.spec.max_output_tokens), self.spec.max_output_tokens)
            params[cap_key] = maximum
            body = _json(payload).encode("utf-8")
            usage_bound = self.spec.upper_bound(maximum)
        fingerprint = hashlib.sha256(path.encode("utf-8") + b"\0" + body).hexdigest()
        return body, self.router.budget.reserve(
            _json([self.operation_id, sequence]),
            self.spec,
            usage_bound,
            fingerprint=fingerprint,
            allow_reopen_released=allow_reopen_released,
        )


class ModelRouter:
    def __init__(
        self, models: Iterable[ModelSpec], budget: BudgetStore, *, background_threshold: str = "0.8",
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.models = tuple(models)
        if not self.models or len({model.id for model in self.models}) != len(self.models):
            raise ValueError("At least one distinct configured model is required")
        self.budget = budget
        self._clock = clock
        self._background_threshold = _decimal(background_threshold, "background budget threshold")
        if not 0 < self._background_threshold <= 1:
            raise ValueError("Background budget threshold must be greater than zero and at most one")

    @classmethod
    def from_environment(cls, state_db: Path) -> ModelRouter | None:
        config_path = os.environ.get("DEEPHEART_MODEL_ROUTER_CONFIG")
        if not config_path:
            return None
        with Path(config_path).open(encoding="utf-8") as file:
            config = json.load(file, parse_float=Decimal)
        billing = dict(config["billing"])
        threshold = billing.pop("background_threshold", "0.8")
        return cls((ModelSpec(**model) for model in config["models"]), BudgetStore(state_db, **billing),
                   background_threshold=threshold)

    def _matching(self, request: ModelRequest, protocol: str) -> Iterable[ModelSpec]:
        return (model for model in self.models if (
            model.enabled and model.protocol == protocol and request.required <= model.capabilities
            and model.context_tokens >= request.min_context and (request.explicit_model is None or request.explicit_model == model.id)
        ))

    def validate_selection(self, role: str, model_id: str, protocol: str) -> None:
        request = ModelRequest("submission", role, required=role_model_requirements(role), explicit_model=model_id)
        if next(iter(self._matching(request, protocol)), None) is None:
            raise ValueError(f"Select an enabled configured {protocol} model with the required capabilities for {role}")

    def candidates(self, request: ModelRequest, *, protocol: str) -> tuple[ModelSpec, ...]:
        now = self._clock()
        with self.budget._db.connect() as conn:
            cooling = {row[0] for row in conn.execute("SELECT model_id FROM model_health WHERE cooling_until > ?", (now,))}
        eligible = [model for model in self._matching(request, protocol) if model.id not in cooling]
        if not eligible:
            raise ModelUnavailable(f"No {protocol} model satisfies the {request.role} request")
        budget = self.budget.status()
        if budget.daily_limit == 0 or budget.monthly_limit == 0:
            raise BudgetLimit(f"Model requests are disabled by the configured {budget.currency} budget")
        target = "reasoning" if request.rework else request.tier
        if request.priority == 3 and request.explicit_model is None and self._near_limit(budget):
            target = "fast"
        tiers = tuple(dict.fromkeys((target, "workhorse", "reasoning", "fast", "vision", "long_context")))
        permitted = [model for model in eligible if _fits(budget, model.charge(model.upper_bound(model.max_output_tokens)))]
        if not permitted:
            raise BudgetLimit(f"No matching model fits the configured {budget.currency} budget")
        if request.priority == 3 and request.explicit_model is None and self._near_limit(budget):
            fast_models = [model for model in permitted if model.tier == "fast"]
            if fast_models:
                permitted = fast_models
        return tuple(sorted(permitted, key=lambda model: (
            model.provider == request.previous_provider, tiers.index(model.tier), model.priority,
            model.charge(TokenUsage(max(1, request.min_context), model.max_output_tokens)), model.id,
        )))

    def prepare(self, request: ModelRequest, *, protocol: str) -> ModelSpend:
        return ModelSpend(self, self.candidates(request, protocol=protocol)[0], request.operation_id, request.invocation_id)

    def provider_for(self, operation_id: str) -> str | None:
        """Find the provider associated with a completed usage receipt for this operation."""
        with self.budget._db.connect() as conn:
            row = conn.execute(
                """
                SELECT request FROM model_billing WHERE status IN ('settled', 'reserved')
                AND CASE WHEN json_valid(request_id) THEN json_extract(request_id, '$[0]') END = ?
                ORDER BY rowid DESC LIMIT 1
                """,
                (operation_id,),
            ).fetchone()
        if row is None:
            return None
        request = json.loads(row["request"])
        return request[10] if len(request) > 10 else next(
            (model.provider for model in self.models if model.id == request[0]), None,
        )

    def note_rate_limit(self, model_id: str, *, seconds: float = 60) -> None:
        self._cool_down(model_id, seconds)

    def note_timeout(self, model_id: str) -> None:
        # A failed health write must not replace an unresolved invocation's error.
        with suppress(OSError, sqlite3.Error):
            self._cool_down(model_id, 60)

    def _cool_down(self, model_id: str, seconds: float) -> None:
        if not math.isfinite(seconds) or seconds <= 0 or not any(model.id == model_id for model in self.models):
            raise ValueError("Invalid model cooldown")
        with self.budget._db.write() as conn:
            conn.execute(
                """
                INSERT INTO model_health (model_id, cooling_until) VALUES (?, ?)
                ON CONFLICT(model_id) DO UPDATE SET cooling_until = max(cooling_until, excluded.cooling_until)
                """,
                (model_id, self._clock() + seconds),
            )

    def _near_limit(self, status: BudgetStatus) -> bool:
        return any(limit is not None and used >= limit * self._background_threshold for limit, used in (
            (status.daily_limit, status.day_reserved_or_spent), (status.monthly_limit, status.month_reserved_or_spent),
        ))
