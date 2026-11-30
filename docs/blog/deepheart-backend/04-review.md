# 04 · 审查打回，代码怎样改到通过？

模型回复“改好了”，你可能会追问它改了哪版、谁测过、哪里能拿到补丁。这三件事都由 `RelayEngine` 跟踪。`relay` 是接力的意思，编码者和审查者轮流完成一步，交接时带上具体文件和结论。

## 先跑一个会被打回的任务

在仓库根目录运行。第一个用例跑完整接力，第二个故意让审查通过一份仍然测不通的代码。

```bash
uv run --locked python -m pytest -q tests/test_relay.py::test_relay_restarts_with_fresh_reviewer_then_returns_to_coder_session tests/test_relay.py::test_review_approval_cannot_override_failing_tests
```

应看到 `2 passed`。第一个用例要求 `answer.txt` 写入 `2`。为了让每个读者都观察到一次返工，测试里的 `FixtureRunner` 固定了编码和审查的回答。检查文件的 Python 命令会真实执行，引擎也会实际保存任务状态和 Git 补丁。

| 步骤 | 这次发生了什么 | 引擎留下的结果 |
| --- | --- | --- |
| 第一次编码 | 写入 `1`。检查命令要求 `2`，退出码为 `1` | 第一份候选和测试报告 |
| 第一次审查 | 审查者读取这份候选和补丁，指出值错了 | `rejected` 和返工意见 |
| 第二次编码 | 编码工具收到原会话编号和返工意见，写入 `2` | 新候选，新的测试退出码为 `0` |
| 第二次审查 | 审查通过新候选 | `approved`，现在可以取补丁 |

这是第一个用例中的三行代码，变量 `state` 是保存任务的目录，`runner` 是上述测试工具。这里是**源码节选**，完整上下文在刚运行的用例里。

```python
completed = RelayEngine(state, lambda: runner).resume("relay")
assert completed["last_test_returncode"] == 0
assert runner.code_sessions == [None, "coder-session"]
```

`None` 表示第一棒要创建编码会话。第二次拿到 `"coder-session"`，表示回到第一次编码的会话。审查者则单独读取候选、补丁和测试报告。再看第二个用例，审查者即使说 `approve`，只要测试退出码仍然非零，就拿不到获批补丁。[接力实现](../../../src/deepheart/workflows/engine.py) · [四步接力的完整测试](../../../tests/test_relay.py)

## 亲眼看一遍交付物

下面的脚本复用第一个用例，在新进程里用正式的 `deepheart status` 读回四步记录，再用 `deepheart export` 导出补丁并交给 Git 检查。整个练习发生在临时目录里。[可运行的脚本](examples/04_trace.py)

```bash
uv run --locked python docs/blog/deepheart-backend/examples/04_trace.py
```

输出中会出现下面五行，随后是一段 Git 补丁。找到以 `+2` 开头的那行，前面的加号表示新增内容，后面的 `2` 才是写进文件的值。

```text
coder candidate
reviewer rejected
coder candidate
reviewer approved
succeeded 0
```

## 换成真实模型，凭什么说它真的返工了？

项目验收用过一个运费 SQL 任务。初次编码后，审查者才收到一条新增规则，要求未满 5000 分的自提柜订单收取 125 分运费。第一版按 600 分收，18 个用例过了 15 个。DeepHeart 收到驳回意见后，用原 Claude Code 会话修改 SQL。第二版通过 18/18，独立审查批准。最后核对本地测试 Git 仓库，发布的文件树与获批版本一致。

这是一份历史实测。上面的离线练习复现的是接力机制。要判断另一次真实任务，至少要对上**首版和修订版的文件树、两次测试回执、返工所用的会话编号，以及最终审批对应的版本**。这些比一句“全部完成”更有用。[真实模型验收记录](../../verification.md)

[下一篇 · 停电后，做过的事还算数吗？](05-recovery.md) · [系列目录](README.md)
