# DeepHeart Workspace Rules

## 自动提交与双远端同步（Gitee + GitHub）

- 每次在本仓库完成代码修改并验证通过后，自动将本次相关的代码、测试与前端构建产物执行 `git add`（严禁误提交 `.env`、密钥/凭据或无关的本地未跟踪文档，如 `docs/DeepSeek Harness*`）并 `git commit`。
- 提交完成后，自动将当前分支推送到两个远端仓库：
  1. `git push origin master`（Gitee：`https://gitee.com/xiaozhengzhong/DeepHeart.git`）
  2. `git push github master`（GitHub：`https://github.com/f12336414-ship-it/DeepHeart.git`）
- 任一远端推送失败时，明确报告失败原因与未同步状态。

## WSL 运行服务同步与全量重启规则

- 每次把后端/前端代码同步到 `/home/fdl/deepheart/` 后，若涉及路由、消息、工作流或后台任务逻辑，**必须重启全部受影响的 systemd 用户服务**（尤其是负责 QQ/微信私聊派单的 `deepheart-chat@chat-worker.service`），并核对新 `MainPID` 与全链路端到端验证：
  - `deepheart-ui.service`
  - `deepheart-chat@chat-worker.service`
  - `deepheart-chat@listen.service`
  - `deepheart-notification-worker.service`
  - `deepheart-worker@light.service`
  - `deepheart-worker@browser.service`
  - `deepheart-worker@code.service`
