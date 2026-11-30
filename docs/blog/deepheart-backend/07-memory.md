# 07 · 下次做运费需求，怎么记住这条规则？

自提柜运费的需求做完一周后，商店又提出一个要求，希望给订单导出表加一列运费。如果费率只存在于上次编码的聊天记录里，新任务就得重新猜一遍。如果把费率写成所有项目通用的规则，又可能把甲商店的价格算给乙商店。

DeepHeart 给规则标明适用范围。`MemoryPrincipal` 可以读作“这次来查记忆的人是谁”，里面带着任务、角色和项目标识。实际运行时，这个身份由控制端根据任务创建。

## 写入一次，换两个项目来查

[完整示例](examples/07_memory.py)

```bash
uv run --locked python docs/blog/deepheart-backend/examples/07_memory.py
```

```python
from pathlib import Path
from tempfile import TemporaryDirectory

from deepheart.memory import MemoryPrincipal, MemoryStore

with TemporaryDirectory() as directory:
    store = MemoryStore(Path(directory) / "memory.sqlite")
    store.put_rule(
        "locker-fee", "订单未满 5000 分，自提柜运费收 125 分。",
        scope="space", space_id="shop-a",
        verifier="operator", source_ref="shipping-rule-1",
    )

    for shop in ("shop-a", "shop-b"):
        reader = MemoryPrincipal("export-orders", "coder", shop)
        rules = store.get_rules(reader)
        print(shop, [rule["text"] for rule in rules])
```

`shop-a` 会读到那句费率规定，`shop-b` 会得到空列表 `[]`。实验从空库开始，因此没有额外的全局规则。试着保持 `shop-a`、只把角色从 `coder` 改成 `reviewer`，仍然能读到同一条规则。它归属于商店项目，两个角色都需要照它办事。

这里调用的是控制端写规则的方法。实际任务中的助手可以按授权读取规则或留下待核验的候选记录。候选要带着依据经过确认，才能作为已确认记忆使用。[记忆读写与作用域](../../../src/deepheart/memory/memory.py) · [授权的 MCP 工具接口](../../../src/deepheart/memory/memory_mcp.py)

## 一条规则和一份技能，分别存什么？

“未满 5000 分收 125 分”回答**按什么标准判断**，适合放项目规则。“先找账单里的配送方式，再检查 4999、5000、5001 三个金额，最后列出差异订单”回答**这类工作怎么做**，可以整理成一份 `SKILL.md`。

DeepHeart 支持在一次成功的只读分析任务后，由人发起 `skillify`，把方法整理成草稿。审阅并签核后，后续受授权角色才能加载相应文档。第一章只排了一张单，不能直接拿那张单当成功样例。下面这个现成测试会自行建好所需任务，再覆盖从起草到加载的过程。

```bash
uv run --locked python -m pytest -q tests/test_skillify.py::test_explicit_draft_needs_operator_approval_before_the_next_task_loads_it
```

下次费率改动时，更新项目规则就够了。核对方法改进时，再更新并审阅技能文档。两者可以独立变化。[技能命令入口](../../../src/deepheart/entrypoints/skillify.py) · [技能目录如何验证文档](../../../src/deepheart/bots/skills/skill_catalog.py)

[下一篇 · 网页和命令行看到的是同一张单吗？](08-http.md) · [系列目录](README.md)
