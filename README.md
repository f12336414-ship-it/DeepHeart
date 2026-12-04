# DeepHeart

DeepHeart 用独立角色接力完成编码和只读分析任务。编码任务只有在同一候选版本通过测试和审查后才交付 Git 补丁。

[源码目录与职责](docs/architecture.md#代码目录骨架python)

## Bot 社区

本机控制台侧栏的「Bot 社区」打开独立的社区网站。运行 `uv run --extra community deepheart-community` 后，可在 [本机社区](http://localhost:8766/) 注册。社区使用 Django 的账号、会话和 CSRF 保护，单独保存账号和发布记录。Linux 用户服务示例位于 `deploy/systemd/deepheart-community.service`。

1. 在助手配置中点「打包为社区 Bot」，核对可以公开的指令、要附带的助手级 Skill 文档，以及要声明的 Skill/MCP 版本。点「到社区预览发布」，登录社区后确认。也可以下载待发布包，在社区选择该文件。包携带公开配方、选定的文档、依赖版本、工具和权限名称。安装者在自己的能力注册中心授权所需依赖。
2. 首次发布时，服务器把助手的稳定来源 ID 绑定到登录账号，并分配永久社区 Bot ID。改名或发布新版本继续沿用它。已认领的来源不能被其他账号再次认领。分享页钉住具体版本，页面和可转发的 `.bot.json` 包都保留发布者及本链接分享者。
3. 收到链接的人可以安装，也可以登录后点「生成我的分享链接」。原样转发已有链接时，仍归签发该链接的人。安装者在电脑打开分享页，或在本机「导入」中选择社区 Bot 包，核对来源后导入隔离区，再单独审核启用和连接自己的账号。
4. 「我的社区」展示本人的分享人数、本人发布的 Bot 累计人数和自己的首次安装来源。按社区账号与社区 Bot 去重，首个确认导入的回执决定归属。浏览、下载、重复安装和升级都不会增加人数。回执发送失败时留在本机，控制台启动后自动重试。作者和转发者看不到安装者名单、聊天或执行记录。

跨设备分享时，服务端和每台 DeepHeart 控制台都配置同一个 `DEEPHEART_COMMUNITY_URL`（独立 HTTPS 域名）。只把社区服务接到反向代理，操作者控制台保持在本机。社区数据库和签名密钥位于 `~/.local/state/deepheart-community`，可用 `DEEPHEART_COMMUNITY_STATE` 指定其他私有目录。手机上的分享链接可以转到装有 DeepHeart 的电脑继续。

## 控制台自动派单

未指定收件 Bot 的对话先进入带星的默认 Bot，初始为 Analyst。它可以直接回答或转交给已有权限的专用 Bot；当多个自定义业务助手都可能接单且归属不清时，系统会先列出候选助手，直接回复编号（如 `1`）或名称即可继续，不必重复原问题。缺少助手时，网页、QQ 和微信都会先显示创建申请。确认后才创建助手并在原任务内查询所需的技能或 MCP。安装和对外写入分别确认，私聊里按提示回复本次编号即可。在 QQ 同一个绑定窗口下同时存在多个 Bot 时，裸回复「确认 / 拒绝」会自动按最近对话的 Bot 隔离，旧的 `retry_discovery` 不阻塞当前快捷确认，也可显式发送 `@Bot编号 确认` 或引用某条申请消息单独确认。手动选择 Bot 的任务直接交给所选 Bot。

在团队对话里说“看看小红书现在推荐什么，列两个标题和链接”，小红书 Bot 会读取官网推荐页当前可见的卡片，每次最多五条。说“点开一篇推荐笔记，核对详情页的标题和链接”，Bot 会进入详情页核对。若官网要求登录，可在原任务上点击「打开小红书登录窗口」，在运行 worker 的电脑上扫码。若官网限制访问，任务会报告官网提示和已经读到的卡片信息。Linux 图形环境下可用 `DEEPHEART_ATTENDED_DISPLAY` 指定登录窗口使用的显示器。

新 Bot 从空账号授权开始。带有私有材料、指定模型或 QQ 私聊绑定的任务沿原授权范围派发。

在网页、QQ 或微信里接着问，默认 Bot 可以引用本次对话中最近 8 条已经返回的问答，包括专用 Bot 的答复。网页点击「新对话」，QQ 或微信私聊发送 `新对话` 或 `/new`，即可从空白上下文开始。网页按浏览器资料和对话编号区分会话，手机渠道按已验证的私聊绑定区分。网页团队对话和直接选择某个 Bot 的对话各自独立。

手机私聊需要补充账号授权时，DeepHeart 会把该任务的授权链接发回原私聊。请在运行 DeepHeart 的电脑上打开。链接使用控制台默认端口 8765，自定义端口的部署可在打开前替换端口。

同一个 Bot 可以服务多个人。网页通过浏览器资料识别授权人，QQ 和微信通过已验证的私聊绑定识别。两个人共用一台电脑时，请使用各自的浏览器资料。每个人分别绑定自己的邮箱。升级前仅记录在 Bot 名下的邮箱授权，使用者第一次在网页或私聊查信时需要重新绑定。已经启用的收件提醒可以继续按原订阅读取。

## 在自己的账号上操作网页和邮件

本机操作者可以通过 `deepheart operator` 使用已登录的账号。QQ 邮箱和 CSDN 各自使用独立的 Playwright 会话。登录后查看页面上的控件编号，再用 `click`、`fill` 或 `type` 操作。在文章下发表评论后，重新打开文章链接并核对评论正文。

在 Windows 上安装微软的浏览器工具：

```powershell
npm install --prefix "$env:LOCALAPPDATA\DeepHeart\operator-tools" --save-exact @playwright/cli@0.1.25
deepheart operator web csdn open
deepheart operator web csdn snapshot
```

如原浏览器已登录，可以用微软的 [Playwright MCP Bridge](https://github.com/microsoft/playwright/tree/main/packages/extension) 共享指定标签页。用 `deepheart operator web csdn attach` 建立连接，选择自己的 CSDN 页面。在 Linux 上，工具默认安装在 `~/.local/share/deepheart/operator-tools`；也可用 `DEEPHEART_OPERATOR_TOOLS` 指定工具的 `node_modules` 目录。

QQ 邮箱自发自收验证使用原邮箱 Bot 的只读绑定。操作者明确给出 `--authorize-smtp-once` 时，控制器可以将该账号的授权码用于一次发给自己的 SMTP 测试。每次新测试使用新的 `DH-` 加 12 位大写十六进制编号。使用相同编号重新运行时会核对已有记录。返回 `verified` 时，已在收件箱核对发件人、标题和正文，并取得邮件 UID。

## 新邮件主动通知

DeepHeart 用 Bot 已授权的 IMAP 账号监听收件箱。订阅从扫码完成时的收件箱游标开始。QQ 收件人取自腾讯返回的扫码身份，提醒只含新邮件提示和核对用的编号。

已有部署更名时，先停旧服务，再用同一个 Redis 实例和原来的 `--state-dir` 启动 DeepHeart。Redis 队列按状态目录的真实路径定位，任务记录和邮箱、QQ 授权密钥也保存在这个目录里。

部署需要本机 Redis 8.0+。在 `~/.config/deepheart/notifications.env` 配置 `DEEPHEART_NOTIFY_REDIS_URL` 和 `DEEPHEART_NOTIFY_REDIS_PASSWORD`，将文件权限设为 `0600`。将 `deploy/systemd/deepheart-notification-*` 安装到 systemd 用户单元目录后执行：

```bash
systemctl --user daemon-reload
systemctl --user enable --now deepheart-notification-scan.timer deepheart-notification-worker.service
deepheart --state-dir ~/.local/state/deepheart notify pair-qq --bot BOT_ID --provider qq.com
deepheart --state-dir ~/.local/state/deepheart notify status --bot BOT_ID
```

收件箱约每 30 秒检查一次。每个渠道分别领取投递，取走即出队，未领取最多保留 15 天。进程在准备消息或上传附件时重启，准备租约到期后会自动重试。开始向聊天发送后，取得平台回执记为 `accepted`，发送结果待核对记为 `unknown`。用 `notify status --bot BOT_ID` 查看最近的通知和私聊回复，按回执或通知编号到手机核对。停订命令为 `notify stop --bot BOT_ID --subscription SUBSCRIPTION_ID`。

## 通过 QQ 或个人微信私聊派任务

将 `deploy/systemd/deepheart-chat@.service` 及同目录的 `deepheart-chat@chat-worker.service.d/` 安装到 systemd 用户单元目录。已有 QQ 绑定可直接启用聊天。仅需私聊时，可运行 `notify pair-qq --bot BOT_ID --chat-only` 扫码绑定。

个人微信运行 `deepheart --state-dir ~/.local/state/deepheart notify pair-weixin`，在手机上扫描终端里的二维码并确认。若微信显示配对数字，在该终端输入。绑定后，在微信的 ClawBot 对话中发文字即可收到 DeepHeart 回复。首次绑定只授权当前默认 Bot，回复使用这条入站消息的微信会话凭据。QQ 和微信各自保留对话记录。

查看微信的发送结果可运行 `deepheart notify status --bot BOT_ID`。平台明确返回成功才记为 `accepted`。平台拒收时保留返回码，例如 `weixin_rejected_-2`。结果不明确时记为 `unknown`，避免重发。验证个人微信近期能否收发，可以在原私聊的下一条新消息上核对回复和回执。[腾讯 iLink 消息协议](https://github.com/Tencent/openclaw-weixin/blob/main/docs/protocol.md#sendmessage)

在 QQ、微信或网页对默认 Bot 说明要什么即可。问 Excel 公式时，它直接在聊天里回答。要求“把北仓 186 件、南仓 72 件整理成 Excel 附件”时，它会生成可编辑的 `.xlsx`。同一对话里可以继续说“把刚才的表做成两页汇报 PPT”或“转成适合打印的 PDF”。网页从任务卡下载，QQ 和微信在原私聊收到文件。

QQ 私聊可以直接发文字作为材料。Bot 会把生成的办公文件上传给腾讯，再发给当前绑定的 QQ 用户。后续在同一私聊可以引用它已经发来的文件。

微信可以分次发工作照片、Word（DOCX、DOC）、Excel（XLSX）、PowerPoint（PPTX）、带文本层的 PDF 和 UTF-8 文本。Bot 能回答关于材料的问题，也可以整理成 Word、Excel、PPT 或 PDF。产物和参考材料按用户、Bot 和对话隔离。发送 `/new` 开始另一轮。

在运行微信监听服务的 Ubuntu 主机上，安装 `bubblewrap poppler-utils tesseract-ocr tesseract-ocr-chi-sim tesseract-ocr-eng antiword python3-pil fonts-wqy-zenhei`。图中文字由本地 OCR 提取。无文字照片经隔离处理、去除元数据后，可在成稿时交给该 Bot 配置的视觉模型；画面识别失败时需要用户补充说明。中文 PDF 会嵌入字体，也可用 `DEEPHEART_PDF_FONT` 指向本机中文 TrueType 字体。单份微信输入文件最多 12 MiB，每条消息最多处理 8 份附件。生成文件的交付上限为 8 MiB。

```bash
systemctl --user daemon-reload
systemctl --user enable --now deepheart-chat@listen deepheart-chat@chat-worker deepheart-notification-worker
deepheart --state-dir ~/.local/state/deepheart notify enable-chat --bot BOT_ID --allow-bot analyst
```

每条私聊独立进入 Redis 入站队列。普通消息由同一个带星的默认 Bot 接单，结合会话里已送达的回复选择业务 Bot。消息开头写 `@Bot编号 任务内容` 可直接指定接单者。默认入口和手动选择的 Bot 都须在该绑定的允许名单中，修改星标不会扩大授权。接单的 Bot 从已安装的工具中选择操作，控制器核验账号授权后执行。处理超过 5 秒时，发送服务通过回复队列发一条进度提示，完成后将结果发回原私聊。关闭该绑定的任务入口可运行 `notify disable-chat --bot BOT_ID`。一个 Bot 绑定多个渠道时，用 `--binding` 指定目标。

例如，发“查 11 月 10 到 18 号的邮件”，邮箱 Bot 用 IMAPClient 在已授权的收件箱里搜索，用 JMESPath 对实际邮件头和收件时间组合筛选。收件日期按控制器本地时区计算。列表保存每封邮件的账号、收件箱版本和 UID。接着问“内容呢”，Bot 会按已送达的列表定位原邮件，用只读方式取回正文。列表中有多封且指代不清时，会询问要读哪封。

本机可用 `deepheart --state-dir ~/.local/state/deepheart notify simulate --bot BOT_ID --text '谁发的'` 模拟一条 QQ 私聊。命令输出入站记录 ID，从 QQ 事件解析开始运行，回复会真实发到绑定的 QQ。系统单独记录模拟来源。一个 Bot 有多个绑定时，通过 `--binding` 指定。

## Muse 自主执行与拟人作息运营

当内置连接器尚未覆盖某个平台或站点时，Bot 可通过 Muse 自主工作流在受控沙箱内闭环解决，并沉淀成长期运行的能力：

1. **自定义助手与多步自主求解**：可通过 `muse.create_bot` 创建带独立人设的持久化只读 Bot；任务中进入 `muse.solve` 多步循环，按需组合 `web_search`（DuckDuckGo + GitHub + Hacker News Algolia + arXiv 多源兜底检索）、`browser_read`（持久化 Chromium 读取）、`sandbox_code`（项目内生成代码并运行测试自修复）、`run_script`、`install_deps` 与 `register_tool`（将可用脚本或浏览器会话注册为该 Bot 的复用工具 `muse.run_custom_tool`）。
   - `light` 工作池默认开启 `3` 线程并发（可通过 `--concurrency` 或 `DEEPHEART_LIGHT_CONCURRENCY` 调整），后台心跳绑定独立 `resource_key` 且自主唤醒与 `muse.solve` 设有硬壁钟超时（分别为 `240s` / `210s`，单次代码生成 `120s`），避免后台长任务阻塞 QQ/微信交互消息导致“假死”。
2. **项目级隔离沙箱与预装浏览器运行时**：
   - 每个项目目录隔离存放在 `<state-dir>/muse-projects/<project>`（禁止路径穿越与符号链接逃逸）。只要项目内执行 `pip` 或 `python -m pip`，控制器就会自动在项目下初始化独立的 `<project>/.venv`，后续运行 `python` / `pytest` 自动优先使用该项目环境，不污染 DeepHeart 宿主环境。
   - 在环境中配置好 `DEEPHEART_PLAYWRIGHT_DIR` 与 `DEEPHEART_CHROMIUM_BIN`（另需本机 `node`），沙箱子进程会自动获得三个非敏感运行时路径环境变量：`DEEPHEART_PLAYWRIGHT_DIR`、`DEEPHEART_CHROMIUM_BIN`、`DEEPHEART_BROWSER_PROFILES_DIR`，Bot 的 `.cjs` 脚本无需额外装包即可直接驱动预装的 `playwright-core` 与持久化浏览器会话；其余所有 API Key、Token、密码类及敏感 `DEEPHEART_*` 环境变量仍严格剥离。
3. **网页登录卡片（`browser_login`）**：无头浏览器遇到登录墙或人机校验时，任务自动暂停并生成带一次性授权令牌的本机链接（`POST /api/v1/tasks/{task_id}/browser-login`），打开网页卡片后支持三种方式完成登录，完成后自动续跑原任务并把 Cookie 持久化到 `<state-dir>/muse-browser-profiles/<session>`：
   - **账号密码登录**：在卡片中提交账号密码由本机 `muse_browser.cjs` 表单登录；
   - **粘贴 Cookie**：支持 `name=value; ...` 或 Cookie-Editor JSON 数组；
   - **本机弹窗登录**：在运行 worker 的电脑拉起可见 Chromium 窗口扫码或手点验证。
4. **拟人作息自主运营（`mode="autonomous"`）**：
   - 支持为 Bot 开启拟人作息运营循环（`muse.schedule_heartbeat` / `muse.manage_heartbeats`），不再只是固定整点发聊天提醒：在设定的活跃时段（如 `09:00–23:00`）内按带 ±20% 随机抖动与非整点秒数的间隔自然唤醒，结合 `bot_activity_log` 的跨天历史记忆自主选择调研、时间线浏览、原创发帖、互动、数据复盘或休息；夜间进入静默休眠直到次日清晨窗口。
   - 每日发帖上限、每日互动上限和最小发帖冷却默认均为 `0`（不限，由 Bot 按真人节奏与收益目标自主动态调节）；主人也可通过审批显式设置正整数硬上限，只有主人审批可以更改上限（且脚本静态检查已封禁 `*.sqlite` 防旁路篡改）；遇到登录失效、人机验证、创作者收益/实名/收款绑定等边界自动暂停并推送 QQ 请求人工接手。
   - 已有 Bot 的 `system_prompt` 禁止通过对话直接修改（仅主人在本机控制台或 CLI 可改）；可通过环境变量 `DEEPHEART_OWNER_BINDINGS` 锁定主人会话绑定，非主人/模拟对话无权创建 Bot、修改心跳目标/上限或改写 Playbook；外网自主轮次同样禁止直接改写 Playbook（仅隔离态 `evolve` 可自进化）。
   - QQ 里可直接用类似指令开启：`@Bot编号 开启拟人作息自主运营（mode=autonomous）：活跃时段 9点到23点，每天最多原创发帖 3 条、互动 6 次...`，确认一次即可生效。
5. **全自主代码锁与出口脱敏门禁（DLP）**：
   - 无人值守自主轮次自动启用 `autonomous_restricted=True`：锁定 `sandbox_code` 与 `install_deps`，禁止临场写代码或装包，仅允许调用 `python` / `node` 执行项目中已存在的 `.py/.cjs/.mjs/.js` 脚本（直接拦截 `node -e`、`python -c`、`-m` 及其它命令）。
   - 对脚本路径、命令行参数、工具输出和主动推送 QQ 的文本执行敏感凭据扫描与脱敏（拦截 X Cookie `auth_token`/`ct0`/`twid`/`kdt`、API Key、私钥、密码赋值、敏感宿主路径与 `.env` / `.sqlite` 文件引用），外网抓取结果统一标记为 `untrusted_external_data`，防止网页提示词注入诱导泄密。
6. **隔离态自我迭代与版本化经验库（Playbook）**：
   - `muse.sqlite` 维护版本化、支持一键回滚的 `bot_playbooks` 表以及记录效果指标的 `bot_activity_log.metrics_json`；每次唤醒自动向 Bot 注入最新 Playbook，Bot 可用 `update_playbook` 沉淀运营规范与避坑经验（同样过出口脱敏检查）。
   - 将“外网运行”和“内部自进化（`action_type="evolve"` / `evolution_mode=True`）”划分为两个安全域：自进化轮次严格禁止访问 `web_search` 与 `browser_read`（防外网提示词注入），仅读取内部日志与已有源码；修改脚本统一经由 `evolve_tool` 流水线（全量备份 → 静态安全审计禁 `shell=True`/`os.system`/`execSync` 与凭据引用 → 保护 `*.contract.test.*` / `test_*_contract.py` 防自改测试逃避回归 → 语法检查与 `pytest`/`node --test` 全量单元测试 → 全部通过才切换新版本，任一项失败自动字节级回滚）；脚本非登录类执行失败会记录 `status="script_error"` 诊断上下文，在下一轮自动优先触发自进化修复。

## 快速演示

```bash
uv run --locked python demo_relay.py
```

演示使用固定模型响应和框架工具跑完五棒接力，无需凭据。

## 运行

在启用 systemd 用户管理器、cgroup v2 和非特权用户命名空间的 Linux 主机上运行。需要 Git、Python 3.12+、uv、bubblewrap、socat，以及原生 Linux Codex 可执行文件。控制进程使用单独账号和私有状态目录。

```bash
uv sync --locked
npm --prefix frontend install && npm --prefix frontend run build
export DEEPHEART_CODEX_BIN=/path/to/native/codex
export DEEPHEART_CODEX_MODEL='<provider-model>'
export DEEPHEART_MODEL_BASE_URL='https://api.openai.com/v1'
read -rs DEEPHEART_MODEL_API_KEY
export DEEPHEART_MODEL_API_KEY
# 可选：为 Muse 沙箱和网页登录卡片提供本机 Node + playwright-core + Chromium
export DEEPHEART_PLAYWRIGHT_DIR=/path/to/playwright-core
export DEEPHEART_CHROMIUM_BIN=/path/to/chrome
```

如需构建完整 Web 控制台前端，需提前准备 Node.js 20+ 并执行 `npm --prefix frontend run build` 生成 `src/deepheart/entrypoints/web/static/`；纯测试环境可通过 `npx --prefix frontend vitest run` 验证前端组件。若在 WSL2 / 受限网络下运行且需要通过宿主机代理访问外部模型或网站，只在 `~/.config/deepheart/controller.env` 中配置 `HTTP_PROXY`、`HTTPS_PROXY` 和 `NO_PROXY=127.0.0.1,localhost,::1`，不要修改 `~/.config/deepheart/notifications.env` 中的 Redis 与国内消息渠道环境。

可用 `DEEPHEART_CODER_MODEL` 和 `DEEPHEART_REVIEWER_MODEL` 分别选择模型。兼容服务须支持 Responses API。适配器在宿主控制进程持有 API 密钥，并在隔离环境内只开放经过限制的模型接口。

要让 Claude Code 同时负责编码与审核，可在 worker 环境设置 `DEEPHEART_CODER_TOOL=claude` 和 `DEEPHEART_REVIEWER_TOOL=claude`。另设 `DEEPHEART_CLAUDE_RESTRICTED=1` 即可使用原生文件工具模式（实测版本 2.1.318）。编码角色可编辑 `/workspace`，审核角色只读，两个角色都可读取 `/inputs`。此模式停用 Claude 的 Shell 和记忆 MCP 工具，由 DeepHeart 独立执行任务的测试命令。省略开关或设为 `0` 使用默认模式。[Claude Code CLI 参考](https://code.claude.com/docs/en/cli-reference)

提交时锁定仓库的已提交 HEAD。将测试命令及其参数放在最后，命令在候选目录中执行。
使用同一任务或批次 ID 复投相同显式输入时，继续使用首次提交的 Git 基线和文件快照。改变请求、文件路径、测试命令或授权目标时使用新 ID。

```bash
uv run deepheart submit --repo /path/to/repo --task-id fix-one \
  --request '修复对应问题并保留现有行为' --test /usr/bin/python3 verify.py
uv run deepheart worker --once
uv run deepheart status fix-one
uv run deepheart export fix-one --output /tmp/fix-one.patch
```

省略 `--once` 可持续领取任务。多个终端使用同一个 `--state-dir`，默认 `~/.deepheart`。队列支持以下操作。

- `deepheart steer fix-one --instruction '修改后的要求'` 在下一个可用接棒点应用新方向。审查时收到新方向会使旧审批失效。
- `deepheart cancel fix-one` 请求停止运行中的工具并取消该任务。
- `deepheart resume fix-one` 重新排队已暂停的任务。已完成的工具结果会复用，结果未知的操作保持暂停并报告待核实的操作。
- `deepheart start ... --hops 1 --test ...` 用于直接观察一个接棒步骤。随后 `deepheart resume <task-id>` 继续已保存的流程。

`deepheart request --request '叫停 fix-one'` 会在当前状态目录的活跃用户任务中查找对应对象。新需求进入队列，目标不明确时返回候选。可重复提供 `--control-task` 缩小范围。相同控制请求可用 `--operation-id` 安全复投。

源仓库的脏文件和本地提交历史保持原样。交付后可在相同基线用 `git apply --check /tmp/fix-one.patch` 检查补丁。

如明确授权更新某个远端分支，可运行 `uv run deepheart publish fix-one --remote /absolute/path/to/bare.git --branch main`。分支必须仍指向提交任务时锁定的基线。本机目标须是控制端拥有、使用默认接收配置的 bare 仓库。HTTPS 远端认证在控制端设置 `DEEPHEART_GIT_AUTH_REMOTE` 和 `DEEPHEART_GIT_AUTHORIZATION`，前者须为对应仓库的精确 HTTPS URL，后者为 Authorization 头值。遇到未知结果时，工具会检查目标分支是否已经包含该提交。发布流程通过本机 bare 仓库验证。

提交时也可通过 `--publish-remote` 和 `--publish-branch` 绑定目标，worker 会在测试和审查成功后发布。再加 `--require-publish-approval` 会暂停在发布前。从 `status` 确认动作内容并获取版本和摘要，再执行 `deepheart approve fix-one --pause-version <version> --action-sha256 <digest>`。

### 发布风险策略

在控制端设置 `DEEPHEART_RISK_POLICY` 指向策略 JSON 的绝对路径。规则按规范化远端和精确分支匹配，`branch` 为 `null` 时覆盖该远端所有分支。可用决定为 `allow`、`require_approval` 和 `deny`。未配置策略时，已经明确授权的 Git 发布沿默认路径执行。

```json
{
  "git_publication": {
    "default": "allow",
    "rules": [
      {"remote": "/srv/git/release.git", "branch": "main", "decision": "require_approval"}
    ]
  }
}
```

要求审批时，显式 `publish` 会返回独立发布任务 ID。用 `code` worker 将任务推进到暂停状态，再沿用 `status` 和 `approve`。审批绑定策略摘要、目标、分支、已审树和暂停版本，推送前重新核对。变更策略或替换目标后，原批条不能触发推送。Git 发布是当前接入策略的写动作，支付、对外消息和生产删除没有执行入口。

默认候选上限为 256 MiB、单文件 64 MiB 和 50,000 个路径。补丁上限为 8 MiB，交接附件上限为 9 MiB。

## 角色模型选择

启用 `DEEPHEART_MODEL_ROUTER_CONFIG` 后，可重复传入 `--model ROLE=ID` 为本次任务选择目录里的模型 ID。编码任务支持 `coder` 和 `reviewer`，只读任务支持 `analyst`。混合批次只将每项选择传给相应角色。网页任务的 `analyst` 选择用于采集后的分析。自然语言入口的意图识别继续使用自己的路由。

```bash
uv run deepheart submit --repo ./app --task-id route-demo --request '修正导出格式' \
  --model coder=code-default --model reviewer=review-careful --test python -m pytest
uv run deepheart submit-assist --request '总结项目笔记' --input ./notes.md --model analyst=analysis-long
```

目录配置为 JSON，顶层包含 `billing` 和 `models`。每个模型填写 `id`、上游 `name`、`provider`、`protocol`、`tier`、`capabilities`、`context_tokens`、`max_output_tokens`、`input_per_million` 和 `output_per_million`。编码与审核必须匹配各自已配置的 Codex、Claude 或 AGY 协议，审核另外需要 `structured`。分析使用 `internal` 协议。三个角色均要求 `tools`。已接收的显式选择若在执行时因停用、冷却或预算而不可用，任务会保留原选择并暂停。同一个任务或批次 ID 重新提交时，变更选择会发生冲突。

自然语言接单和控制默认使用 Responses API。兼容服务若通过 Chat Completions 提供 JSON Schema 结构化输出，可在 `internal` 模型的 `capabilities` 中同时声明 `structured` 和 `intake_chat_completions`。该标记仅用于 `deepheart request` 的意图判定。

网页、QQ、微信选工具，MCP 规划与核验，以及文档生成共用模型目录和预算。结构化决策需要 `structured`，照片识别需要 `vision`。使用本地 ACP 账号且未设置日、月限额时可以沿用该账号绑定的模型。配置了 ACP 目录条目时，DeepHeart 会核对型号、能力和可用状态。ACP 当前只提供可选的事后用量，无法事先强制执行费用上限。有日、月限额的部署应使用可计量的模型接口，DeepHeart 会在启动 ACP 模型调用前提示配置问题。

省略选择时，内置编码、审核和分析角色分别偏好 `workhorse`、`reasoning` 和 `fast` 档。可通过 `bot propose --model-tier` 为新版本指定偏好，按现有流程评估并晋升。返工、跨供应商审核及后台任务接近预算时继续遵循路由策略。

对于支持 `tool_choice="required"` 的分析模型，可在模型目录的 `capabilities` 中同时声明 `tools` 和 `tool_choice`。一棒的所有候选模型均声明该能力时，DeepHeart 要求模型通过原生工具调用读取资料或交付答案，任务仍会校验证据引用。混合路由中有候选仅支持 `tools` 时，模型继续自动选工具。进行中的任务沿用开始时记录的选择。

新只读任务自动选择一个首选模型和最多两个备用模型。显式指定 `--model analyst=ID` 时只使用该模型。恢复已有任务时沿用原先记录的候选列表。

原生模型网关用 `DEEPHEART_MODEL_CONNECT_TIMEOUT`、`DEEPHEART_MODEL_FIRST_BYTE_TIMEOUT` 和 `DEEPHEART_MODEL_STREAM_IDLE_TIMEOUT` 分别配置连接、等待响应头和读取空闲上限，默认是 10、45 和 30 秒，并受任务总时限约束。控制面 HTTP SDK 的连接、读取、写入和连接池等待默认各 60 秒。前两个环境变量分别覆盖 SDK 的连接和读取上限，读取上限适用于等待响应头和每次读取响应正文。慢速本地模型可设置 `DEEPHEART_MODEL_FIRST_BYTE_TIMEOUT=180` 延长读取等待。

可归因于上游的连接、读取超时或 504 会让模型冷却 60 秒，供后续路由使用。已派发且结果未明的调用保留原预留并阻止重发。原生网关若确认超时发生在派发前，会释放预留并记下该次失败。

## 定时任务和本地提醒

外部调度器使用 `trigger --every <秒数>` 或稳定的 `--dedup-key` 触发任务。轮询确认没有新工作时，使用同一来源和时段调用 `trigger --idle`。DeepHeart 根据已审补丁是否为空判断定时编码任务是否产出，也监测定时 GC 的实际清理结果。补投、合并和重叠跳过不增加空跑次数。

```bash
deepheart trigger --source-id daily-watch --every 86400 --idle --alert-after 3
deepheart events --task-id schedule:daily-watch --follow
```

达到 `--alert-after` 后，事件流只发送一条 `schedule_idle`。产生有效输出后记录 `schedule_recovered`，重新计算下一轮空跑。提醒保存在本地事件流。外部定时器可用 `bot gc --every 86400 --scheduled-once`，在同一时段只处理一次。

## 只读分析和批次

分析角色只读取显式提供的文件。角色可以交棒给另一个专才，最后通过结构化结果引用读过的证据。每棒 DeepAgents 在非特权 Linux 的 bubblewrap 与 cgroup v2 内执行，仅通过该棒私有 Unix 套接字调用授权 MCP 工具和模型。请使用与 Linux `/usr/bin/python3` 主次版本一致的独立 Python 环境，安装模型依赖到 `site-packages` 并配置 `DEEPHEART_ASSISTANT_MODEL`。任务默认限时 600 秒，可通过 `DEEPHEART_ASSISTANT_TIMEOUT` 调整。任务编排、授权工具、模型凭据和最终回执由控制端保管。仅用于选路的受信结构化调用可单独配置 `DEEPHEART_FAST_MODEL`。

内层检查点按任务、棒和分支持久化，由等同隔离的角色进程读取。控制端在返回模型或授权工具响应前写入回执。中断后可从上一个检查点继续，已有响应会从回执重放；仍无结果的请求会暂停任务并等待对账。恢复需保持原模型、网关地址和输出限额。

模型网关明确以 HTTP 429 拒绝当前请求时，控制端先记录拒绝、释放该次预算并启动冷却，再按已授权顺序尝试兼容备选。提交时显式指定模型会固定选择。任务终态过保留期后，`deepheart bot gc` 删除内层检查点，并仅保留模型响应摘要、状态和记账记录。任务引用的证据仍可读取。

```bash
uv sync --python /usr/bin/python3
uv run deepheart assist --request '总结这份资料的关键约束' --input ./notes.md
uv run deepheart submit-assist --task-id notes --request '总结这份资料' --input ./notes.md
uv run deepheart request --enqueue --batch-id reports \
  --request '分别整理资料中的风险和下一步，最后合并成摘要' --input ./notes.md
uv run deepheart worker --pool light
uv run deepheart batch-status reports
```

也可用 `submit-batch --plan plan.json` 提交显式计划。计划含 `tasks` 列表，每项提供 `key`、`role`（`coder` 或 `analyst`）、`request` 和可选的 `depends_on`。编码权限由操作者另行提供 `--repo` 和 `--test`。依赖任务会收到已完成前置任务的摘要。

后台复盘按角色和版本记录费用、已结算 Token 及用户纠偏次数，可用 `deepheart bot reflect <任务 ID>` 查看。`settled_usage` 汇总已结算的输入和输出，缓存读写计入输入。`incomplete_usage_operations` 标出缺少完整 Token 回执的操作数。纠偏增量记在首次采用该版本的棒上，并行子路沿用父棒版本。旧检查点缺少依据时，未知字段显示 `null`，无法归属的分路单独计数。

`model_breakdown` 按账单上的模型 ID 列出已结算调用次数、实际费用和未结预留。费用单位为账单币种的百万分之一。一次接力用到多个模型时，各模型分别记账，该棒的结果计入 `unattributed_model_hops`。灰度评估只有在两组样本都具备完整费用证据且币种一致时才比较平均费用，缺账时仍可按成功率和返工率判断。对旧任务再次运行 `bot reflect` 可补全能与原回执核对的模型明细。

### 管理 Skill 与 MCP

默认 Bot 会先尝试已有工具，包括读取用户给出的公开网页。遇到缺少的能力，DeepHeart 会查本地已审核技能、Anthropic 的公开文档技能或相关 MCP 目录。单问能否做到时，回复会说明查到什么以及哪些能力已经验证。

在控制台侧栏打开「技能与 MCP」，可以查看来源、版本、工具、运行位置和依赖，登记版本、停用能力，或撤销指定 Bot 和用户绑定的使用授权。随包的猎聘项目经历 Skill 依赖个人账号 MCP 和本任务配对的 Windows 简历窗口。worker 会在读取附件和执行已确认的写入前核对这两项依赖。

执行任务缺少能力时，DeepHeart 在原任务列出权限和版本。回复 `仅本次 <编号>`，授权随任务结束。选「以后允许」并登录后，同一用户在同一入口可复用该 Bot 的同一版本。真实私聊、后台模拟、网页和本机控制台各自保存授权。若多个任务都在等同一账号首次登录，登录一次即可继续。中途改绑另一个账号，已有任务仍使用原账号，新任务使用新绑定。换用户、换 Bot 或更换能力版本需要单独授权。外部写操作逐次核对目标和参数。若 QQ 同时显示多个待审项，复制所选行的完整指令，或引用要授权的安装消息回复。

聊天和网页沿用同一条任务。缺少专用助手时先确认创建。遇到要登录的 MCP，用户在本机表单完成账号绑定。单纯查看简历的任务在取得实际资料后回复并结束。猎聘求职先读取当前简历，在原会话展示经历和审核意见。用户可要求修改建议，或修改线上资料后重新读取。确认的简历版本仍与线上一致时才进入岗位匹配。投递前逐岗确认，预约面试另外核验。服务缺少后续工具时，任务保留已取得的回执。

猎聘项目导入使用已登录的 Windows「我的简历」窗口。在原任务等待简历审核时，桌面操作员可运行 `deepheart operator liepin-attachment --task TASK_ID --pause-version VERSION --section projects`，将该窗口和选中的附件配对到本任务。猎聘 Bot 的 worker 从官方预览逐页读 PDF，使用个人 MCP 对照账号记录，再打开项目卡片的编辑框核对字段。原私聊可以继续指出缺项，Bot 会沿用此次配对。持有人明确要求拟定缺失月份时可加 `--estimate-months`，估算会写明在草稿和线上描述中。

原 QQ 的「查看资料」可以翻看拟写入的卡片、职责和成果。确认后，worker 通过个人 MCP 保存，重新载入该账号的猎聘页面，逐项验证编辑框和卡片可见内容。仅有接口回执时，任务继续等待网页核验。

内置来源包括微软 Learn 的只读 MCP 和猎聘的账号 MCP。其他已核验端点可登记在私有状态目录的 `capability_sources.json`。下面示例使用绑定范围的写权限。`write_tools` 指定从成功响应提取回执编号的 JMESPath 表达式。需要单独登录的服务可加 `session`，指定显示名称 `name`、服务方授权页 `authorization_url`、凭证请求头 `header` 和用于验证账号的只读工具 `probe` 及其 `probe_arguments`。选择「仅本次」时，凭证加密保存在任务范围，结束时清除。选择「以后允许」并完成绑定后，账号凭证按当前用户、Bot 和版本单独加密保存；撤销授权会清除可复用凭证。

```json
{
  "example": {
    "aliases": ["example-docs"],
    "source": "https://example.org/docs",
    "endpoint": "https://example.org/mcp",
    "tools": ["search"],
    "write_tools": {"add_comment": "success && comment.id"},
    "write_bindings": ["已授权的私聊绑定ID"]
  }
}
```

任务完成后，操作者可用 `deepheart /skillify`（也可写作 `deepheart skillify`）生成一份可编辑的草稿。例如，`csdn-title` 是已完成的任务 ID，`method.md` 是操作者希望复用的方法。

```bash
deepheart /skillify csdn-title --name csdn-title-link --description '从 CSDN 搜索回执中提取文章标题和对应链接' --method method.md --output ./drafts
```

`--method` 可省略。草稿依据此次任务实际使用的步骤生成，具体业务做法可在 `drafts/csdn-title-link/SKILL.md` 中补充。也可以直接使用 Skill Creator 编写带 `name`、`description` 和正文的单份 `SKILL.md`。审阅后，用同一命令导入最终文件，输出包含实际文件路径、描述和 SHA-256。

```bash
deepheart skillify --from-file ./drafts/csdn-title-link/SKILL.md --output ./reviewed-skills
```

通过 `DEEPHEART_SKILL_CATALOG` 指定操作者签核的文档技能目录清单。JSON 顶层字段为 `local` 和 `sources`，每个条目填写绝对路径 `root`（上例为 `reviewed-skills` 的绝对路径）、来源标识 `source` 和按技能名索引的 `approvals`。每份签核填写导入结果中的 `sha256`、`description`、空权限列表 `permissions`、`reviewer` 和 `approval_ref`。缺岗时查找活跃或可复活的只读角色，再按顺序验证本地和可信镜像技能。

新技能须通过一次性 Linux 隔离探针，由官方 SkillsMiddleware 发现并读取签核的文档。探针只用固定响应，无模型服务和外连，也不给文件写入工具。`/usr/bin/python3` 须与 DeepHeart 使用同一 Python 主、次版本。Windows 或缺少非特权 bubblewrap、用户 cgroup 的 Docker 环境会跳过新技能并回到已有授权角色。已绑定的技能保留原文和摘要，供任务恢复。

签核可加 `"reuse": true`，授权这份零权限文档长期复用。前台缺岗或验证超时后由现有角色继续，P3 light worker 按签核声明去重补查，通过隔离验证后注册常驻只读角色。可复用内容只有签核正文和角色配置。每项任务的提示、文件和私有记忆都在各自范围内处理。没有长期复用签核的技能仍限定在单项任务内。

外部事件可调用 `deepheart trigger --source-id <source> --dedup-key <event-id> --repo <repo> --request <request> --test <program>`。现有 systemd timer 可以用同一入口，通过 `--every <seconds>` 生成时间段去重键。重叠策略可选 `skip`、`replace` 和 `queue_one`。

用 `deepheart events --task-id notes --after <cursor>` 读取队列事件，使用输出的 `next_cursor` 接续读取。加 `--follow` 可持续接收 JSON Lines。Python 接入可复用 `deepheart.channels.LocalChannels` 提供的任务、审批和事件接口。

## 统一记忆

使用 `uv run deepheart memory --help` 管理控制端规则、候选事实和作用域授权。已发布的规则按项目和角色生成只读投影。用 `memory grant` 发放短时授权文件，再将 `deepheart memory serve <grant-file>` 注册为本地 MCP stdio 服务。候选事实须通过 `memory confirm` 校验证据后才进入已确认记忆。

为项目启用自动记忆提炼时，在 light worker 设置 `DEEPHEART_AUTO_HARVEST_CONFIG`，指向操作者维护的 JSON 文件。配置支持工具与结构化输出的内部模型，并设置日或月预算。编码任务交付成功后，现有 P3 复盘用 LangMem 从已配对的测试与评审回执提炼待核实的项目候选。

```json
{"projects":[{"root":"/absolute/path/to/project"}]}
```

需要提炼业务事实时，可在项目配置中添加 `approved_notes`。每条说明提供 `task_id`、评审通过回执的 `review_artifact_id` 和最多 2,000 字符的 `text`。队列任务使用 `queue:<task-id>`，直接任务使用原 ID。worker 核对回执，对授权说明及提炼结果脱敏。自动提炼只消费控制字段和与该回执绑定的说明。使用 `deepheart memory candidates <repo>` 查看候选。

可选语义检索复用 LangGraph `SqliteStore` 和 `sqlite-vec`。在本机启动支持 OpenAI Embeddings 接口的离线服务，例如加载本地 BGE Small GGUF 的 `llama-server`。DeepHeart 控制端使用以下三个环境变量。

```bash
export DEEPHEART_MEMORY_EMBEDDING_URL=http://127.0.0.1:8081/v1
export DEEPHEART_MEMORY_EMBEDDING_MODEL=bge-small-local
export DEEPHEART_MEMORY_EMBEDDING_DIMS=384
```

配置值须对应本机服务的模型别名和向量维度。`memory_search` 保留全文匹配并用语义结果补充。索引按当前授权作用域读取已确认版本，首次检索会从既有数据库构建。返回前再按原库核对记录的当前版本和权限。短关键词、未配置本机服务或索引暂不可用时走全文检索。

## 本地大文档检索

在 Linux 宿主安装 `ripgrep`，检索 PDF 时另装 `poppler-utils`。Debian 和 Ubuntu 可通过 `sudo apt install ripgrep poppler-utils` 安装。程序在现有 Bubblewrap 和 cgroup 隔离中运行两个工具。

```bash
deepheart assist --request '找出交付期限并引用原文' --documents /absolute/path/to/authorized-docs
deepheart submit-assist --request '找出交付期限并引用原文' --documents /absolute/path/to/handbook.pdf
```

`--documents` 显式授权单个文件或目录。程序为本任务保存不可变快照，续跑、排队和并行分支共用该快照。本地目录中的 UTF-8 文本、带文本层的 PDF、Word（DOCX）、Excel（XLSX）和 PowerPoint（PPTX）均支持字面检索和文件过滤。结果最多 20 条，每条带文件、行号和原文件哈希，PDF 另标物理页码。目录最多 64 个文件，单文件 64 MiB，语料总计 128 MiB。仅含图片层的 PDF 需要另行 OCR。

PDF 和 Office 文件在提交时保存原始快照。读取正文由工作进程准备，重复查询或重启可复用同一份解析回执。文档正文、检索词和摘录保存在任务自己的证据链里。常规自动复盘继续记录角色、步数和终态等结构化指标。

### 本机只读 PDF 窗口

在支持 DeepHeart 沙箱的 Linux 和本机 X11/XWayland 上安装 `poppler-utils`、`python3-tk`、`xserver-xephyr`、`x11-xkb-utils`、`xkb-data` 和 `xauth`。使用任务的 PDF 快照 ID。普通 `submit-assist --input` 的收单回执在 `snapshot_ids` 中返回该 ID。

```bash
deepheart document view handbook <pdf-artifact-id> --first-page 1 --last-page 8 --timeout 120
```

每次可查看最多 24 个连续页。Poppler 在无显示、无网络的沙箱中把获准 PDF 渲染成受限 PNG。原生窗口只拿到这些图像和任务的私有 Xephyr 显示。操作者可翻页、缩放、关闭窗口或选择 **Return to DeepHeart**，也可用 `Ctrl+C` 取消。超时和退出会关闭显示并清理临时渲染页，原 PDF 快照仍可用于任务。控制进程意外退出后，`deepheart bot gc` 会清除过期暂存并保留正在查看的会话。

Linux 将新查看会话的锁绑定到临时目录，关闭后无需保留单独的锁文件。旧版查看会话仍按原来的锁与到期规则回收。

## 网页资料与人工续查

网页任务复用 Playwright 和原生 Linux Chromium，在独立的浏览器配置目录运行。配置 `DEEPHEART_PLAYWRIGHT_DIR` 指向官方 `playwright-core` 包目录，配置 `DEEPHEART_CHROMIUM_BIN` 指向可执行文件。宿主需要 Node.js、Chromium 运行库和前述 Linux 隔离能力。

在 Windows 或 Linux 上，`deepheart web search-csdn "Playwright 自动化测试" --browser-executable <Chromium可执行文件>` 会在 CSDN 的公开搜索框中提交关键词，返回一篇文章的标题、链接及标题来源。此命令使用 Node.js 和 `DEEPHEART_PLAYWRIGHT_DIR`，也可通过 `DEEPHEART_ATTENDED_BROWSER` 指定浏览器。

统一队列用 `deepheart request --task-id research --url https://example.com/ --request '整理这一个来源的主要观点'` 提交。浏览器 worker 用 `deepheart worker --pool browser` 领取。网页文本保存成任务快照后转交 `deepheart worker --pool light` 分析。在 `status research` 中查看等待交回的队列版本和浏览器版本，然后用 `deepheart browser-continue research --pause-version <version> --browser-version <version> --skip-interaction` 续查。

运行时回收会按保留期清理已结束浏览器的配置和过期中间快照。交付证据、已导出的证据和等待续查或接棒的会话继续保留。

`deepheart web start https://example.com/` 授权访问这一个公开 HTTPS 来源。同源 GET/HEAD 请求经过专用网关，其他来源与写请求会被拦截。`web status <id>` 查看任务、交回版本和只读产物 ID。`web events <id> --after <seq>` 可用事件游标订阅进度。`web export <id> <artifact-id> --output <new-file>` 导出网页文本或 PNG 截图。

普通查询表单可以保存截图和浏览器状态。操作者可用 `deepheart web resume <id> --version <version> --skip-interaction` 只读续查，或用 `--field q=report` 明确提交同源 GET 查询。浏览器进程在临时内存中运行，普通交回保留经核对的 Cookie、localStorage 和 IndexedDB 状态。进程中断后只允许只读续查。本地验收可用 `web start http://127.0.0.1:<port>/ --allow-loopback` 授权合成页面。

自动网页任务识别到常见登录、一次性口令或验证码控件时会关闭浏览器，留下对应版本的暂停并释放浏览器工作槽。直接任务可用 `deepheart web cancel <id> --version <version>` 取消，队列任务可用 `deepheart cancel <id>` 取消。认证暂停记录仅保留提交时授权的起始 URL 等安全元数据。旧版认证暂停的相关工件在任务状态、公开事件与证据导出中屏蔽，原审计工件及已导出的文件依其原有保留方式管理。

需要保留普通网页的内存状态时，在一个终端运行 `deepheart web start <url> --live 120`。收到任务 ID 和交回版本后，在另一个本机终端运行 `deepheart web live <id> --version <version> --view` 请求刷新截图。用 `--field q=report` 编辑原页的普通字段，查看最新版本后用 `--continue` 交回。`--cancel` 或到期关闭该浏览器会话。交回期间网络暂停。

交回期间也可运行 `deepheart web view <id>`，在本机浏览器主动打开命令打印的网址。面板显示对应版本的截图，可刷新、填写 `q`、`query` 等普通查询字段、交回或取消。填写会更新原页面，交回保留当前页状态。面板只在命令运行期间监听本机回环地址，到期关闭。

同一 Linux 工作站可主动运行 `deepheart web start <url> --desktop 120`，由 Xephyr 显示该任务独享的 Chromium 窗口。操作者在原页使用鼠标、键盘填写普通查询或使用页内筛选。第二个终端用 `deepheart web live <id> --version <version> --continue` 交回原页，或用 `--cancel` 关闭。窗口到期自动关闭，交回保存页面正文。人工操作期间关闭网络请求，浏览器使用临时内存 profile，桌面模式不保存截图或原始键入。

本机窗口需要可用的 X11/XWayland `DISPLAY`、Xephyr、`xkbcomp`、`xkb-data` 和 `xauth`。可用 `DEEPHEART_XEPHYR_BIN`、`DEEPHEART_XKBCOMP_BIN`、`DEEPHEART_XEPHYR_LIBRARY_DIR` 指向在验收目录解包的系统软件。父桌面由独立的 Xephyr 进程连接，Chromium 只得到子屏连接。此入口用于明确获准的普通页面，可拒绝常见登录和验证码控件。自绘控件或页面脚本仍由来源控制，凭据、验证码和远程接管不在本机交回的范围内。

### 本人操作 DeepSeek 并交回选中的文字

在有桌面会话的同一台电脑上，用支持从命令行加载解包扩展的 Chrome for Testing 或 Chromium。提交后由 browser worker 建立人工暂停。用 `deepheart status research` 查看 `pause_version`，把交回命令里的 `1` 换成实际版本。各命令使用同一个 `--state-dir`。

```powershell
deepheart request --attended-deepseek --task-id research --request '说明所选文字在页面上的用途'
deepheart worker --pool browser --once
deepheart web handoff research --pause-version 1 --open --browser-executable 'C:\path\to\chrome.exe'
```

`--open` 由 DeepHeart 启动独立浏览器并自动配对。`paired` 表示绑定成功，`opened` 表示这个标签页完成了 `https://chat.deepseek.com/sign_in` 的顶层导航。也可用环境变量 `DEEPHEART_ATTENDED_BROWSER` 提供本机可执行文件路径。交回窗口默认 600 秒，可用 `--timeout` 调整。

1. 在打开的 DeepSeek 原标签页自行登录或验证。选中愿意分享的页面文字后，点击浏览器工具栏中的 **DeepHeart DeepSeek Handoff**。工具栏里没有图标时，可在拼图形状的「扩展程序」菜单中找到它。也可以用右键菜单中的「预览并交回 DeepHeart」。
2. 核对预览里的任务、版本和原文，再点击「确认交回」。用 `deepheart worker --pool browser --once` 把文本快照转给 `deepheart worker --pool light`，再用 `deepheart status research` 查看分析结果。

交回只接收绑定原标签页顶层页面的一次非编辑区选区，最多 32 KiB。扩展把确认的文字发给运行在本机回环地址的 DeepHeart，结果记录 `operator_selected_text`。这个记录证明的是用户交回了选中的文字，平台登录状态由本人在官方页查看。配对码只能使用一次，超时或退出后可为仍在等待的同一版本重新发起交回。用 `deepheart cancel research` 结束任务。

选区与登录声明模式的 `--open` 使用本次任务独享的临时扩展和浏览器数据目录。配对后清理一次性码，交回、取消或到期时请求关闭该临时浏览器。目录未清理时，`cleanup_pending` 会报告路径。`deepheart bot gc` 回收有当前版本租约、已到期且能确认浏览器子树退出的目录及其专属锁，并在 `attended_browser_dirs_removed` 报告数量。控制进程强退后，监管进程可继续等浏览器自行关闭。旧版目录和无法取得退出证据的目录会保留。确认相应浏览器已关闭后可手动清理。

手工模式可用 `deepheart web handoff-extension --output ./deepheart-handoff-extension` 导出扩展。在桌面版 Chrome 或 Edge 加载已解压扩展，运行 `deepheart web handoff research --pause-version 1`，把 `pairing_code` 粘贴到扩展面板并点击「配对并打开 DeepSeek」。之后使用相同的选区和确认操作。

如果只验收登录，在 `deepheart request --attended-deepseek` 上加 `--login-only`。运行带 `--open` 的交回命令，看到 `opened` 后在官方页完成登录，再点工具栏扩展并选择「本人已登录」。也可在终端用 `deepheart web confirm-login <任务ID> --pause-version <版本>` 提交同一声明。登录专测要求同一版本先有项目打开登录页的回执，再有本人声明，之后由 browser worker 完成。普通研究任务上执行 `confirm-login` 只记录本人声明，原任务继续等待真实选区。同一场次可直接使用该命令，`deepheart status` 和 `deepheart events` 都可查看回执。

要验收官方聊天收发，可以使用 `--chat-check`。它使用项目已有的 Playwright 驱动启动独立的可见浏览器。Windows 和 Linux 都需要在 `PATH` 提供 Node.js，并将 `DEEPHEART_PLAYWRIGHT_DIR` 指向已安装的官方 `playwright-core` 包。仍用 `--browser-executable` 或 `DEEPHEART_ATTENDED_BROWSER` 指定浏览器。

在窗口中完成 DeepSeek 登录后，DeepHeart 会在新对话自动发送一条固定消息，等待该对话中与随机标记完全一致的助手回复。`--request` 用于任务说明。browser worker 会在任务结果中记录 `attended_chat_reply`、回复全文和 `deepseek-chat-reply.txt` 工件的 ID。

```powershell
$env:DEEPHEART_PLAYWRIGHT_DIR = 'C:\path\to\node_modules\playwright-core'
deepheart request --attended-deepseek --chat-check --task-id chat-check --request '验证 DeepSeek 聊天收发'
deepheart worker --pool browser --once
deepheart web handoff chat-check --pause-version 1 --open --browser-executable 'C:\path\to\chrome.exe'
deepheart worker --pool browser --once
deepheart status chat-check
```

`waiting_login` 表示正在等用户登录。`waiting_chat` 在状态变化时输出固定原因，例如验证控件可见、输入框未找到或已有草稿。`chat_claimed` 表示发送机会已领取，`chat_sent` 表示测试消息已出现在新对话中，`chat_confirmed` 表示已捕获匹配的助手回复。同一任务只领取一次发送机会，若领取后浏览器退出或超时，发送结果可能未知。

## 运行时存储

`RelayEngine`、`CodingWorker` 和本地任务入口接收 `RuntimeStoreProvider`，用于注册表、工件、幂等账本、记忆和队列。`CheckpointProvider` 提供 LangGraph 原生 `BaseCheckpointSaver` 和顶层任务 ID 的分页枚举。注入方可提供 `model_router`、`model_accounting`、`performance`、`skills`、`optimization` 和 `has_optimization`，让提交、执行、复盘与版本选择使用同一份持久化状态。仅提供 `model_charges` 的注入方继续提供费用及未结算数量。只实现原接口的注入方通过控制目录中的 SQLite 使用这些功能。

当前持久化实现为 SQLite。工作区、浏览器会话和隔离子进程的恢复文件由控制机文件系统管理，Muse 自主能力在状态目录下维护 `muse.sqlite`（自主心跳、跨天活动记忆 `bot_activity_log`、托管服务与自定义工具）、`muse-projects/`（按项目隔离的代码沙箱与 `.venv`）及 `muse-browser-profiles/`（持久化站点登录会话）。普通 CLI 已验证可用 LangGraph `InMemorySaver` 启动、续跑和导出，也可从独立于控制目录的 SQLite 根使用模型账本、复盘、优化和技能绑定。

`deepheart bot gc` 默认保留 30 天。到期且任务无法再续跑时，外层保留原终态检查点及逐棒审计，清理更早的检查点和任务所属的临时会话。待审批或可恢复任务继续保留。已审补丁和发布需要的 Git 对象仍可读取。旧会话无法确认归属时留存。SQLite 回收的页供后续写入复用，GC 不执行 `VACUUM`。注入的保存器可用原生 `prune` 保留终态。

## systemd 用户服务

生产主机可在独立的非 root 控制账号（例如 `deepheart-ctrl`）下安装服务。示例假定程序安装在该账号的 `~/deepheart`，通过 `uv sync --locked` 提供 `.venv/bin/deepheart`。控制目录由 `StateDirectory=deepheart` 在用户状态目录下创建，权限为 `0700`。三个 worker 共用这个状态目录。项目工作区、模型端点和 Git 发布授权仍按各自入口配置。

以控制账号运行 `deepheart preflight` 可检查共用的 Linux 隔离环境。它使用 worker 配置的 bubblewrap，在受 cgroup v2 限制的作用域中执行 `/usr/bin/true`。成功时输出 JSON，失败时以非零状态退出并说明原因。命令无需模型凭据。三个 systemd worker 单元启动前都会执行此检查。若服务因 `exec-condition` 被跳过，可从该单元的日志查看原因，修正后重新启动，已排队的任务会继续等待领取。

以控制账号登录后，复制 `deploy/systemd/` 下的单元和环境样本。将实际配置写入 `~/.config/deepheart/controller.env`，保留 `0600` 权限。凭据只供控制进程与其代理使用。

在控制台设置中可以查看每个池的在线 worker 数、最久排队时间和过期租约。有排队任务或过期租约且没有在线 worker 时，健康状态显示异常。遇到这种情况，先看对应单元的启动日志，检查 `DEEPHEART_BWRAP_BIN` 指向的程序在重启后是否仍可执行。

```bash
install -d -m 700 ~/.config/systemd/user ~/.config/deepheart
test -e ~/.config/deepheart/controller.env || install -m 600 deploy/systemd/controller.env.example ~/.config/deepheart/controller.env
install -m 644 deploy/systemd/deepheart-worker@.service deploy/systemd/deepheart-gc.service deploy/systemd/deepheart-gc.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now deepheart-worker@code.service deepheart-worker@light.service deepheart-worker@browser.service deepheart-gc.timer
```

若需在控制账号尚未登录时启动，由主机管理员按部署要求为该账号启用 linger。worker 重启后复用已保存的任务与租约，GC timer 在错过定时后补跑一次。向这些 worker 提交任务或检查事件时，CLI 使用同一 `--state-dir "${XDG_STATE_HOME:-$HOME/.local/state}/deepheart"`。可用 `systemctl --user list-timers` 和 `journalctl --user -u 'deepheart-worker@*.service'` 检查运行状态。[systemd 执行环境](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html) · [systemd 定时器](https://www.freedesktop.org/software/systemd/man/latest/systemd.timer.html)

## 验证范围

用 `uv run --locked pytest` 执行本地测试。原生客户端、隔离执行、固定模型响应、真实模型范围及待长期观察项见 [验证记录](docs/verification.md)。完整设计见 [架构文档](docs/architecture.md)。

### 多角色真人流程回归

在配置好真实 ACP 模型的 worker 环境中运行：

```bash
DEEPHEART_PERSONA_ACP_CONFIG="$HOME/.local/state/deepheart/acp_config.json" \
  uv run --locked pytest -v tests/test_live_personas.py
```

这组用例模拟门店、仓储、财务、销售、客服、人事、教学、产品、研发、社区运营、办公室、云运维、项目管理、采购、测试和编辑等角色。它们从网页派单接口、QQ 事件和微信消息进入，经过实际路由、worker 和回复流程。断言核对用户拿到的答案、外部查询结果、授权状态以及后续消息所属的会话。运行时使用临时状态目录和模拟的手机收发，外部只读查询会访问真实服务。配置 `DEEPHEART_TEST_NOTIFY_REDIS=1` 和通知服务的 Redis 连接即可将入站、回复队列切到真实 Redis，各场景使用独立键空间。

设置 `DEEPHEART_PERSONA_SEED=2` 可以更换基础业务题的数据，设置 `DEEPHEART_PERSONA_PARAPHRASE=1` 会让模型扮演这八类基础业务用户，重新组织提问。断言仍使用原始业务数据计算答案。用 `-k cloud_operator` 等 pytest 参数可单独复测一个场景。

`-k generated_profession` 让用户模型自行选择职业、编写工作情境。在同一个网页对话里，它先按交期和价格选供应方，再改为交付速度优先。测试程序独立生成报价、核算两次选择。也可以通过 `DEEPHEART_PERSONA_ROLE` 指定新职业，使用 `pytest -s` 查看抽到的职业。需要保留本轮结果时，在命令末尾加上 `--junitxml=persona-results.xml`。

两个故障场景分别模拟第一次派单超时、模型服务把重试日志夹在答复前。前者核对 GitHub 查询只执行一次，后者核对微信只收到用户要求的工单号。首次 ACP 派单等待模型答复的上限为 45 秒。遇到超时或无效 JSON，控制器可用原配置的剩余时间重新派单一次。
