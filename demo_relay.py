"""
DeepHeart 独立接棒逻辑最小可运行 Demo（真实 LangGraph + DeepAgents + Command(goto)）

演示 5 件事（不套娃、不写死节点、上下文彻底隔离）：
1. 注册中心只是“纯通讯录”：开机默认只有 coder（配 Claude）和 reviewer（配 Codex）
2. 独立接棒：coder 写完代码 -> 翻通讯录找到 reviewer -> 调 handoff_bot 立刻退场，外层用 Command(goto) 切给 reviewer
3. 打回返工：reviewer 调 Codex 查出空密码 Bug -> 调 handoff_bot 打回给 coder 修复，不嵌套调用栈
4. 动态生新 Bot 立刻接棒：复审通过后需要写更新说明，翻通讯录查不到 -> 现场 spawn_bot 生出 doc_writer 注册入册 -> 同一张已编译的 LangGraph 图直接跳进去执行！
5. 上下文隔离 + 只读文件交接：每棒都是独立的 create_deep_agent 实例，只收到精炼交接单与只读文件，绝不串聊天记录。

运行方式：
    uv run --with langgraph --with deepagents --with langchain-core python demo_relay.py
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Literal, TypedDict

from deepagents import create_deep_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command


# ============================================================================
# 1. 注册中心（纯通讯录：只记谁负责什么、有什么工具，不参与干活）
# ============================================================================


@dataclass
class BotCard:
    bot_id: str
    name: str
    duty: str  # 职责描述（供其他 Bot 翻通讯录匹配）
    system_prompt: str
    tools: list[str]  # 这个 Bot 手里配了哪些专属装备（如 claude_code / codex_review）
    lifecycle: Literal["persistent", "ephemeral"] = "persistent"
    permissions: set[str] = field(default_factory=set)  # 权限集合（子 Bot 只能是子集）


class BotRegistry:
    """全员通讯录：只做登记和查询，不挡在执行主链路上。"""

    def __init__(self) -> None:
        self._cards: dict[str, BotCard] = {}

    def register(self, card: BotCard, *, creator_id: str | None = None) -> None:
        # 权限只减不增：新 Bot 权限绝不能超过创建它的人
        if creator_id is not None:
            creator = self._cards[creator_id]
            extra = card.permissions - creator.permissions
            if extra:
                raise PermissionError(f"权限越界：{card.bot_id} 试图申请超出 {creator_id} 的权限 {extra}")
        self._cards[card.bot_id] = card
        print(f"  [通讯录] 已登记 Bot: {card.bot_id} ({card.name}) | 职责: {card.duty} | 装备: {card.tools}")

    def get(self, bot_id: str) -> BotCard:
        if bot_id not in self._cards:
            raise KeyError(f"通讯录里没有这个 Bot: {bot_id}")
        return self._cards[bot_id]

    def lookup(self, keyword: str) -> list[dict[str, Any]]:
        """任意 Bot 干完活，翻通讯录查下一棒该找谁。"""
        hits = []
        for c in self._cards.values():
            text = f"{c.bot_id} {c.name} {c.duty} {' '.join(c.tools)}".lower()
            if any(tok in text for tok in keyword.lower().split()):
                hits.append({"bot_id": c.bot_id, "name": c.name, "duty": c.duty, "tools": c.tools})
        return hits

    def list_all(self) -> list[dict[str, str]]:
        return [{"bot_id": c.bot_id, "name": c.name, "duty": c.duty} for c in self._cards.values()]


# ============================================================================
# 2. 宿主机只读文件中转站（跨 Bot 绝不共享可写目录，只传不可变快照）
# ============================================================================


class ReadonlyArtifactBox:
    def __init__(self) -> None:
        self._files: dict[str, tuple[str, str]] = {}  # artifact_id -> (filename, content)

    def put(self, artifact_id: str, filename: str, content: str) -> str:
        self._files[artifact_id] = (filename, content)
        return artifact_id

    def read_only_view(self, artifact_ids: list[str]) -> dict[str, str]:
        view: dict[str, str] = {}
        for aid in artifact_ids:
            if aid in self._files:
                fname, content = self._files[aid]
                view[f"/inputs/{aid}/{fname}"] = content
        return view


# ============================================================================
# 3. 接力状态（极简：只存接力棒，绝不把每个 Bot 的聊天记录堆进公共 State）
# ============================================================================


class RelayBaton(TypedDict):
    from_bot: str
    goal: str  # 这一棒具体要干啥
    summary: str  # 上一棒干完了啥（精炼摘要）
    artifact_ids: list[str]  # 移交的只读文件 ID


class RelayState(TypedDict):
    user_request: str
    current_bot_id: str  # 当前轮到谁跑
    baton: RelayBaton  # 接力棒（干净的结构化交接单）
    hop_count: int  # 当前第几棒（防两个 Bot 互相踢皮球死循环）
    max_hops: int
    trace: list[str]  # 接力轨迹（方便观察）
    final_answer: str


# ============================================================================
# 4. 模拟大模型（为了让 Demo 无需 API Key 就能真实跑通 DeepAgents + LangGraph）
#    真实上线时只需把这里换成 ChatOpenAI / ChatAnthropic / 模型档位路由即可
# ============================================================================


class ScriptedLLM(BaseChatModel):
    """按脚本返回真实 tool_calls 的确定性模型，用于验证框架控制流。"""

    bot_label: str
    steps: list[AIMessage]
    cursor: int = 0

    @property
    def _llm_type(self) -> str:
        return f"scripted-{self.bot_label}"

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedLLM:
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        idx = min(self.cursor, len(self.steps) - 1)
        self.cursor += 1
        return ChatResult(generations=[ChatGeneration(message=self.steps[idx])])


# ============================================================================
# 5. 进化版 Swarm：1 个通用节点 + 查通讯录动态装配 DeepAgents + Command(goto) 接棒
# ============================================================================


def build_relay_graph(
    registry: BotRegistry,
    artifacts: ReadonlyArtifactBox,
    llm_factory: Any,
):
    """整张外层 LangGraph 只有 1 个通用执行节点，却能无缝跳转任何未来新生成的 Bot！"""

    def run_bot(state: RelayState) -> Command[Literal["run_bot", "__end__"]]:
        bot_id = state["current_bot_id"]
        hop = state["hop_count"]
        if hop >= state["max_hops"]:
            return Command(
                goto=END,
                update={"final_answer": f"[熔断] 交接超过最大棒数 {state['max_hops']}，防止踢皮球死循环。"},
            )

        card = registry.get(bot_id)
        baton = state["baton"]
        ro_files = artifacts.read_only_view(baton["artifact_ids"])

        print(f"\n================ 第 {hop + 1} 棒：{card.name} ({bot_id}) 上场 ================")
        print(f"  收到交接单 <- 来自: {baton['from_bot']}")
        print(f"  本棒目标   : {baton['goal']}")
        print(f"  上一棒摘要 : {baton['summary']}")
        print(f"  只读输入   : {list(ro_files.keys())}")

        # 用来承接本棒 Bot 的交接决定（写完立刻触发外层 Command(goto)，当前 Bot 直接下班）
        decision: dict[str, Any] = {}

        # --- 所有 Bot 共通的 4 个极薄“通讯录 + 接棒”工具 ---

        @tool
        def lookup_registry(keyword: str) -> str:
            """翻一下注册中心通讯录，查有没有负责某项职责的 Bot。"""
            hits = registry.lookup(keyword)
            print(f"  [{bot_id}] 翻通讯录({keyword!r}) -> 命中: {[h['bot_id'] for h in hits]}")
            return json.dumps(hits, ensure_ascii=False)

        @tool
        def spawn_bot(new_bot_id: str, name: str, duty: str, system_prompt: str, tools_needed: list[str]) -> str:
            """通讯录查不到对口 Bot 时，现场生成一个新 Bot 并去通讯录登记。"""
            new_card = BotCard(
                bot_id=new_bot_id,
                name=name,
                duty=duty,
                system_prompt=system_prompt,
                tools=tools_needed,
                lifecycle="ephemeral",
                permissions={"read_artifacts"},  # 严格权限衰减：只能是创建者权限子集
            )
            registry.register(new_card, creator_id=bot_id)
            return json.dumps({"registered": new_bot_id, "duty": duty}, ensure_ascii=False)

        @tool(return_direct=True)
        def handoff_bot(to_bot_id: str, goal: str, summary: str, artifact_ids: list[str]) -> str:
            """把接力棒交给下一棒 Bot，自己立刻下班释放资源（不套娃等待）。"""
            registry.get(to_bot_id)  # 校验目标确实在通讯录里
            decision["action"] = "handoff"
            decision["to_bot_id"] = to_bot_id
            decision["baton"] = RelayBaton(
                from_bot=bot_id,
                goal=goal,
                summary=summary,
                artifact_ids=artifact_ids,
            )
            print(f"  [{bot_id}] 交出接力棒 -> 下一棒: {to_bot_id} | 附带文件: {artifact_ids}")
            return f"已交棒给 {to_bot_id}"

        @tool(return_direct=True)
        def finish_task(final_answer: str) -> str:
            """最后一棒确认活全干完了，直接向用户交付最终结果。"""
            decision["action"] = "finish"
            decision["final_answer"] = final_answer
            print(f"  [{bot_id}] 活全干完，准备交付最终结果！")
            return "已完成交付"

        # --- 按这个 Bot 名片里的装备清单，挂载专属外部强工具 ---
        bot_tools: list[Any] = [lookup_registry, spawn_bot, handoff_bot, finish_task]

        if "claude_code" in card.tools:
            @tool
            def claude_write_code(version: str, code: str) -> str:
                """编码 Bot 专属工具：调用外部 Claude 在独立 worktree 写代码并存为只读快照。"""
                aid = f"code_{version}"
                artifacts.put(aid, "auth.py", code)
                print(f"  [{bot_id}] 调用装备 [Claude] 产出代码快照: {aid}")
                return json.dumps({"artifact_id": aid})

            bot_tools.append(claude_write_code)

        if "codex_review" in card.tools:
            @tool
            def codex_review_code(artifact_id: str) -> str:
                """审查 Bot 专属工具：调用外部 Codex 审查只读代码快照。"""
                view = artifacts.read_only_view([artifact_id])
                code = next(iter(view.values()), "")
                if "if not password:" not in code:
                    report = "发现高危 Bug：未拦截空密码，请补充 `if not password:` 校验。"
                    artifacts.put("review_v1", "review.md", report)
                    print(f"  [{bot_id}] 调用装备 [Codex] 审查 {artifact_id} -> 不通过（发现空密码 Bug）")
                    return json.dumps({"passed": False, "report_id": "review_v1", "detail": report}, ensure_ascii=False)
                print(f"  [{bot_id}] 调用装备 [Codex] 审查 {artifact_id} -> 通过！")
                return json.dumps({"passed": True, "detail": "代码逻辑与边界校验全部通过"}, ensure_ascii=False)

            bot_tools.append(codex_review_code)

        # --- 为本棒动态组装一个完全独立的 DeepAgents 实例（干净上下文，零串味！） ---
        inner_agent = create_deep_agent(
            model=llm_factory(bot_id),
            tools=bot_tools,
            system_prompt=card.system_prompt,
            name=bot_id,
        )

        # 只把“精炼交接单 + 只读文件清单”喂给本棒，完全看不到前面 Bot 的聊天记录
        prompt = (
            f"用户总需求：{state['user_request']}\n"
            f"上一棒({baton['from_bot']})交给你的目标：{baton['goal']}\n"
            f"上一棒摘要：{baton['summary']}\n"
            f"你收到的只读文件：{json.dumps(ro_files, ensure_ascii=False)}\n"
        )
        inner_result = inner_agent.invoke({"messages": [{"role": "user", "content": prompt}]})
        print(f"  [{bot_id}] 独立上下文消息数: {len(inner_result['messages'])} 条（本棒结束即释放，不污染下一棒）")

        new_trace = [*state["trace"], f"棒{hop + 1}:{bot_id}"]

        # --- 核心：用外层 LangGraph 原生 Command(goto=...) 完成真正的独立接棒！ ---
        if decision.get("action") == "handoff":
            return Command(
                goto="run_bot",
                update={
                    "current_bot_id": decision["to_bot_id"],
                    "baton": decision["baton"],
                    "hop_count": hop + 1,
                    "trace": new_trace,
                },
            )

        if decision.get("action") == "finish":
            return Command(
                goto=END,
                update={
                    "final_answer": decision["final_answer"],
                    "trace": new_trace,
                },
            )

        # 兜底：如果 Bot 直接输出文字没调 finish_task
        last_text = getattr(inner_result["messages"][-1], "content", "")
        return Command(goto=END, update={"final_answer": str(last_text), "trace": new_trace})

    builder = StateGraph(RelayState)
    builder.add_node("run_bot", run_bot)
    builder.add_edge(START, "run_bot")
    return builder.compile(checkpointer=InMemorySaver())


# ============================================================================
# 6. 运行一场完整的 5 棒接力演示
# ============================================================================


def main() -> None:
    registry = BotRegistry()
    artifacts = ReadonlyArtifactBox()

    print("=== 系统冷启动：注册默认种子 Bot（注意：此时通讯录里还没有写文档 Bot） ===")
    registry.register(
        BotCard(
            bot_id="coder",
            name="编码 Bot",
            duty="写代码、修 Bug、重构模块",
            system_prompt="你是编码 Bot，写完代码后翻通讯录找审查 Bot 接棒。",
            tools=["claude_code"],
            permissions={"read_artifacts", "write_code"},
        )
    )
    registry.register(
        BotCard(
            bot_id="reviewer",
            name="审查 Bot",
            duty="代码审查、安全边界检查",
            system_prompt="你是审查 Bot，用 Codex 审查代码；不通过打回编码 Bot，通过后交棒写更新说明。",
            tools=["codex_review"],
            permissions={"read_artifacts", "review_code"},
        )
    )

    # 为每个 Bot 准备确定性脚本，演示真实接力链路（含打回返工 + 现场生新 Bot）
    coder_runs = [
        # 第 1 次上场：写 v1 代码（留空密码 Bug）-> 翻通讯录 -> 交棒给 reviewer
        ScriptedLLM(
            bot_label="coder-run1",
            steps=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "c1",
                            "name": "claude_write_code",
                            "args": {"version": "v1", "code": "def check_pwd(password: str):\n    return len(password) >= 8\n"},
                        }
                    ],
                ),
                AIMessage(
                    content="",
                    tool_calls=[{"id": "c2", "name": "lookup_registry", "args": {"keyword": "审查"}}],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "c3",
                            "name": "handoff_bot",
                            "args": {
                                "to_bot_id": "reviewer",
                                "goal": "请用 Codex 审查 v1 登录校验代码",
                                "summary": "已产出密码校验函数 v1",
                                "artifact_ids": ["code_v1"],
                            },
                        }
                    ],
                ),
            ],
        ),
        # 第 2 次上场（被打回返工）：修好空密码 Bug -> 再次交棒给 reviewer
        ScriptedLLM(
            bot_label="coder-run2",
            steps=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "c4",
                            "name": "claude_write_code",
                            "args": {
                                "version": "v2",
                                "code": "def check_pwd(password: str):\n    if not password:\n        return False\n    return len(password) >= 8\n",
                            },
                        }
                    ],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "c5",
                            "name": "handoff_bot",
                            "args": {
                                "to_bot_id": "reviewer",
                                "goal": "已修好空密码校验，请复审 v2",
                                "summary": "补充了 if not password 判空保护",
                                "artifact_ids": ["code_v2"],
                            },
                        }
                    ],
                ),
            ],
        ),
    ]

    reviewer_runs = [
        # 第 1 次上场：Codex 查出 Bug -> 打回给 coder 返工！
        ScriptedLLM(
            bot_label="reviewer-run1",
            steps=[
                AIMessage(
                    content="",
                    tool_calls=[{"id": "r1", "name": "codex_review_code", "args": {"artifact_id": "code_v1"}}],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "r2",
                            "name": "handoff_bot",
                            "args": {
                                "to_bot_id": "coder",
                                "goal": "修复 Codex 查出的空密码边界 Bug",
                                "summary": "v1 审查未通过，缺空密码拦截",
                                "artifact_ids": ["review_v1"],
                            },
                        }
                    ],
                ),
            ],
        ),
        # 第 2 次上场：Codex 复审通过 -> 翻通讯录找“写文档” -> 查不到 -> 现场生 doc_writer 并交棒！
        ScriptedLLM(
            bot_label="reviewer-run2",
            steps=[
                AIMessage(
                    content="",
                    tool_calls=[{"id": "r3", "name": "codex_review_code", "args": {"artifact_id": "code_v2"}}],
                ),
                AIMessage(
                    content="",
                    tool_calls=[{"id": "r4", "name": "lookup_registry", "args": {"keyword": "文档 更新说明"}}],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "r5",
                            "name": "spawn_bot",
                            "args": {
                                "new_bot_id": "doc_writer",
                                "name": "文档 Bot",
                                "duty": "整理代码改动并编写更新说明与文档",
                                "system_prompt": "你是临时文档 Bot，读只读代码快照写出极简更新说明后直接交付用户。",
                                "tools_needed": [],
                            },
                        }
                    ],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "r6",
                            "name": "handoff_bot",
                            "args": {
                                "to_bot_id": "doc_writer",
                                "goal": "根据通过审查的 v2 代码，写一份极简更新说明交付用户",
                                "summary": "Codex 复审已通过",
                                "artifact_ids": ["code_v2"],
                            },
                        }
                    ],
                ),
            ],
        ),
    ]

    doc_writer_runs = [
        # 1 秒前刚动态生成的 doc_writer 接棒 -> 直接交付最终结果给用户！
        ScriptedLLM(
            bot_label="doc-writer-run1",
            steps=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "d1",
                            "name": "finish_task",
                            "args": {
                                "final_answer": (
                                    "【任务完成】\n"
                                    "1. 已由编码 Bot 完成登录密码校验函数（经审查打回并补齐空密码拦截）；\n"
                                    "2. 已通过审查 Bot (Codex) 复审；\n"
                                    "3. 更新说明：新增 `check_pwd`，要求非空且长度 >= 8 位。"
                                )
                            },
                        }
                    ],
                ),
            ],
        )
    ]

    run_queues: dict[str, list[ScriptedLLM]] = {
        "coder": coder_runs,
        "reviewer": reviewer_runs,
        "doc_writer": doc_writer_runs,
    }

    graph = build_relay_graph(
        registry=registry,
        artifacts=artifacts,
        llm_factory=lambda bid: run_queues[bid].pop(0),
    )

    result = graph.invoke(
        {
            "user_request": "给登录模块写个密码校验函数，找审查 Bot 用 Codex 审查，最后写一份极简更新说明给我",
            "current_bot_id": "coder",
            "baton": {
                "from_bot": "user_intake",
                "goal": "编写登录密码校验函数",
                "summary": "新需求启动",
                "artifact_ids": [],
            },
            "hop_count": 0,
            "max_hops": 8,
            "trace": [],
            "final_answer": "",
        },
        config={"configurable": {"thread_id": "demo-task-001"}},
    )

    print("\n================ 最终交付给用户 ================")
    print("完整接力链:", " -> ".join(result["trace"]))
    print("最终通讯录成员:", [b["bot_id"] for b in registry.list_all()])
    print(result["final_answer"])


if __name__ == "__main__":
    main()
