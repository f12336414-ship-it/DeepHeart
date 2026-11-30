# 02 · 两个 Worker，谁有权交卷？

假设小林领了“整理运费说明”，做到一半电脑休眠。小陈接手并完成。小林醒来以后，手里的老结果还能盖掉小陈的结果吗？后端靠一个有有效期的领取凭证解决这件事，代码把它叫作 **lease**，也就是租约。

## 把十秒钟拨过去

下面用真正的 `TaskQueue`，只把时钟换成自己能控制的数字。这样不用在电脑旁等十秒。两个 Worker 用不同名字，访问同一个队列。[完整示例](examples/02_worker.py)

```bash
uv run --locked python docs/blog/deepheart-backend/examples/02_worker.py
```

```python
from pathlib import Path
from tempfile import TemporaryDirectory

from deepheart.scheduling.scheduler import LeaseLost, TaskQueue

with TemporaryDirectory() as directory:
    now = 1000
    queue = TaskQueue(Path(directory) / "queue.sqlite", clock=lambda: now)
    queue.submit({"request": "整理运费说明"}, task_id="shipping-note", pool="light")

    first = queue.claim("lin", pool="light", lease_seconds=10)
    assert first is not None
    print("小林领单", first.task.status)
    assert queue.claim("chen", pool="light") is None

    now += 11
    second = queue.claim("chen", pool="light", lease_seconds=10)
    assert second is not None
    try:
        queue.finish(first, {"summary": "小林的旧结果"})
    except LeaseLost:
        print("旧租约已失效")

    finished = queue.finish(second, {"summary": "小陈的结果"})
    print(finished.status, finished.result["summary"])
```

你会依次看到 `小林领单 running`、`旧租约已失效` 和 `completed 小陈的结果`。临时目录会在程序退出后清理，重复运行时每次都是一张新单。

## 实际 Worker 做得更多

正式的 `CodingWorker.run_once` 先 `claim`，再启动一个看守线程。工作正常进行时，它定期向队列续租，告诉队列“我还在做”。用户申请取消时，它把停止信号传给执行工具。队列里的租约还绑定了本次领取者和令牌，所以光知道任务编号并不能交卷。[队列的领取和结单方法](../../../src/deepheart/scheduling/scheduler.py) · [Worker 的领取与续租](../../../src/deepheart/workflows/worker.py)

试着把 `now += 11` 改成 `now += 5`。脚本会停在 `assert second is not None`。这个失败说的是小林的十秒还没用完，小陈此时领不到这项任务。

[下一篇 · 哪一版代码通过了测试？](03-workspace.md) · [系列目录](README.md)
