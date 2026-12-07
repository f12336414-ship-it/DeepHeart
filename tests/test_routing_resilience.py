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

