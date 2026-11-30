# 从一张任务单读懂 DeepHeart 后端

假设你让一个程序改运费规则。桌面上出现一行“已接单”。这时谁在干活？程序改了一半关了，重启会不会再改一遍？等它说“做完了”，你从哪儿拿到改动，又怎么知道测试跑的是这一版？

这套教程用 **8 篇**回答这些问题。读者只需会运行一个 Python 文件、看懂简单的函数调用。先花一篇拿到可查询的任务，再逐步打开后端。每篇都能单独练习，练习用本地数据，全系列无需模型密钥。

| 篇目 | 这篇动手做什么 |
| --- | --- |
| [01 · 先让后端接一张单](01-intake.md) | 用两条命令提交、查询，读懂任务编号和排队状态 |
| [02 · 两个 Worker，谁有权交卷？](02-worker.md) | 亲手模拟一次接单超时，看旧 Worker 为什么交不了结果 |
| [03 · 哪一版代码通过了测试？](03-workspace.md) | 创建 Git 临时仓库，固定一个版本，导出并检查补丁 |
| [04 · 审查打回，代码怎样改到通过？](04-review.md) | 跑一次四步接力，把测试、会话和补丁对在一起 |
| [05 · 停电后，做过的事还算数吗？](05-recovery.md) | 关掉再打开回执数据库，重试同一次操作 |
| [06 · 谁给模型钥匙，谁管预算？](06-runtime.md) | 给两个模型请求分一份预算，观察第二笔怎么被挡住 |
| [07 · 下次做运费需求，怎么记住这条规则？](07-memory.md) | 给一个项目写规则，再切到另一个项目查一次 |
| [08 · 网页和命令行看到的是同一张单吗？](08-http.md) | 用 HTTP 提交，用 Python 查回同一个任务，并处理一次冲突 |

前四篇可以连成一次分享。后四篇各解决一个独立问题，适合做成第二组连载。读完再看目录里的 `workflows`、`capabilities` 或 `runtime`，每个名字都能对应到一次亲手做过的操作。

## 开始前

准备 DeepHeart 源码、Python 3.12 或更高版本、Git 和 uv。uv 负责按仓库的 `uv.lock` 安装相同版本的 Python 依赖。打开有 `pyproject.toml` 的 DeepHeart 根目录，执行以下命令。

```bash
git --version
uv --version
uv sync --locked
uv run --locked deepheart --help
```

最后一条会列出 `submit-assist`、`status`、`events` 等命令。如果提示找不到 uv，可在装有 pip 的 Python 环境执行 `python -m pip install uv`，重新打开终端再看版本。文中的终端命令按行执行，大段 Python 可以直接下载运行。[完整示例文件](examples/)

**版本说明。** 正文按本系列撰写时的后端源码定位。较早的 `b79a50d` 版本里，Worker 位于 `scheduling/worker.py`，工作区位于 `capabilities/coding/workspace.py`。本文示例采用后续目录，第八篇还需要源码中存在 `src/deepheart/entrypoints/web/app.py`。真实模型的历史结果在第四篇单独注明。读者在普通开发机上即可完成本文练习，实际运行隔离 Worker 还需要 Linux 运行环境。详见[项目运行说明](../../../README.md)。
