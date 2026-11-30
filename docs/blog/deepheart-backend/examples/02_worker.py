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
