# 用 LangChain 家族手撸本地版 Grok Bot（01）：能力拆解、总体架构与第一步骨架

Muse、Grok Bot 这类常驻型云端 Agent 只能按月付费订阅，跑在官方云端虚拟机里，既不能本地部署，也碰不到本地代码仓库和私有账号。本系列以开源项目 **DeepHeart** 最新代码为蓝本，用 **Python + LangChain 家族** 在本地从零复现同款能力，从能跑的最小玩具一步步做到 24 小时运行的工程系统。

---

## 一、Grok Bot / Muse 有什么？我们要复现什么？

把这类常驻型个人 Agent 的真实卖点拆开，核心一共 **7 块能力**。我们的落地原则是 **70% 复用 LangChain 家族与成熟组件，自己只写 30% 控制面胶水与安全护栏**：

| 产品核心能力 | 本地要复现的目标 | 实现方案（对应 DeepHeart 最新源码） |
| :--- | :--- | :--- |
| **1. 主控总管 + 多 Bot 协作**（一个主入口分流，多专才协同） | 花名册星标默认主 Bot 自动派单、信息不全先反问澄清、缺岗动态建只读角色；复杂任务走独立接力，上下文不串味 | **LangGraph** 单节点 `StateGraph` + `Command(goto)`；每棒现装 **DeepAgents**（`workflows/engine.py`、`workflows/connector_selection.py`、`bots/profiles.py`） |
| **2. 随身 IM 对话 + 主动提醒**（像聊天一样派活，有事主动找你） | 手机 QQ 私聊直接下任务（支持 `@Bot编号` 点名、超 5 秒发进度、多轮追问）；后台每 30 秒扫收件箱，有新邮件主动推送到 QQ | `qqbot-agent-sdk` + 本机 **Redis 8** 队列（`workflows/message_routing.py`、`workflows/notifications.py`、`capabilities/notifications/`） |
| **3. 接管个人账号与常用工具**（查邮件、搜资料、操作浏览器、看文档） | 外部账号连接器（IMAP + `JMESPath` 条件查邮件并追问正文、CSDN 搜索）、Playwright 浏览器与人工接管、本地大 PDF 检索；授权码由控制端加密隔离 | `capabilities/connections.py`、`capabilities/mailbox.py`、`runtime/connection_grants.py`（`Fernet` 加密）、`capabilities/browser/`、`capabilities/documents/` |
| **4. 独立写代码 & 强隔离环境**（不弄乱宿主机、不漏密钥） | 锁定基线的独立 Git 工作区 + 测试与审查打回闭环 + Linux 轻量沙箱（`bubblewrap + cgroup v2`，不套 Docker）+ ACP 接入 Claude Code / Codex | `runtime/workspace.py`、`runtime/sandbox.py`、`capabilities/coding/`、`runtime/acp/` |
| **5. 后台长任务 & 定时自动跑**（停电不丢、并发不撞车） | SQLite 持久化队列、幂等防重单、Worker 租约防撞车、断点续跑、定时去重触发 | `scheduling/scheduler.py`、`scheduling/conversations.py` + **LangGraph Checkpointer** + `systemd` |
| **6. 跨任务长期记忆 & 技能沉淀** | 统一记忆中枢（只存提炼后的规则与经验，内部 Bot 与外部代码工具共用）；跑通的方法整理成 `SKILL.md` 经隔离探针签核后复用 | **LangMem**（`memory/memory_harvest.py`）+ **FastMCP**（`memory/memory_mcp.py`）+ `/skillify`（`bots/skills/`） |
| **7. 高危审批、预算风控 & Web 控制台** | 高危操作（如推送主分支）暂停等人工确认；多模型按档路由、429 自动切备选、实时预算总闸；配套统一 Web 控制台 | **LangChain** `init_chat_model` / `with_fallbacks` / Callback 计费（`runtime/models/client.py`）+ `runtime/risk_policy.py` + Starlette/SSE + React 19（`frontend/`） |

---

## 二、总体轮廓与 10 篇分步实现路线

### 1. 系统数据流全景

```mermaid
flowchart TD
    In["三大入口 (Web 控制台 / QQ 私聊 / CLI 与定时触发)"] --> Gate["接单与路由 (星标主 Bot 自动派单 / @点名 / 缺信息反问澄清)"]
    Gate --> Q["队列调度层 (SQLite 任务队列与租约 / Redis IM 与通知队列)"]
    Q --> Engine["LangGraph 接力引擎 (唯一节点 run_bot + 模型路由与预算网关)"]
    Engine --> Exec["执行层 (独立 DeepAgents / ACP 调 Claude 与 Codex / IMAP 连接器 / 浏览器与 PDF)"]
    Exec --> Check{"执行结果"}
    Check -->|"交棒 / 审查打回"| Reg["Bot 通讯录 (复用或动态建新 Bot)"]
    Reg -->|"Command(goto)"| Engine
    Check -->|"高危写操作 / 需补全目标 / 需账号授权"| Pause["暂停等待人工确认 (Checkpointer 存档)"]
    Pause -->|"确认后恢复"| Engine
    Check -->|"完成"| Out["交付结果 / Git 补丁 / QQ 回复 + LangMem 提炼记忆"]
```

### 2. 代码目录骨架（6 层单向依赖）

项目把 Python 源码严格拆为 6 层，只允许上层调用下层，并由 `tests/test_architecture.py` 在每次测试时通过 Python AST 自动扫描拦截逆向引用和循环依赖：

```text
src/deepheart/
├── entrypoints/   # [L5] CLI、Starlette Web API/SSE、QQ 通知与会话入口、触发器
├── workflows/     # [L4] LangGraph 接力引擎、Worker、自动派单、消息路由、通知投递、GC
├── capabilities/  # [L3] 编码(Claude/Codex/ACP)、邮箱与连接器、QQ/邮件通知、浏览器、PDF、只读助手
├── bots/          # [L2] Bot 通讯录、星标主 Bot 配置、Skill 探针签核、绩效与灰度自优化
├── scheduling/    # [L1] SQLite 任务队列与租约、会话历史、通知状态与 Redis 队列
├── memory/        # [L1] 统一记忆库、规则投影、LangMem 收割与 Memory MCP
└── runtime/       # [L0] Linux 沙箱、Fernet 凭据加密、风险策略、模型预算网关、存储与 Checkpointer
```

### 3. 从玩具到工程：10 篇分步搭建路线

1. **第 01 篇（本篇）**：能力拆解、架构轮廓与 **Step 1 多 Bot 接力骨架**（零 API Key 本地跑通）。
2. **第 02 篇**：**SQLite 任务队列、Worker 租约（Lease）与暂停/澄清恢复**（解决防重单、并发抢单与中断恢复）。
3. **第 03 篇**：**Git 隔离工作区与审查返工闭环**（锁定基线、独立跑测、打回返工、导出可验证补丁）。
4. **第 04 篇**：**Checkpointer 断电续跑、多模型路由与预算网关**（接真实模型、429 备选切换、锁死花费上限）。
5. **第 05 篇**：**统一记忆中枢**（LangMem 事后提炼 + Memory MCP + `CLAUDE.md`/`AGENTS.md` 自动投影）。
6. **第 06 篇**：**React 控制台与星标主 Bot 自动派单**（Starlette + SSE、团队页自动分流、动态建角色与反问澄清）。
7. **第 07 篇**：**接管邮箱与 QQ 随身助手**（IMAP + `JMESPath` 条件查邮件/追问正文、`Fernet` 加密授权、QQ 私聊派单与新邮件主动推送）。
8. **第 08 篇**：**无 Docker 的 Linux 轻量沙箱与高危审批**（`bubblewrap + cgroup v2` 断网隔离、控制面代 `git push`、风险策略审批）。
9. **第 09 篇**：**外部重工具集成**（ACP 接入 Claude Code / Codex、Playwright 浏览器与人工接管、本地大 PDF 检索）。
10. **第 10 篇**：**技能沉淀、自优化与 24 小时常驻**（`/skillify` 三关探针、灰度回滚、4 级降温与 `systemd` 全套服务部署）。

---

## 三、Step 1 动手：先复现最核心的“多 Bot 接力骨架”

复现多 Bot 协作时先避开两个常见坑：
- **不写死静态多节点**（`coder -> reviewer -> doc`）：图编译后节点就固定了，运行中想动态新增一个角色时跳不进去。
- **不用 Subagent 嵌套套娃**：A 等 B、B 等 C 会让上下文不断膨胀，遇到暂停审批或进程重启极易断链。

DeepHeart 的解法是 **外层单节点 + 内层独立接力**：整张外层 LangGraph 只有 **1 个通用节点 `run_bot`**；每棒按通讯录临时组装一个干净的 `DeepAgents`，只输入上一棒的精炼交接单；交棒时立即退场释放上下文，由外层 `Command(goto="run_bot")` 切到下一棒。

下面分 3 步把最小骨架搭起来（完整可运行代码见仓库根目录 `demo_relay.py`，内置确定性脚本模型 `ScriptedLLM`，**无需 API Key** 即可验证控制流）。

### 第 1 步：建一本“纯通讯录”和“只读文件中转站”

`BotRegistry` 只负责登记和按职责查找，不挡在执行链路上；跨 Bot 交接文件只传只读快照 ID，不共享可写目录：

```python
@dataclass
class BotCard:
    bot_id: str
    name: str
    duty: str
    system_prompt: str
    tools: list[str]
    permissions: set[str] = field(default_factory=set)

class BotRegistry:
    def __init__(self) -> None:
        self._cards: dict[str, BotCard] = {}

    def register(self, card: BotCard, *, creator_id: str | None = None) -> None:
        # 权限只减不增：运行中新建的 Bot 权限只能是创建者的子集
        if creator_id is not None:
            extra = card.permissions - self._cards[creator_id].permissions
            if extra:
                raise PermissionError(f"权限越界：{extra}")
        self._cards[card.bot_id] = card

    def lookup(self, keyword: str) -> list[dict[str, Any]]:
        return [
            {"bot_id": c.bot_id, "name": c.name, "duty": c.duty}
            for c in self._cards.values()
            if any(tok in f"{c.bot_id} {c.name} {c.duty}".lower() for tok in keyword.lower().split())
        ]
```

### 第 2 步：定义接力状态与 4 个通用工具

外层 `RelayState` **故意不存 `messages` 聊天流水**，只传结构化交接单 `RelayBaton` 和防死循环计数 `hop_count`：

```python
class RelayBaton(TypedDict):
    from_bot: str           # 上一棒是谁
    goal: str               # 这一棒的目标
    summary: str            # 上一棒摘要
    artifact_ids: list[str] # 移交的只读文件 ID

class RelayState(TypedDict):
    user_request: str
    current_bot_id: str     # 当前轮到哪个 Bot
    baton: RelayBaton
    hop_count: int          # 当前棒数（配合 max_hops 防踢皮球）
    max_hops: int
    trace: list[str]
    final_answer: str
```

每个上场的 Bot 统一配 4 个极薄工具：`lookup_registry`（查通讯录）、`spawn_bot`（缺岗现场登记）、`handoff_bot`（交棒）、`finish_task`（交付）。交棒与交付必须加 `return_direct=True`，调用后直接结束本棒循环，不让大模型多废话一轮白耗 Token：

```python
@tool(return_direct=True)
def handoff_bot(to_bot_id: str, goal: str, summary: str, artifact_ids: list[str]) -> str:
    """交棒给下一棒并立即退出本棒。"""
    registry.get(to_bot_id)
    decision.update(
        action="handoff",
        to_bot_id=to_bot_id,
        baton=RelayBaton(from_bot=bot_id, goal=goal, summary=summary, artifact_ids=artifact_ids),
    )
    return f"已交棒给 {to_bot_id}"
```

### 第 3 步：4 行代码编译单节点 LangGraph

`run_bot` 每次按名片现装一个独立 `create_deep_agent`，跑完按 `decision` 返回 `Command(goto="run_bot")` 或 `Command(goto=END)`：

```python
def run_bot(state: RelayState) -> Command[Literal["run_bot", "__end__"]]:
    if state["hop_count"] >= state["max_hops"]:
        return Command(goto=END, update={"final_answer": "超过最大接棒次数，已熔断"})

    card = registry.get(state["current_bot_id"])
    inner_agent = create_deep_agent(
        model=llm_factory(card.bot_id),
        tools=bot_tools,  # 4 个通用工具 + card.tools 专属工具
        system_prompt=card.system_prompt,
        name=card.bot_id,
    )
    inner_agent.invoke({"messages": [{"role": "user", "content": prompt}]})

    if decision.get("action") == "handoff":
        return Command(
            goto="run_bot",
            update={
                "current_bot_id": decision["to_bot_id"],
                "baton": decision["baton"],
                "hop_count": state["hop_count"] + 1,
                "trace": [*state["trace"], f"棒{state['hop_count'] + 1}:{card.bot_id}"],
            },
        )
    return Command(goto=END, update={"final_answer": decision["final_answer"]})

builder = StateGraph(RelayState)
builder.add_node("run_bot", run_bot)
builder.add_edge(START, "run_bot")
graph = builder.compile(checkpointer=InMemorySaver())
```

### 运行验证

环境只需 Python 3.12+、Git 和 `uv`，在仓库根目录执行：

```bash
uv sync --locked
uv run --locked python demo_relay.py
```

实测输出轨迹（启动时通讯录只有 `coder` 和 `reviewer`，没有写文档角色）：

```text
第 1 棒：coder      -> 产出 code_v1（漏了空密码校验）-> 查通讯录命中 reviewer -> 交棒（本棒 7 条消息，结束即释放）
第 2 棒：reviewer   -> 只读查看 /inputs/code_v1/auth.py -> 查出空密码 Bug -> 交棒打回 coder（本棒 5 条消息）
第 3 棒：coder      -> 读 /inputs/review_v1/review.md -> 补上判空产出 code_v2 -> 再交 reviewer（本棒 5 条消息）
第 4 棒：reviewer   -> 复审通过 -> 查“文档”落空 -> 现场 spawn_bot 登记 doc_writer -> 交棒（本棒 9 条消息）
第 5 棒：doc_writer -> 刚新建的角色直接接棒 -> 调用 finish_task 交付最终结果（本棒 3 条消息）

完整接力链: 棒1:coder -> 棒2:reviewer -> 棒3:coder -> 棒4:reviewer -> 棒5:doc_writer
最终通讯录成员: ['coder', 'reviewer', 'doc_writer']
```

---

## 四、下一步做什么

这一步已经跑通了最底层的**多 Bot 接力 + 打回返工 + 动态建角色**骨架，但它现在还停在内存玩具阶段：重启即丢、重复提交会跑两遍、多进程会抢同一张单。

下一篇进入 **第 02 篇**：接入 **SQLite 任务队列、Worker 租约（Lease）和暂停/澄清恢复状态机**，先把任务接单和并发调度做稳。
