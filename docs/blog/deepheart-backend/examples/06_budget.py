from pathlib import Path
from tempfile import TemporaryDirectory

from deepheart.runtime.models.model_router import (
    BudgetLimit, BudgetStore, ModelSpec, TokenUsage,
)

model = ModelSpec(
    id="demo", name="demo", provider="local", protocol="claude",
    tier="workhorse", capabilities=frozenset({"tools"}),
    context_tokens=1000, max_output_tokens=20,
    input_per_million="1", output_per_million="1",
)

with TemporaryDirectory() as directory:
    budget = BudgetStore(Path(directory) / "budget.sqlite", daily="0.0001")
    estimate = TokenUsage(80, 20)
    budget.reserve("first-review", model, estimate)
    try:
        budget.reserve("second-review", model, estimate)
    except BudgetLimit:
        print("第二个请求暂时没有额度")

    actual = budget.settle("first-review", TokenUsage(20, 5))
    print("实际用了", actual, "个百万分之一美元")
