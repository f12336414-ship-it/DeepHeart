# 05 · 停电后，做过的事还算数吗？

接着上一章想。审查服务已经回答“通过”，Worker 刚准备把任务标成完成，进程退出了。重启后如果再问一次，就可能多付一次钱，还可能得到另一份意见。

DeepHeart 保存两种信息。**检查点**记“任务走到哪一步”，例如下一棒该给审查者。**操作回执**记“这一笔具体调用返回了什么”。引擎从检查点回到审查步骤时，可以先查回执。

## 把数据库关掉重开，再提交同一笔操作

[完整示例](examples/05_recovery.py)

```bash
uv run --locked python docs/blog/deepheart-backend/examples/05_recovery.py
```

```python
from pathlib import Path
from tempfile import TemporaryDirectory

from deepheart.runtime.storage.store import EffectConflict, EffectStore

calls = []

def review(operation_id):
    calls.append(operation_id)
    return {"decision": "approve"}

with TemporaryDirectory() as directory:
    db = Path(directory) / "receipts.sqlite"
    operation = "shipping/review/2"
    request = {"tree": "teaching-version-2"}

    first = EffectStore(db).execute(operation, request, review)
    again = EffectStore(db).execute(operation, request, review)
    print(first["decision"], again["decision"], len(calls))

    try:
        EffectStore(db).execute(operation, {"tree": "version-3"}, review)
    except EffectConflict:
        print("同一个回执号不能拿来审另一版")
```

前两个结果都是 `approve`，最后的次数是 `1`。第二个 `EffectStore` 是新对象，两次之间共享的是磁盘上的记录。最后那次故意换了文件版本，因此旧回执号触发了冲突。例子中的版本字符串只为方便阅读，真实接力使用 Git 文件树编号。

## 如果连回执都没来得及写呢？

想象控制端已经发出了请求，外部服务可能做完了，连接却断了。这时只有一条“已开始”的记录。贸然再发一次，有可能把同一项操作执行两次。`EffectStore.execute` 根据能查到的事实选择下一步。

| 能查到的事实 | 恢复时怎样处理 |
| --- | --- |
| 相同操作已经完成，回执已落盘 | 直接读回已保存的结果 |
| 工具明确报告还没启动 | 可以重新尝试这一步 |
| 已经开始，外部结果未知 | 有核对方法时先核对，否则暂停并保留现场 |

可以把下面两个用例连起来跑。第一个模拟编码工具启动后丢了结果，第二个模拟测试工具尚未启动就失败。你会看到两个用例都通过，但它们要求的恢复行为正好不同。

```bash
uv run --locked python -m pytest -q tests/test_relay.py::test_unknown_external_result_never_replays_coder tests/test_relay.py::test_known_prelaunch_failure_can_retry_without_repeating_completed_code
```

以后查一次“任务为什么停了”，先找这笔操作的回执。看到“结果未知”时，需要去外部服务核对它究竟有没有执行。[回执实现](../../../src/deepheart/runtime/storage/store.py) · [恢复用例](../../../tests/test_relay.py)

[下一篇 · 谁给模型钥匙，谁管预算？](06-runtime.md) · [系列目录](README.md)
