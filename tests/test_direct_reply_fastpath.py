import time
from pathlib import Path
from threading import Event
from uuid import uuid4

from starlette.testclient import TestClient

from deepheart.bots.skills.skill_catalog import ReadOnlySkill, SkillCatalog
from deepheart.entrypoints.channels import LocalChannels
from deepheart.entrypoints.web.app import create_app
from deepheart.runtime.state import relay_thread
from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.notifications import Notifications, identity
from deepheart.workflows import message_routing
from deepheart.workflows.connector_selection import DispatchCall
from deepheart.workflows.dialogue import DIRECT_ANSWER_ROUTING
from deepheart.workflows.engine import RelayEngine
from deepheart.workflows.model_calls import ControllerModels
from deepheart.workflows.worker import CodingWorker


def _bind_qq(store: Conversations, bot: str = "analyst", app: str = "app", peer: str = "owner") -> str:
    binding = identity(bot, "qq", app, peer)
    store.configure(binding, app, peer, [bot], channel="qq", new_binding=(bot, b"test-binding"))
    return binding


def _mark_delivered(root, inbound_id: str) -> None:
    notices = Notifications(root)
    rid = identity("reply", inbound_id, "final")
    assert notices.claim(rid, 0, time.time(), "replies")
    assert notices.begin_send(rid, 0, time.time())
    notices.finish(rid, 0, "accepted", receipt="receipt-" + rid)


def test_private_chat_direct_reply_finishes_in_single_model_call(tmp_path, monkeypatch):
    channels = LocalChannels(tmp_path)
    RelayEngine(tmp_path).require_readonly_bot("analyst")
    store = Conversations(tmp_path)
    _bind_qq(store)
    calls: list[str] = []

    def fake_structured(self, schema, system, prompt, stopping, adapter, *, stage, long_form=False, **kwargs):
        calls.append(stage)
        return schema.model_validate({
            "bot": "analyst",
            "action": "dispatch",
            "tool": "conversation",
            "arguments": {},
            "reply": "意气风发",
        })

    def fail_relay(*args, **kwargs):
        raise AssertionError("RelayEngine should not run on direct-reply fast-path")

    monkeypatch.setattr(ControllerModels, "structured", fake_structured)
    monkeypatch.setattr(RelayEngine, "start_assistance", fail_relay)

    key = store.receive("app", "owner", "m-1", "那玩成语接龙吧 三心二意", channel="qq")
    message_routing.dispatch(tmp_path, store, channels, key, Event())

    worker = CodingWorker(tmp_path, "w-light", lambda: None, pool="light")
    finished = worker.run_once()
    assert finished is not None
    assert finished.task_id == key
    assert finished.status == "completed"
    assert finished.payload["tool_call"]["tool"] == "conversation"
    assert finished.result["summary"] == "意气风发"
    assert finished.result["tool"] == "conversation"
    assert calls == ["private-intake"]

    message_routing.collect(store, channels)
    _mark_delivered(tmp_path, key)

    key2 = store.receive("app", "owner", "m-2", "继续", channel="qq")
    assert store.turns_for(key2) == [
        {"user": "那玩成语接龙吧 三心二意", "assistant": "意气风发", "bot": "analyst"}
    ]


def test_direct_reply_falls_back_to_relay_when_empty_or_restricted(tmp_path, monkeypatch):
    channels = LocalChannels(tmp_path)
    RelayEngine(tmp_path).require_readonly_bot("analyst")
    store = Conversations(tmp_path)
    _bind_qq(store)

    relay_calls: list[str] = []

    def fake_start_assistance(self, request, **kwargs):
        relay_calls.append(kwargs["task_id"])
        return {
            "task_id": kwargs["task_id"],
            "status": "succeeded",
            "next_role": None,
            "trace": [{"number": 1, "role": "analyst", "outcome": "finish", "summary": "fallback-ok", "artifact_ids": [], "bot_version": 1}],
            "summary": "fallback-ok",
            "base_commit": "",
            "space_id": None,
            "last_test_returncode": None,
            "approved_tree": None,
            "approved_patch_id": None,
            "steer_version": 0,
        }

    monkeypatch.setattr(RelayEngine, "start_assistance", fake_start_assistance)
    monkeypatch.setattr(
        ControllerModels,
        "structured",
        lambda self, schema, *a, **kw: schema.model_validate({
            "bot": "analyst", "action": "dispatch", "tool": "conversation", "arguments": {}, "reply": "",
        }),
    )

    # 1) Empty reply triggers RelayEngine fallback.
    key1 = store.receive("app", "owner", "m-empty", "解释一下", channel="qq")
    message_routing.dispatch(tmp_path, store, channels, key1, Event())
    t1 = CodingWorker(tmp_path, "w-light", lambda: None, pool="light").run_once()
    assert t1 is not None and t1.status == "completed" and t1.result["summary"] == "fallback-ok"
    assert relay_calls == [relay_thread(key1)]

    # 2) Even if direct_reply is present, attached snapshots force RelayEngine fallback.
    t2_submitted = channels.queue.submit({
        "kind": "assistance",
        "bot_id": "analyst",
        "request": "看附件",
        "snapshot_ids": ["snap-1"],
        "max_hops": 6,
        "tool_call": {"tool": "conversation", "arguments": {}, "direct_reply": "should-ignore"},
    }, task_id="snap-task", pool="light")
    t2 = CodingWorker(tmp_path, "w-light", lambda: None, pool="light").run_once()
    assert t2 is not None and t2.task_id == t2_submitted.task_id and t2.result["summary"] == "fallback-ok"
    assert relay_calls == [relay_thread(key1), relay_thread("snap-task")]

    # 3) Bound approved skill forces RelayEngine fallback.
    SkillCatalog(tmp_path)._pin(
        relay_thread("skill-task"),
        "analyst",
        ReadOnlySkill(
            name="custom-doc",
            description="desc",
            body="Always check docs.",
            sha256="a" * 64,
            source="test",
            reviewer="test-reviewer",
            approval_ref="ref-1",
        ),
    )
    t3_submitted = channels.queue.submit({
        "kind": "assistance",
        "bot_id": "analyst",
        "request": "按技能回答",
        "snapshot_ids": [],
        "max_hops": 6,
        "tool_call": {"tool": "conversation", "arguments": {}, "direct_reply": "should-ignore"},
    }, task_id="skill-task", pool="light")
    t3 = CodingWorker(tmp_path, "w-light", lambda: None, pool="light").run_once()
    assert t3 is not None and t3.task_id == t3_submitted.task_id and t3.result["summary"] == "fallback-ok"
    assert relay_calls[-1] == relay_thread("skill-task")


def test_web_dispatch_select_tool_direct_reply_single_call(tmp_path, monkeypatch):
    calls: list[str] = []

    def fake_structured(self, schema, system, prompt, stopping, adapter, *, stage, long_form=False, **kwargs):
        calls.append(stage)
        assert schema is DispatchCall
        return schema.model_validate({
            "tool": "conversation",
            "arguments_json": "{}",
            "reply": "42",
        })

    monkeypatch.setattr(ControllerModels, "structured", fake_structured)
    monkeypatch.setattr(
        RelayEngine,
        "start_assistance",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("RelayEngine should not run on web direct-reply")),
    )

    with TestClient(create_app(tmp_path)) as client:
        resp = client.post("/api/v1/tasks/dispatch", json={"conversation_id": str(uuid4()), "request": "6*7是多少"})
        assert resp.status_code == 201, resp.text
        task_id = resp.json()["task_id"]

    finished = CodingWorker(tmp_path, "w-light", lambda: None, pool="light").run_once()
    assert finished is not None
    assert finished.task_id == task_id
    assert finished.status == "completed"
    assert finished.payload["tool_call"]["tool"] == "conversation"
    assert finished.result["summary"] == "42"
    assert calls == ["select-tool"]


def test_capability_awareness_prompts_describe_specialist_creation_and_boundaries():
    assert "muse.create_bot" in DIRECT_ANSWER_ROUTING
    assert "muse.plan" in DIRECT_ANSWER_ROUTING
    worker_src = (Path(__file__).resolve().parents[1] / "src" / "deepheart" / "workflows" / "worker.py").read_text(encoding="utf-8")
    assert "Muse supports autonomous custom-persona Bot creation" in worker_src
    assert "require user approval" in worker_src
