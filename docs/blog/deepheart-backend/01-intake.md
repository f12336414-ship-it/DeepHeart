# 01 · 先让后端接一张单

有一份运费说明，你想让助手整理它。先把要求交给后端。等提交命令退出，再用另一条命令把它找回来。如果查得到，说明这张单已经落盘了。

## 提交，再查询

在 DeepHeart 源码根目录运行以下两条命令。第一条指定一个练习专用的状态目录，它会建在项目目录旁边。第二条要用同一个目录。

```bash
uv run --locked deepheart --state-dir ../deepheart-blog-state submit-assist --task-id shipping-note --request "解释自提柜运费规则"
uv run --locked deepheart --state-dir ../deepheart-blog-state status shipping-note
```

两条命令都会打印 JSON，也就是一组有名字的字段。先只看下面三个。这里摘出了部分输出。

```json
{
  "task_id": "shipping-note",
  "pool": "light",
  "status": "queued"
}
```

`task_id` 是取单号。以后改单、取消、查结果都用它。`pool` 是这张单排的队，只读分析进入 `light`。看到 `queued` 就是这一步成功了。现在启动的是两个短命令，真正干活的后台程序叫 **Worker**，要等它领走任务，才会有分析结果。

## 为什么重复提交也只看到一张单？

原样再执行第一条命令，仍然会拿到 `shipping-note`。然后保留编号，把要求换成解释另一种配送方式。

```bash
uv run --locked deepheart --state-dir ../deepheart-blog-state submit-assist --task-id shipping-note --request "改为解释送货上门的费率"
```

这次应提示任务编号已用于另一份提交，并以非零状态退出。设想你双击了“提交”，第一次实际成功，界面却还在转。相同编号和参数让后端有机会交回第一次的收单结果。如果是另一项新工作，就给它新编号。这个练习还没给助手提供运费文件，所以此时也没有任何运费结论。

## 顺着这条命令看源码

`entrypoints/cli.py` 的 `main` 读出命令参数，把要求交给 `LocalChannels.submit_readonly`。后者会核对编号和提交内容，再调用 `TaskQueue.submit`。队列把任务写入状态目录下的 SQLite 数据库。SQLite 把数据存在本机文件中，这就是第二个进程也能查到第一张单的原因。[命令入口](../../../src/deepheart/entrypoints/cli.py) · [接单代码](../../../src/deepheart/entrypoints/channels.py) · [任务队列](../../../src/deepheart/scheduling/scheduler.py)

如果查询提示找不到任务，先对照两条命令的 `--state-dir` 和 `task_id`。两个同名任务可以存在于两个独立的练习目录中。

[下一篇 · 两个 Worker，谁有权交卷？](02-worker.md) · [系列目录](README.md)
