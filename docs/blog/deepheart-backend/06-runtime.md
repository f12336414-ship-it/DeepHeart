# 06 · 谁给模型钥匙，谁管预算？

假设给两个助手同时派活，你的模型账户只剩一小笔预算。它们都先查余额，都觉得钱够，然后同时发出请求。等到账单回来，钱已经多花了。DeepHeart 把预算检查放在发送请求之前，让每次调用先占一个额度。

## 让两个请求争同一份额度

下面只运行 DeepHeart 的本地账本，价格是为了方便心算而设的示例数字。`token` 是模型计量输入输出的单位，不能简单按汉字数来算。[完整脚本](examples/06_budget.py)

```bash
uv run --locked python docs/blog/deepheart-backend/examples/06_budget.py
```

```python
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
```

代码里的 `ModelSpec` 是模型规格卡。这次算账只需关注最后两项费率。输入、输出的示例价格都是每百万 token 1 美元。第一笔按上限预留 100 个 token，对应 0.0001 美元，刚好占满日预算。第二笔因此被拦住。结算时第一笔实际只用了 25 个 token，所以打印 `25`，剩余额度重新可用。把日预算改成 `"0.0002"`，再看第二笔是否还能被拦住。[预算账本和模型路由](../../../src/deepheart/runtime/models/model_router.py)

## 从模型工具到真正的服务，中间还有谁？

拿编码任务举例。`ToolRunner` 启动编码工具，给本棒分配工作区和指定的输入。工具的模型请求经本棒专用连接到控制端网关，再由网关带着配置好的凭据联系上游。**模型路由**负责选哪个模型，**预算账本**负责这一笔付不付得起，**沙箱**负责这个进程能看到哪些文件、使用哪些资源。这三个问题要分别回答。

这些限制也体现在文件上。编码者能编辑自己的工作区，审查者拿到只读候选。审查通过后，控制端还要按发布目标和审批规则核对可以更新哪个 Git 分支。想观察后半段，可以跑项目自带的本地发布练习。它检查获批版本能发布、源仓库保持原样，以及目标变化时发布会被挡住。

```bash
uv run --locked python -m pytest -q tests/test_publication.py::test_publish_uses_approved_tree_without_modifying_source tests/test_publication.py::test_unapproved_and_changed_target_are_rejected
```

这两个用例使用本地测试 Git 仓库。上面的预算程序也只操作临时 SQLite 文件。实际隔离进程依赖 Linux、bubblewrap 和 cgroup v2，部署条件可在项目运行说明中逐项核对。[工具执行器](../../../src/deepheart/capabilities/coding/runner.py) · [模型网关](../../../src/deepheart/runtime/models/gateway.py) · [Linux 沙箱](../../../src/deepheart/runtime/sandbox.py)

[下一篇 · 下次做运费需求，怎么记住规则？](07-memory.md) · [系列目录](README.md)
