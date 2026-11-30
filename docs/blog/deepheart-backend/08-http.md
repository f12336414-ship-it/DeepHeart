# 08 · 网页和命令行看到的是同一张单吗？

第一章是从命令行提交任务。如果现在要做一个“提交”按钮，网页还需要自己实现一套排队和去重吗？我们从 HTTP 入口提交，用命令行所用的 Python 接口读回，再试着让两份不同的工作用同一个编号。

本篇使用含 `src/deepheart/entrypoints/web/app.py` 的源码版本。`TestClient` 能在当前 Python 进程里调用 Web 应用，所以不用启动服务器或配置端口。你仍会走到真实的 HTTP 路由、请求校验、业务代码和 SQLite 队列。

## 发出一次 POST，再发一次 GET

`POST` 在这里用来提交工作，`GET` 用来读取已有记录。运行下面的脚本。[完整示例](examples/08_http.py)

```bash
uv run --locked python docs/blog/deepheart-backend/examples/08_http.py
```

```python
from pathlib import Path
from tempfile import TemporaryDirectory

from starlette.testclient import TestClient

from deepheart.channels import LocalChannels
from deepheart.entrypoints.web import create_app

with TemporaryDirectory() as directory:
    state = Path(directory) / "state"
    channels = LocalChannels(state)
    with TestClient(create_app(state)) as http:
        payload = {"task_id": "shipping-note", "request": "解释自提柜运费规则"}
        submitted = http.post("/api/v1/tasks/readonly", json=payload)
        assert submitted.status_code == 201, submitted.text

        fetched = http.get("/api/v1/tasks/shipping-note")
        assert fetched.status_code == 200, fetched.text
        print("HTTP", submitted.status_code, fetched.json()["status"])
        print("Python", channels.status("shipping-note").status)

        changed = {**payload, "request": "改为解释送货上门"}
        conflict = http.post("/api/v1/tasks/readonly", json=changed)
        print("更换要求后", conflict.status_code)
        assert conflict.status_code == 409, conflict.text
```

两次查询都应看到 `queued`，最后打印 `409`。`201` 表示提交被接受，`200` 表示查询成功，`409` 表示这份提交跟已有记录冲突。这次故意留着 Worker 不启动，所以你可以清楚地观察到“收单成功”和“工作做完”之间的时间差。

## 按调用顺序读一次请求

1. `app.py` 的 `api_submit_readonly` 接收 JSON，按 `SubmitReadonlyRequest` 检查字段，再调用服务。
2. `WebControlService.submit_readonly` 把参数交给 `LocalChannels.submit_readonly`，进入第一章见过的接单逻辑。
3. `TaskQueue` 保存任务。网页和 Python 客户端使用同一个状态目录，查回的是同一个任务编号。
4. 有 Worker 后，队列状态还会继续变化。Web 的任务详情可以同时显示外层队列的 `completed` 和内层接力的 `succeeded`。前者告诉你这张单已经结单，后者告诉你这次接力达成了目标。

查问题时按你看到的现象入手。按钮收到 `409`，先查编号和请求内容。任务长时间 `queued`，查对应池的 Worker 是否在领单。内层已经 `succeeded`，想取代码就查获批补丁。现在你可以用同一个任务编号，从页面一路追到真正存结果的位置。[HTTP 路由](../../../src/deepheart/entrypoints/web/app.py) · [Web 服务](../../../src/deepheart/entrypoints/web/service.py) · [接口回归用例](../../../tests/test_web_ui.py)

[返回系列目录](README.md)
