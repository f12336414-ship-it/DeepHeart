# DeepHeart 完整架构与实施总方案（最终定稿版）

> **一句话说清这是什么**：装在你自己一台 Linux 虚拟服务器上的个人自主智能体平台。底层基于 **Python + LangChain 家族（LangGraph + DeepAgents + LangMem + MCP）**，**70% 复用成熟开源组件，只写 30% 极薄核心控制面**。你只管向唯一入口提需求（可一次甩多条）和收结果，底层自动排班、接力交接、查通讯录找对口 Bot、缺岗自动找安全开源 Skill 生新 Bot、所有内部 Bot 与外部 Codex / Claude / AGY 共用同一个统一记忆中枢、干完还会自我复盘优化与闲置自动降温。

---

## 一、五条绝不违背的架构底线

1. **优先复用，内核极薄**：写代码交给 Codex / Claude / AGY，操网页/桌面交给 `browser-use` / Playwright MCP / `computer_use`，事件监听和大文档检索接现成开源 Skill/MCP，单 Bot 执行内核直接用 `deepagents`。
2. **注册中心只当通讯录**：只记谁负责什么、配了什么工具、当前状态与版本，绝不挡在执行主链路上。
3. **整机即外沙箱，内部强隔离**：不套重型 Docker；控制面独立账号独占密钥与数据库，每个 Bot 关在 `bwrap`（含断横向网络）+ `cgroup v2` 小黑屋里，文件交接只走只读快照。
4. **默认放行，只拦真危险**：日常读写、记记忆、改代码合并推送、生普通 Bot、常规自优化全自动跑（留审计版本可随时回滚），仅不可逆资金/对外发正式消息/删外部生产数据/改密钥与安全红线需人工确认。
5. **存储与对外入口全抽象**：底层存储先用 SQLite、对外先不绑定任何页面或 IM，后期换 PostgreSQL 或挂 Web / 飞书 / Telegram 均不改核心引擎。

---

## 二、四张核心流程图（人话版）

### 图 1：需求进来到出结果（排班 + 接力赛 + 复活/生新 Bot）

```mermaid
flowchart TD
    User["你提需求 (可一次发多条) / 外部定时事件"] --> Intake["前台接单层 (纯快模型零重工具：拆单 / 改或停旧任务)"]
    Intake --> Queue["外层任务队列 (4档优先级 / 分池限并发 / 同资源串行 / 心跳防丢)"]

    Queue --> RunNode["LangGraph 接力图：通用执行节点 run_bot"]
    RunNode --> ModelR["模型路由器 (按档位/能力/返工升档/预算降档/备用链选模型)"]
    ModelR --> Inner["现装独立 DeepAgents 跑本棒 (干净上下文 + 专属装备)"]

    Inner --> DoneCheck{"本棒干完后怎么走?"}
    DoneCheck -->|"需交接下一棒"| Lookup["翻通讯录找下一棒 (活跃区 -> 归档老兵复活 -> 缺岗现生或超时降级)"]
    Lookup -.->|"只读查询 / 新Bot登记"| Reg["Bot 注册中心 (纯通讯录：只记职责、装备、状态与版本)"]
    Lookup -->|"Command(goto) 换人 / Send 并行"| RunNode

    DoneCheck -->|"遇到极少数危险操作"| Ask["原生 interrupt 暂停找你确认 (释放槽位，不重跑已完成步骤)"]
    Ask -->|"你批准"| RunNode

    DoneCheck -->|"活全干完了"| Final["汇总最终结果交给你"]
```

### 图 2：同一台 Linux 虚拟服务器里，多个 Bot 怎么强隔离又怎么配合？

```mermaid
flowchart TD
    subgraph RT["Runtime 控制底座 (独立系统账号独占，底下任何 Bot 都偷看不了)"]
        Reg2["Bot 通讯录 (职责 / 装备 / 状态 / 版本)"]
        Queue2["队列、交接中转与账单总闸"]
        Vault["密码与密钥保险箱 (绝不发给任何 Bot 或外部代码工具)"]
        Mem["统一记忆中枢 (抽象存储，默认 SQLite)"]
        FileBox["只读文件中转站 (不可变快照)"]
        Proxy["统一上网出口代理 (域名规则)"]
    end

    subgraph Sandboxes["各 Bot 独立小黑屋 (bwrap 全隔离含断网 + cgroup v2 限内存CPU进程)"]
        SB1["编码 Bot 小黑屋 (独立 git worktree + 调 Claude/Codex/AGY)"]
        SB2["上网 Bot 小黑屋 (独立浏览器账号与虚拟屏 + 调 browser-use)"]
        SB3["其他常驻/临时 Bot 小黑屋 (只见自有目录与只读输入)"]
    end

    SB1 -.->|"翻通讯录"| Reg2
    SB2 -.->|"翻通讯录"| Reg2
    SB1 <-->|"交棒与只读文件 /inputs"| FileBox
    SB2 <-->|"交棒与只读文件 /inputs"| FileBox
    SB3 <-->|"交棒与只读文件 /inputs"| FileBox
    Mem <-->|"统一 Memory MCP + 规则投影 + 事后回流"| SB1
    Mem <-->|"统一 Memory MCP + 规则投影 + 事后回流"| SB2
    SB1 <-->|"命名空间内本地转发 -> 授权 UDS"| Proxy
    SB2 <-->|"命名空间内本地转发 -> 授权 UDS"| Proxy
    Vault -.->|"Runtime 自己代发高权请求与 git push"| Proxy
```

### 图 3：Bot 完整一生（生出来 → 自我优化 → 久不用降温/复活）

```mermaid
flowchart LR
    Lack["缺这个岗位"] --> Revive{"归档区有对口老 Bot?"}
    Revive -->|"有"| Wake["直接复活老兵 (保留原优化配方与 Skills)"]
    Revive -->|"没有"| Skill{"本地或可信镜像有适用的签核文档？"}
    Skill -->|"验证通过"| Birth["登记只读技能角色"]
    Skill -->|"未命中或验证超时"| General["现有角色用通用工具完成任务"]
    General --> Work
    General -.->|"任务完成后由人发起"| Draft["整理 SKILL.md，人工审阅后签核入库"]

    Wake --> Work["上岗干活 (自动记成功率、返工率、耗费、中途纠偏)"]
    Birth --> Work

    Work --> Opt["后台复盘出候选新版 vNext (锁死不放宽安全权限)"]
    Opt --> Eval{"历史案例验证 + 灰度观察"}
    Eval -->|"更好了"| Promote["自动转正新版"]
    Eval -->|"变差/报错"| Rollback["秒级自动回滚旧版"]

    Work --> Idle{"长时间没活干?"}
    Idle -->|"闲10分钟"| Sleep["休眠停进程 (内存归零)"]
    Sleep -->|"30天不用"| Arch["归档撤出活跃通讯录 + 清缓存"]
    Arch -->|"90天不用"| Cold["压包冷存省磁盘"]
    Cold -->|"180天不用"| Purge["清理冷存 (通用经验已留全局库)"]
```

### 图 4：统一记忆中枢怎么把内部 Bot、Codex、Claude、AGY 全部收编？

```mermaid
flowchart TD
    Hub["统一记忆中枢 (唯一事实源：只存提炼后的规则、事实、决策与踩坑，不堆原始流水)"]

    Hub <-->|"腿 1：实时查写 (4个通用工具 + 按身份隔项目权限)"| MCP["统一本地 Memory MCP 服务"]
    Hub -->|"腿 2：单底稿只读投影 (开机必看同一套最新规矩)"| Proj["自动生成 CLAUDE.md / AGENTS.md / USER.md"]
    Harvest["后台轨迹收割器 (LangMem 脱敏提炼 + 覆盖过时旧事实)"] -->|"腿 3：事后自动回流"| Hub

    MCP <--> Agents["内部所有 Bot  /  Codex  /  Claude Code  /  AGY  /  未来任意 Agent"]
    Proj --> Agents
    Agents -->|"任务摘要 + git diff / 本地增量会话"| Harvest
```

---

## 三、九大核心模块详细设计

### 模块 1：执行核心 —— 外层 LangGraph 单节点 + 内层独立 DeepAgents（进化版 Swarm）
- **为什么这么拼**：
  - 静态写死多节点（Node A → Node B）无法跳进运行中动态新生成的 Bot；
  - 纯用 `deepagents` 自带 subagent 是“俄罗斯套娃”，A 卡着等 B、子 Bot 之间不能直接交棒，且审批/重启易断链；
  - **外层极薄 LangGraph（约几十行，1 个通用节点 `run_bot`）+ 内层按名片现装的独立 `create_deep_agent`** 刚好两头占便宜。
- **接力与隔离机制**：
  - 每个 Bot 只收一份极简交接单 `RelayBaton`（目标、上一棒精炼摘要、只读文件 ID、剩余棒数/预算），完全看不到前面 Bot 的聊天流水，彻底不串味、不爆上下文。
  - 给每个 Bot 统一挂极薄接力工具：`lookup_registry`（翻通讯录）、`spawn_bot`（缺岗现生）、`handoff_bot(return_direct=True)`（交棒立刻下班，不浪费多余对话）、`finish_task(return_direct=True)`（交付结果）。
  - 外层 `run_bot` 根据工具意图返回原生 `Command(goto="run_bot")` 切下一棒（含打回返工），或用 `Send` 一拆多并行扇出。
- **关键兜底**：
  - 内外层共用持久化 `Checkpointer`，内层每棒/每并行路绑定固定子 `thread_id`（`任务ID:棒号:路号`），高危暂停批准后精准续跑，不重跑已完成步骤；
  - 一拆多并行（`Send`）允许**部分成功继续汇总**并标明失败项；
  - 全链路异步运行：每步检查 `Steer` 新指令；收到 `Cancel` 直接按该 Bot 的 `cgroup` 进程组连根端掉，不留孤儿进程。

### 模块 2：Bot 注册中心（纯通讯录）与默认种子 Bot
- **注册中心定位**：纯通讯录，存每个 Bot 的名片（ID、名称、职责说明、装备清单、模型档位、权限边界、生命周期状态、当前版本、历史绩效统计）。不挡在执行主链路上。
- **开机预置默认种子 Bot（免淘汰）**：
  - **编码 Bot**：写代码、跑测试、审代码（装备：Claude / Codex / AGY + 独立 `git worktree`，例如改代码调 Claude、审代码调 Codex）；
  - **上网/资料 Bot**：网页调研、填表、操作桌面软件、查本地大文档（装备：`browser-use` / Playwright MCP / `computer_use` + 现成开源只读检索工具）。
- **单入口结果交付**：无论底层接力多少棒、并行起多少个 Bot，用户只管向总入口发需求、收最终结果（后台留完整 Trace 按需排查）。

### 模块 3：多模型路由器（Model Router）
- **统一模型池配置**：把配置的所有模型登记到一张表（API Key 仍放 Sentinel 保险箱），标注 4 项：**能力档位**（`fast` 极速省钱 / `workhorse` 主力均衡 / `reasoning` 旗舰深思考 / `vision` 视觉 / `long_context` 超长窗）、**硬能力**（工具调用/识图/结构化输出/最大上下文）、**成本与优先级**、**实时健康熔断状态**。
- **4 步动态分配**：
  1. **优先级定档**：你本次临时指定 > Bot 名片声明的档位与硬能力（外部代码工具走其自身配置）；
  2. **动态升降档**：初次执行用默认档；被打回返工或连续失败自动升档切 `reasoning` 救场；审查类 Bot 可配置避开上一棒同厂模型实现**异构交叉审查**；快超日预算时 `P3` 后台任务自动降档到 `fast`/本地模型，保住 `P0/P1` 实时质量；
  3. **硬能力与健康过滤**：筛掉不支持所需能力或处于限流冷却（429/超时熔断 30–60 秒）的模型，按成本/优先级排好 **主模型 → 备选 1 → 备选 2** 回退链；
  4. **原生复用与反馈优化**：直接用 LangChain `init_chat_model` + `.with_fallbacks([...])` 实现秒级容灾；按 Bot 记录各模型的成功率与单次成本，回喂后台自我优化降本提效。

### 模块 4：Bot 全生命周期（复活 → 安全 Skill 生新 Bot → 自优化 → 4 级降温）
- 先在活跃通讯录查找能接棒的只读角色，再查可复活的归档角色。两处都未命中时，才查询操作者签核的技能目录。技能默认限当前任务使用，长期复用需在签核中声明。
- **找安全 Skill 与三关体检**：
  - 先查本地库，再查可信镜像。未命中或验证超时时，现有角色用已获授权的通用工具完成本次任务。
  - 控制端核对签核摘要、文档内容及权限，隔离环境中的 `SkillsMiddleware` 再实际发现并读取文档。
  - 任务完成后，操作者可发起 `/skillify`，也可用 Skill Creator 整理方法。人工审核后将该版 `SKILL.md` 签入既有目录。后台只补查已签核的文档。
  - **权限只减不增**：新 Bot 权限严格只能是创建者的子集。
- **自我优化闭环（绝不改崩）**：
  - 自动记账（成功率、返工率、步数/Token 成本、被你中途纠偏次数）；
  - 后台异步复盘（复用 `LangMem` 过程记忆思路），改 Prompt、换 Skill、调工具或模型档位，只生成**候选新版 `vNext`**（**硬锁死：严禁放宽原有安全权限**）；
  - 拿历史失败/典型案例回放验证 + 灰度观察：更好自动转正同步通讯录，变差秒级回滚旧稳定版。
- **闲置 4 级降温**：
  - 临时 Bot 干完立刻注销删目录；
  - 常驻 Bot（种子/固定/活跃定时任务除外）：闲 10 分钟停进程省内存（`IDLE`）→ 30 天撤出活跃通讯录清缓存（`ARCHIVED`，可复活）→ 90 天压包冷存（`COLD`）→ 180 天清理冷存包（`PURGED`，通用经验已留全局库）；长期空跑无产出的定时 Bot 自动提醒你停用。

### 模块 5：前台非阻塞接单与外层持久化优先级队列
- **职责清晰分工**：外层队列管**多笔大任务之间**怎么排班，内层 LangGraph 管**单笔任务内部**怎么接力。
- **前台接单层（严禁挂重工具）**：只读活跃任务表与通讯录，用 `fast` 模型秒级完成：识别是新单还是对运行中任务的 **改方向（Steer）/叫停（Cancel）**、把复合需求拆成 Task DAG（独立并行、有依赖排队）、翻通讯录定第一棒、立刻回执。
- **队列排班规则**：
  - **4 档优先级**：`P0 紧急控制与审批恢复` > `P1 你的实时需求` > `P2 内部协作` > `P3 后台定时/事件/复盘`；
  - **3 类独立并发池**：轻量 Bot 池、浏览器虚拟屏池、外部代码工具池，互不挤占拖死；
  - **冲突资源串行锁**：命中同一常驻 Bot 会话、同一浏览器登录账号或同一仓库合并推送时按 `resource_key` 自动排队；
  - **24/7 保命机制**：队列落盘 + Worker 心跳 Lease（服务器重启自动续跑）；外部事件带 `dedup_key` 去重防抖与定时任务防重入（`skip / replace / queue_one`）；上游失败通知下游停手并报现场；全局日/月账单总闸。

### 模块 6：专属 Linux 虚拟服务器内 Bot 间强隔离与外部工具闭环（无 Docker）
- **整机即外层沙箱**：选用 KVM 完整内核 Linux（如 Debian 12/13），启动自检 `bwrap + cgroup v2`。
- **控制面独占**：跑在独立系统账号 `deepheart-ctrl` 下，核心数据与密钥目录 `0700` 锁死，底下所有 Bot 与外部代码工具物理不可见。
- **单 Bot 强隔离小黑屋**：
  - `bwrap` 隔离文件系统、PID、IPC 与**网络（`--unshare-net`）** + `--clearenv` + `--die-with-parent`，彻底断绝 Bot 经 `127.0.0.1` 横向攻击控制面或其他 Bot 端口；
  - 内部通信一律走按 Bot 单独绑定的 Unix Domain Socket（UDS）；需上网的 Bot 在自身网络命名空间内挂极薄本地转发（私有 `127.0.0.1 -> 宿主机 UDS 出口代理`），对 `pip`/浏览器 100% 透明兼容；
  - `cgroup v2`（`systemd-run --scope`）硬限每 Bot 内存、CPU、进程数，防 OOM 或 Fork Bomb 拖垮整机；
  - 跨 Bot 文件交接只走宿主机不可变快照库（`--ro-bind` 到 `/inputs/`），绝不共享可写目录。
- **外部强工具安全闭环**：
  - **写代码（Codex / Claude / AGY）**：跑在独立受限用户/`bwrap` 下，仅挂载独立 `git worktree`、自身认证目录与受控 Memory MCP，**不给 Git 推送密钥**；测试与审查通过后，由 **Runtime 控制面带保险箱代执行合并与 `git push`**（免弹窗且保密钥）；未达标按双向 `session_id` 原会话返工。
  - **操网页/桌面（`browser-use` / Playwright MCP / `computer_use`）**：框架仅注入该 Bot 独立的浏览器账号目录和虚拟屏号（一机多屏防串号），并在遇到登录/验证码时通过 `LiveViewPort` 交由人工接管。
  - **事件源与大文档知识库**：全部接入现成开源 Skill / MCP（只读挂载），绝不塞进个人记忆库。

### 模块 7：统一记忆中枢（1 个总账本 + 3 条接入腿 + 抽象存储层）
- **唯一事实源**：只存提炼后的规则、事实、决策、踩坑经验与技能索引（**不把各家 Agent 几百 MB 原始聊天流水混进中枢**，原始日志各自归档备查），按 `bot` 私有 / `space` 项目共享 / `global` 全局做 3 级 ACL 强控制。
- **3 条接入腿收编所有 Agent（内部 Bot / Codex / Claude / AGY / 未来新 Agent）**：
  1. **腿 1 · 统一本地 Memory MCP**：提供 `memory_search / memory_get_rules / memory_save / memory_recent` 4 个通用工具，拉起不同 Agent 时带身份与 `space_id` 令牌隔离项目权限；
  2. **腿 2 · 单底稿自动投影**：中枢维护唯一核心规则底稿，拉起外部 Agent 时自动只读生成其原生认的文件（`CLAUDE.md` / `AGENTS.md` / `USER.md`），保证开机规矩完全统一；
  3. **腿 3 · 后台轨迹收割器**：任务结束后用 `LangMem` 异步扫摘要、`git diff` 与报错修复（可选增量扫本地 `~/.claude/`、`~/.codex/` 会话），脱敏去重、用新事实覆盖过时旧事实并回流中枢（默认过滤不可信网页正文防注入污染）。
- **4 层记忆 + 存储接口抽象**：工作记忆（Checkpointer 压缩）+ 核心规则本（`MemoryMiddleware`）+ 长期回忆库（`BaseStore` + `LangMem` 混合检索）+ Skills 技能本（`SkillsMiddleware`）；底层存储全部接口化，默认用 **SQLite（WAL + FTS5 + `sqlite-vec`）** 零运维起步，随时无侵入切 PostgreSQL + `pgvector`。

### 模块 8：极简安全、Bot 配方分享与对外抽象端口
- **不烦人的安全策略（默认自主 + 可回滚）**：
  - 日常读写、记记忆、改代码合并推送、生普通 Bot、常规自优化全自动放行并记录审计版本；
  - 默认仅在 **付钱下单、代表你对外发正式邮件/公开消息、不可逆删外部生产数据、新增凭据/放宽域名白名单/改核心安全红线** 或 `Auto-review` 检出疑似注入告警时暂停找你确认（清单随时可配）；
  - 所有密码/Token 只存控制面 `CredentialBroker` 永不进子进程环境；外部写工具配幂等键账本防崩溃重放。
- **Bot 配方分享**：导出纯配方包（`blueprint + manifest + skills + env.spec`），强制剥离密钥、记忆、历史与私有文件；导入默认未激活，且把原包所有放行权限**强降为需确认**；未来活体多人共享预留按人头隔离会话、记忆、工作区与预算的口子。
- **对外接口全抽空 + 自动保洁 GC**：只暴露 4 个对外抽象端口（`TaskChannel` / `ApprovalChannel` / `EventStream` / `LiveViewPort`）+ 1 个通用 `TriggerSource` 入口，后期随便接 Web / 桌面 / 飞书 / Telegram；后台 GC 定期清理废弃临时 Bot 目录、已合 `git worktree` 和过期快照。

---

## 四、技术栈分工与工程目录骨架

### 复用边界（70% 复用，30% 薄胶水）
- **直接复用**：`langgraph`（状态图/`Command`/`Send`/Checkpointer/`BaseStore`）、`deepagents`（`create_deep_agent`/`BaseSandbox`/`Skills`/`Memory`/`HumanInTheLoop`）、`langmem`（热路径工具与后台提炼复盘）、`langchain`（`init_chat_model`/`with_fallbacks`）、`langchain-mcp-adapters`、Linux 原生 `bubblewrap` + `systemd-run (cgroup v2)` + `socat` + `Xvfb/noVNC`、外部 Codex / Claude Code / AGY / `browser-use` / `computer_use`。
- **自己写的薄核心**：存储与对外端口抽象、`BwrapSandbox` 与 UDS 出口代理、纯通讯录与进化版 Swarm 接力图、前台 Intake 与优先级队列、多模型路由器、统一记忆中枢（MCP + 投影 + 收割器）、Skill 三关体检与自优化回滚、Bot 配方导出导入。

### 代码目录骨架（Python · 6 级严格分层有向无环图）
> 顶层依赖仅允许严格向下（由 `tests/test_architecture.py` 通过 AST 自动拦截）：`L5 entrypoints` → `L4 workflows` → `L3 capabilities` → `L2 bots` → `L1 scheduling / L1 memory` → `L0 runtime`（`scheduling` 与 `memory` 互不依赖，包级与模块级零循环依赖）。

```text
deepheart/
├── pyproject.toml
├── docs/architecture.md
├── src/deepheart/
│   ├── entrypoints/       # [L5] CLI、任务与审批接口、事件触发、生命周期与技能编排入口
│   ├── workflows/         # [L4] 任务规划、接力引擎、队列 Worker、并行分支、复盘与运行时 GC/Stores
│   ├── capabilities/      # [L3] 执行任务所需的工具能力
│   │   ├── coding/        # 编码、测试、工作区协调与 Git 发布
│   │   ├── browser/       # 浏览器、交互扩展、认证接管与虚拟屏
│   │   ├── documents/     # 文档检索与只读预览
│   │   └── assistant/     # 只读助手编排与隔离运行入口
│   ├── bots/              # [L2] 角色注册、权限校验与配方
│   │   ├── skills/        # 技能检索、三关探针签核与装配
│   │   └── lifecycle/     # 使用统计、效果评估与自优化（canary/回滚）
│   ├── scheduling/        # [L1] 优先级队列、租约控制与触发去重
│   ├── memory/            # [L1] 项目记忆、检索、收割、管理与 Memory MCP
│   └── runtime/           # [L0] 沙箱、安全红线、工作区、错误/线程契约与脱敏
│       ├── models/        # 模型网关、路由、预算与客户端构造
│       └── storage/       # 存储接口契约、Checkpointer、产物与幂等效应账本
└── tests/                 # 含 test_architecture.py 依赖拓扑与零环 AST 守护
```

---

## 五、分 5 步实施与真实验收路线

> 每一步做成可独立运行的垂直切片；明确区分**单元测试（逻辑正确）**与**Linux 虚拟服务器实测（隔离/进程/外部工具真实有效）**。

1. **第 1 步 · 底座、强隔离小黑屋与通讯录**
   - 落地：抽象存储接口 + SQLite 实现、Bot 通讯录（含归档状态）、`BwrapSandbox(BaseSandbox)` + `cgroup v2` + `--unshare-net` 与 UDS 出口代理、只读 `/inputs` Artifact 快照库。
   - **真实验收（Linux 实测）**：起两个隔离 Bot，实测 Bot A 读不到控制面目录和 Bot B 文件、连不上 `127.0.0.1`、改不动 `/inputs` 只读文件、写死循环 OOM 只杀自己不崩宿主机、经本地转发代理可正常按白名单访问外网。

2. **第 2 步 · 进化版 Swarm 接力图、模型路由与非阻塞队列**
   - 落地：对外抽象端口 + 极简 CLI 调试壳；多模型路由器（`init_chat_model` + `with_fallbacks` + 返工升档/超预算降档）；前台非阻塞 Intake + 4 档优先级分池队列（Lease 心跳 + 异步 `Steer/Cancel` 组杀进程 + 账单总闸）；外层 LangGraph 单节点接力图（`Command(goto)` + `Send` 部分失败汇总 + 共享 Checkpointer 固定子 `thread_id`）+ 默认种子 Bot + 可配置高危拦截。
   - **真实验收**：一次连发 3 个复合需求并半路改方向/叫停，验证并行不堵车、跨棒上下文隔离、打回返工自动升档、高危暂停后重启进程不重跑已完成步骤。

3. **第 3 步 · 外部强工具与统一记忆中枢（1 中枢 + 3 条腿）**
   - 落地：编码 Bot 接入 Codex / Claude / AGY（独立 `git worktree` + 隔离运行无推送密钥 + 双向 `session_id` 返工 + 控制面代 `merge/push`）；上网 Bot 隔离封装 `browser-use` / `computer_use` 与 `LiveViewPort`；统一记忆中枢（本地 Memory MCP + `CLAUDE.md`/`AGENTS.md`/`USER.md` 自动投影 + `LangMem` 后台轨迹收割与脱敏）。
   - **真实验收**：Claude 写代码 → Codex 交叉审查打回 → 修复复审通过 → 控制面自动推送，全程实测代码进程拿不到 Git 密钥，且 Codex 开机即读到投影规则并经 MCP 查到 Claude 刚沉淀的记忆。

4. **第 4 步 · 自主进化与全生命周期闭环**
   - 落地：归档老兵复活优先 + 开源 Skill 检索与三关安全体检（含实时超时降级兜底）+ Bot 生成器自动入册；后台复盘出候选版 `vNext` + 历史案例回归验证 + 变差秒回滚；4 级闲置降温与自动保洁 GC + 定时空跑提醒。
   - **真实验收**：投喂含提示词注入/偷读 `.env` 的恶意 Skill 必须被三关拦截；提新岗位需求自动搜安全 Skill 生新 Bot 入册上岗；模拟候选新版变差触发自动秒回滚；验证闲置降温与复活老兵链路。

5. **第 5 步 · 配方分享、事件防风暴与总验收**
   - 落地：Bot 配方包脱敏导出与导入权限强降级、`TriggerSource` 事件去重防抖与定时防重入、全链路长跑压测与资源泄漏检查，交付干净底座供后期自由挂载 Web / IM 页面。
