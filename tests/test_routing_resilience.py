"""Regression tests for resilient intake routing without ValidationError crashes."""

from __future__ import annotations

import json
import time
from threading import Event
from types import SimpleNamespace

import pytest

from deepheart.bots.registry import BotCard
from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.notifications import Notifications
from deepheart.scheduling.scheduler import queue_for
from deepheart.workflows import message_routing
from deepheart.workflows.runtime_stores import SQLiteRuntimeStores


def _setup_chat(tmp_path):
    state = tmp_path / "state"
    stores = SQLiteRuntimeStores(state)
    stores.registry().register(
        BotCard(
            bot_id="auto-csdn",
            name="CSDN助手",
            duty="编写并发布技术教程到 CSDN",
            system_prompt="你是 CSDN 技术作者。",
            tools=(),
            permissions=frozenset(),
        )
    )
    conv = Conversations(state)
    conv.configure(
        "qq-bind",
        "qqapp",
        "owner-1",
        ["analyst", "auto-csdn"],
        channel="qq",
        new_binding=("analyst", b"secret-qq"),
    )
    key = conv.receive("qqapp", "owner-1", "msg-1", "@auto-csdn 从0-1把 https://gitee.com/xiaozhengzhong/DeepHeart 写成 LangChain 教程")
    assert key is not None
    msg = {
        "id": key,
        "binding": "qq-bind",
        "channel": "qq",
        "text": "@auto-csdn 从0-1把 https://gitee.com/xiaozhengzhong/DeepHeart 写成 LangChain 教程",
        "bots": json.dumps(["analyst", "auto-csdn"]),
        "created": time.time(),
        "quoted": None,
        "simulated": False,
        "materials": [],
        "dialogue": [],
    }
    channels = SimpleNamespace(stores=stores, queue=queue_for(state), notif=Notifications(state))
    return state, channels, msg


def test_decision_coerces_extra_fields_at_prefix_string_args_and_long_reply():
    long_reply = "A" * 2600
    dec = message_routing.Decision.model_validate(
        {
            "bot": "@auto-csdn",
            "context_index": -1,
            "action": "DISPATCH",
            "question": None,
            "tool": " muse.solve ",
            "arguments": '{"goal": "写教程"}',
            "reply": long_reply,
            "recipient": {},
            "thought": "extra LLM reasoning field",
        }
    )
    assert dec.bot == "auto-csdn"
    assert dec.context_index is None
    assert dec.action == "dispatch"
    assert dec.tool == "muse.solve"
    assert dec.arguments == {"goal": "写教程"}
    assert len(dec.reply) == 2600
    assert dec.recipient is None


def test_choose_coerces_malformed_muse_solve_and_discover_args(tmp_path, monkeypatch):
    state, channels, msg = _setup_chat(tmp_path)

    def adapter_solve(_root, _who):
        def select_tool(_system, _prompt, **_kwargs):
            return {
                "bot": "@auto-csdn",
                "action": "dispatch",
                "tool": "muse.solve",
                "arguments": {
                    "prompt": "分析 Gitee DeepHeart 项目并拆分多章 LangChain 教程",
                    "url": "https://gitee.com/xiaozhengzhong/DeepHeart",
                    "max_steps": 200,
                    "no_progress_seconds": 99999,
                },
                "thought": "ignore me",
            }

        return SimpleNamespace(select_tool=select_tool)

    monkeypatch.setattr(message_routing, "resolve_assistant_acp_adapter", adapter_solve)
    route = message_routing.choose(state, channels, msg, [], Event())
    assert route["bot"] == "auto-csdn"
    assert route["direct"] is True
    assert route["call"]["tool"] == "muse.solve"
    assert route["call"]["arguments"]["goal"] == "分析 Gitee DeepHeart 项目并拆分多章 LangChain 教程"
    assert route["call"]["arguments"]["max_steps"] == 80
    assert route["call"]["arguments"]["no_progress_seconds"] == 3600

    # Also test capability.discover slug + requires coercion
    def adapter_discover(_root, _who):
        def select_tool(_system, _prompt, **_kwargs):
            return {
                "bot": "auto-csdn",
                "tool": "capability.discover",
                "arguments": {
                    "service": "CSDN_Blog Platform",
                    "operation": "发布系列教程",
                    "intent": "unknown",
                    "requires": "publish",
                },
            }

        return SimpleNamespace(select_tool=select_tool)

    monkeypatch.setattr(message_routing, "resolve_assistant_acp_adapter", adapter_discover)
    route2 = message_routing.choose(state, channels, msg, [], Event())
    assert route2["call"]["tool"] == "capability.discover"
    assert route2["call"]["arguments"]["service"] == "csdn-blog-platform"
    assert route2["call"]["arguments"]["intent"] == "execute"
    assert route2["call"]["arguments"]["requires"] == "read"


def test_choose_retries_once_and_falls_back_to_muse_solve_on_persistent_validation_error(tmp_path, monkeypatch):
    state, channels, msg = _setup_chat(tmp_path)
    calls: list[str] = []

    def bad_adapter(_root, _who):
        def select_tool(system, _prompt, **_kwargs):
            calls.append(system)
            return {
                "bot": "auto-csdn",
                "tool": "nonexistent.hallucinated_tool",
                "arguments": {"foo": "bar"},
            }

        return SimpleNamespace(select_tool=select_tool)

    monkeypatch.setattr(message_routing, "resolve_assistant_acp_adapter", bad_adapter)
    route = message_routing.choose(state, channels, msg, [], Event())
    assert len(calls) == 2
    assert "Previous output failed validation" in calls[1]
    assert route["bot"] == "auto-csdn"
    assert route["direct"] is True
    assert route["call"]["tool"] == "muse.solve"
    assert "DeepHeart" in route["call"]["arguments"]["goal"]


def test_choose_still_blocks_unauthorized_bot_and_invalid_mail_reference(tmp_path, monkeypatch):
    state, channels, msg = _setup_chat(tmp_path)

    def unauth_adapter(_root, _who):
        def select_tool(_system, _prompt, **_kwargs):
            return {"bot": "hacker-bot", "tool": "conversation", "arguments": {}}

        return SimpleNamespace(select_tool=select_tool)

    monkeypatch.setattr(message_routing, "resolve_assistant_acp_adapter", unauth_adapter)
    with pytest.raises(ValueError, match="未授权的 Bot"):
        message_routing.choose(state, channels, msg, [], Event())

    def bad_ref_adapter(_root, _who):
        def select_tool(_system, _prompt, **_kwargs):
            return {"bot": "auto-csdn", "tool": "imap.read_message", "context_index": 5, "arguments": {"field": "content"}}

        return SimpleNamespace(select_tool=select_tool)

    monkeypatch.setattr(message_routing, "resolve_assistant_acp_adapter", bad_ref_adapter)
    with pytest.raises(ValueError, match="不属于选中的业务 Bot"):
        message_routing.choose(state, channels, msg, [{"bot": "analyst", "ref": "mail-1", "request": "邮件"}], Event())


def test_tool_call_coerces_extra_fields_dict_args_and_long_reply():
    from deepheart.workflows.connector_selection import DispatchCall, ToolCall

    long_reply = "第一章\n" + ("内容" * 1750)
    tc1 = ToolCall.model_validate({
        "tool": " muse.solve ",
        "arguments": {"goal": "写 LangChain 教程"},
        "extra_note": "ignored",
        "reply": long_reply,
    })
    assert tc1.tool == "muse.solve"
    assert json.loads(tc1.arguments_json) == {"goal": "写 LangChain 教程"}
    assert len(tc1.reply) == len(long_reply)

    tc2 = DispatchCall.model_validate({
        "tool": "conversation",
        "arguments_json": {},
        "reply": None,
        "recipient": {"bot_id": "@auto-csdn", "name": "CSDN助手", "duty": "CSDN"},
        "unexpected": 123,
    })
    assert tc2.arguments_json == "{}"
    assert tc2.reply == ""
    assert tc2.recipient is not None and tc2.recipient.bot_id == "auto-csdn"


def test_select_tool_retries_and_falls_back_to_muse_solve_on_validation_error(tmp_path, monkeypatch):
    from deepheart.workflows import connector_selection

    state, channels, msg = _setup_chat(tmp_path)
    task = channels.queue.submit(
        {
            "kind": "assistance",
            "bot_id": "auto-csdn",
            "request": "csdn你也去写langchain教程吧，从0-1把DeepHeart教会别人",
            "choose_tool": True,
            "max_hops": 6,
            "snapshot_ids": [],
        },
        task_id="sel-fallback-1",
        pool="light",
    )

    calls: list[str] = []

    class FakeModels:
        def structured(self, schema, system, prompt, cancel, acp, *, stage, model_factory=None):
            calls.append(stage)
            if stage == "select-tool":
                raise ValueError("模型输出格式异常")
            return schema.model_validate({
                "tool": "nonexistent.hallucinated_tool",
                "arguments_json": "{}",
            })

    monkeypatch.setattr(connector_selection.ControllerModels, "for_task", classmethod(lambda cls, *_a, **_kw: FakeModels()))
    monkeypatch.setattr(connector_selection, "resolve_assistant_acp_adapter", lambda *_a, **_kw: None)

    out = connector_selection.select_tool(state, channels.stores, task, Event())
    assert calls == ["select-tool", "select-tool-repair"]
    assert out["tool"] == "muse.solve"
    assert "DeepHeart" in out["arguments"]["goal"]


def test_task_queue_live_progress_and_per_bot_serialization(tmp_path):
    from deepheart.entrypoints.channels import LocalChannels

    state = tmp_path / "state"
    ch = LocalChannels(state)
    # 1) Live progress reporting & retrieval without mutating task.result
    t1 = ch.submit_readonly("run workflow", bot_id="analyst", task_id="solve-1", resource_key="bot-solve:analyst")
    lease1 = ch.queue.claim("w-1", pool="light", lease_seconds=30)
    assert lease1 is not None and lease1.task.task_id == "solve-1"
    ch.queue.report_progress(lease1, {"steps_completed": 1, "last_action": "web_search"})
    ch.queue.report_progress(lease1, {"steps_completed": 3, "last_action": "browser_read", "elapsed_seconds": 42})
    prog = ch.queue.latest_progress(["solve-1", "missing-id"])
    assert prog == {"solve-1": {"steps_completed": 3, "last_action": "browser_read", "elapsed_seconds": 42}}
    assert ch.queue.get("solve-1").result is None

    # 2) Second muse.solve for the same bot waits queued while first holds bot-solve:<bot>,
    #    whereas an instant conversation task (resource_key=None) claims immediately!
    t2 = ch.submit_readonly("nudge solve", bot_id="analyst", task_id="solve-2", resource_key="bot-solve:analyst")
    assert t2.status == "queued"
    assert ch.queue.claim("w-2", pool="light", lease_seconds=30) is None
    conv = ch.submit_readonly("progress question", bot_id="analyst", task_id="conv-1", resource_key=None)
    assert conv.status == "queued"
    lease_conv = ch.queue.claim("w-2", pool="light", lease_seconds=30)
    assert lease_conv is not None and lease_conv.task.task_id == "conv-1"


def test_choose_exposes_active_running_tasks_and_omits_conversation(tmp_path, monkeypatch):
    state, channels, msg = _setup_chat(tmp_path)
    # Submit & claim one running muse.solve task and one running conversation task
    channels.queue.submit(
        {
            "kind": "connection",
            "bot_id": "auto-csdn",
            "request": "打开学习课程并推进",
            "tool_call": {"tool": "muse.solve", "arguments": {"goal": "完成学习模块"}},
        },
        task_id="live-solve-1",
        pool="light",
        resource_key="bot-solve:auto-csdn",
    )
    lease = channels.queue.claim("w-live", pool="light", lease_seconds=30)
    assert lease is not None
    channels.queue.report_progress(
        lease,
        {
            "steps_completed": 4,
            "last_action": "browser_read",
            "last_thought": "Opening Study -> My courses page",
            "last_observation": "https://learningzone.example/course",
            "elapsed_seconds": 75,
            "seconds_without_progress": 5,
        },
    )
    channels.queue.submit(
        {
            "kind": "assistance",
            "bot_id": "auto-csdn",
            "request": "hi",
            "tool_call": {"tool": "conversation", "arguments": {}},
        },
        task_id="live-conv-1",
        pool="light",
    )
    conv_lease = channels.queue.claim("w-conv", pool="light", lease_seconds=30)
    assert conv_lease is not None

    seen_prompts: list[tuple[str, dict]] = []

    def adapter(_root, _who):
        def select_tool(system, prompt, **_kwargs):
            seen_prompts.append((system, json.loads(prompt)))
            return {
                "bot": "@auto-csdn",
                "action": "dispatch",
                "tool": "conversation",
                "arguments": {},
                "reply": "我已经推到第4步啦！",
            }

        return SimpleNamespace(select_tool=select_tool)

    monkeypatch.setattr(message_routing, "resolve_assistant_acp_adapter", adapter)
    follow_msg = {**msg, "text": "@auto-csdn 搞这么久你怎么还没点击去看呢"}
    route = message_routing.choose(state, channels, follow_msg, [], Event())
    assert route["call"]["tool"] == "conversation"
    assert len(seen_prompts) == 1
    sys_txt, payload = seen_prompts[0]
    assert "ACTIVE RUNNING TASKS POLICY" in sys_txt
    active = payload.get("active_running_tasks")
    assert isinstance(active, list) and len(active) == 1
    assert active[0]["task_id"] == "live-solve-1"
    assert active[0]["steps_completed"] == 4
    assert active[0]["last_action"] == "browser_read"
    assert active[0]["last_thought"] == "Opening Study -> My courses page"
    assert active[0]["elapsed_seconds"] == 75


def test_task_queue_recent_progress_and_office_live_progress(tmp_path):
    from deepheart.entrypoints.web.service import WebControlService
    from deepheart.workflows.engine import RelayEngine

    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    try:
        state.chmod(0o700)
    except OSError:
        pass
    RelayEngine(state).require_readonly_bot("analyst")
    svc = WebControlService(state)
    try:
        svc._channels.queue.submit(
            {
                "kind": "connection",
                "bot_id": "analyst",
                "request": "继续推进目标",
                "tool_call": {"tool": "muse.solve", "arguments": {"goal": "执行多步调研"}},
            },
            task_id="office-live-prog-1",
            pool="light",
        )
        lease = svc._channels.queue.claim("w-office", pool="light", lease_seconds=30)
        assert lease is not None
        svc._channels.queue.report_progress(
            lease,
            {
                "steps_completed": 1,
                "last_action": "web_search",
                "last_thought": "Searching docs",
                "last_observation": "3 results",
                "elapsed_seconds": 15,
                "seconds_without_progress": 0,
            },
        )
        svc._channels.queue.report_progress(
            lease,
            {
                "steps_completed": 2,
                "last_action": "browser_read",
                "last_thought": "Opening target page",
                "last_observation": "https://example.com/ok?token=sk-1234567890abcdefghij",
                "elapsed_seconds": 85,
                "seconds_without_progress": 4,
            },
        )
        recent = svc._channels.queue.recent_progress("office-live-prog-1", limit=5)
        assert [r["steps_completed"] for r in recent] == [2, 1]

        snap = svc.office_live(now=time.time())
        analyst_snap = next(b for b in snap["bots"] if b["bot_id"] == "analyst")
        assert analyst_snap["activity_label"] == "第 2 步 · 浏览网页"
        assert "已推进 2 步（已耗时 1分25秒）" in analyst_snap["speech_bubble"]
        ct = analyst_snap["current_task"]
        assert ct is not None
        assert ct["live_progress"]["steps_completed"] == 2
        assert "sk-1234567890abcdefghij" not in ct["live_progress"]["last_observation"]
        assert len(ct["recent_steps"]) == 2
        assert ct["recent_steps"][0]["steps_completed"] == 2
    finally:
        svc.close()

