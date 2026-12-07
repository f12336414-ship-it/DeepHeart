from __future__ import annotations

import json
import sys
import time

import httpx
import pytest
from starlette.testclient import TestClient

from deepheart.bots.registry import BotCard
from deepheart.entrypoints.triggers import submit_bot_event
from deepheart.entrypoints.web.app import create_app
from deepheart.scheduling.muse_store import MuseStore
from deepheart.workflows.channel_probes import (
    ingest_webhook_event,
    run_probe_once,
    sweep_due_probes,
)
from deepheart.workflows.engine import RelayEngine
from deepheart.workflows.model_calls import ControllerModels
from deepheart.workflows.runtime_stores import SQLiteRuntimeStores
from deepheart.workflows.worker import CodingWorker


def _register_bots(tmp_path) -> SQLiteRuntimeStores:
    stores = SQLiteRuntimeStores(tmp_path)
    RelayEngine(tmp_path, stores=stores).require_readonly_bot("analyst")
    registry = stores.registry()
    registry.register(
        BotCard("dafeiyu", "派大星", "统筹各渠道自主运营并向老板汇报", "你是派大星总管。"),
        operation_id="test-reg-dafeiyu",
    )
    registry.register(
        BotCard("auto-github", "GitHub助手", "专注处理 GitHub 开源项目与赏金调研", "你是 GitHub 专职助手。"),
        operation_id="test-reg-github",
    )
    return stores


def test_muse_store_probe_and_delegation_lifecycle(tmp_path):
    store = MuseStore(tmp_path)
    p = store.upsert_probe(
        "probe-hn",
        name="HN AI Feed",
        channel="hn",
        kind="http_feed",
        target_bot_id="dafeiyu",
        interval_seconds=120,
        max_wakes_per_hour=5,
        config={"url": "https://hn.algolia.com/api/v1/search"},
        now=1000.0,
    )
    assert p["probe_id"] == "probe-hn"
    assert p["enabled"] is True

    due = store.claim_due_probes(now=1001.0, limit=4)
    assert len(due) == 1
    assert due[0]["next_check_at"] == pytest.approx(1121.0)
    assert store.claim_due_probes(now=1050.0, limit=4) == []

    # Pruning keeps at most 500 seen keys per probe
    for i in range(510):
        assert store.mark_probe_seen("probe-hn", f"ev-{i}", emitted=(i % 2 == 0), now=1000.0 + i) is True
    assert store.count_probe_seen("probe-hn") == 500
    assert store.mark_probe_seen("probe-hn", "ev-509", emitted=True, now=2000.0) is False
    assert store.count_probe_wakes_since("probe-hn", 1200.0) > 0

    dlg = store.create_delegation(
        "dlg-1",
        parent_task_id="t-parent",
        child_task_id="t-child",
        from_bot_id="dafeiyu",
        to_bot_id="auto-github",
        channel="github",
        goal="Inspect repo",
        now=1000.0,
    )
    assert dlg["status"] == "queued"
    updated = store.update_delegation_by_child("t-child", status="completed", result_summary="OK", callback_task_id="t-cb", now=1010.0)
    assert updated is not None and updated["status"] == "completed" and updated["callback_task_id"] == "t-cb"


def test_http_feed_probe_seeds_idle_emits_dedups_and_throttles(tmp_path):
    stores = _register_bots(tmp_path)
    store = MuseStore(tmp_path)
    probe = store.upsert_probe(
        "probe-rss",
        name="AI RSS",
        channel="rss",
        kind="http_feed",
        target_bot_id="dafeiyu",
        max_wakes_per_hour=2,
        config={"url": "https://example.com/feed.xml", "keywords": ["agent", "llm"], "seed_on_first_run": True},
        now=1000.0,
    )

    feed_state = {
        "xml": """<?xml version="1.0" encoding="UTF-8"?>
        <rss><channel>
          <item><guid>id-1</guid><title>Agent framework v1</title><link>https://example.com/1</link><description>Built for autonomous workflows</description></item>
          <item><guid>id-2</guid><title>Cooking recipe</title><link>https://example.com/2</link><description>No match keyword here</description></item>
        </channel></rss>"""
    }

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=feed_state["xml"], headers={"content-type": "application/rss+xml"})

    client = httpx.Client(transport=httpx.MockTransport(handler))

    # 1st run seeds historical baseline with 0 LLM wakes
    res1 = run_probe_once(tmp_path, probe, stores=stores, now=1000.0, http_client=client)
    assert res1["status"] == "idle" and res1["emitted"] == 0 and res1["seeded"] == 1

    # 2nd run with no changes -> 0 token idle
    res2 = run_probe_once(tmp_path, probe, stores=stores, now=1060.0, http_client=client)
    assert res2["status"] == "idle" and res2["emitted"] == 0

    # New matching item + two extra spikes -> capped by max_wakes_per_hour=2
    feed_state["xml"] = """<?xml version="1.0" encoding="UTF-8"?>
    <rss><channel>
      <item><guid>id-3</guid><title>LLM Bounty Released</title><link>https://example.com/3</link><description>Agent bounty 500 USD</description></item>
      <item><guid>id-4</guid><title>Agent Benchmark v2</title><link>https://example.com/4</link><description>LLM reasoning speed</description></item>
      <item><guid>id-5</guid><title>LLM Tooling Spike</title><link>https://example.com/5</link><description>Agent framework</description></item>
      <item><guid>id-1</guid><title>Agent framework v1</title><link>https://example.com/1</link><description>Built for autonomous workflows</description></item>
    </channel></rss>"""
    res3 = run_probe_once(tmp_path, probe, stores=stores, now=1120.0, http_client=client)
    assert res3["status"] == "event_queued" and res3["emitted"] == 2
    assert len(res3["task_ids"]) == 2

    # Next new item within same hour is throttled
    feed_state["xml"] = """<?xml version="1.0" encoding="UTF-8"?>
    <rss><channel>
      <item><guid>id-6</guid><title>Another Agent Signal</title><link>https://example.com/6</link><description>LLM update</description></item>
    </channel></rss>"""
    res4 = run_probe_once(tmp_path, probe, stores=stores, now=1180.0, http_client=client)
    assert res4["status"] == "throttled" and res4["emitted"] == 0


def test_script_probe_and_webhook_token_and_sweep(tmp_path):
    stores = _register_bots(tmp_path)
    proj = tmp_path / "muse-projects" / "demo-sensor"
    proj.mkdir(parents=True, exist_ok=True)
    sensor_py = proj / "sensor.py"
    sensor_py.write_text(
        'import json, sys\n'
        'mode = sys.argv[1] if len(sys.argv) > 1 else "ok"\n'
        'if mode == "fail":\n'
        '    print("boom", file=sys.stderr)\n'
        '    sys.exit(2)\n'
        'if mode == "empty":\n'
        '    print(json.dumps({"events": []}))\n'
        'else:\n'
        '    print(json.dumps({"events": [{"event_id": "sig-1", "title": "New X Mention", "summary": "User asked about DeepHeart", "url": "https://x.com/i/status/1"}]}))\n',
        encoding="utf-8",
    )

    store = MuseStore(tmp_path)
    store.upsert_probe(
        "probe-x",
        name="X Mentions",
        channel="x",
        kind="script",
        target_bot_id="dafeiyu",
        interval_seconds=60,
        config={"project": "demo-sensor", "command": [sys.executable, "sensor.py", "ok"], "seed_on_first_run": False},
        now=10.0,
    )
    swept = sweep_due_probes(tmp_path, stores=stores, now=20.0)
    assert len(swept) == 1 and swept[0]["status"] == "event_queued" and swept[0]["emitted"] == 1

    # Re-run script when output unchanged -> idle
    probe = store.get_probe("probe-x")
    idle_res = run_probe_once(tmp_path, probe, stores=stores, now=30.0)
    assert idle_res["status"] == "idle" and idle_res["emitted"] == 0

    # Script error does not crash worker and increments consecutive_errors
    store.upsert_probe(
        "probe-x",
        name="X Mentions",
        channel="x",
        kind="script",
        target_bot_id="dafeiyu",
        interval_seconds=60,
        config={"project": "demo-sensor", "command": [sys.executable, "sensor.py", "fail"]},
        now=40.0,
    )
    err_res = run_probe_once(tmp_path, store.get_probe("probe-x"), stores=stores, now=50.0)
    assert err_res["status"] == "error"
    assert store.get_probe("probe-x")["consecutive_errors"] == 1

    # Webhook probe with token verification & dedup
    import hashlib
    store.upsert_probe(
        "probe-hook",
        name="Universal Hook",
        channel="webhook",
        kind="webhook",
        target_bot_id="dafeiyu",
        max_wakes_per_hour=5,
        config={"token_sha256": hashlib.sha256(b"secret-tok").hexdigest()},
        now=60.0,
    )
    with pytest.raises(PermissionError):
        ingest_webhook_event(tmp_path, "probe-hook", {"title": "Hi", "summary": "Test"}, token="wrong", stores=stores, now=61.0)
    ok_hook = ingest_webhook_event(
        tmp_path,
        "probe-hook",
        {"event_id": "wh-1", "title": "Bounty Alert", "summary": "500 USDC issue"},
        token="secret-tok",
        stores=stores,
        now=62.0,
    )
    assert ok_hook["status"] == "event_queued" and ok_hook["emitted"] == 1
    dup_hook = ingest_webhook_event(
        tmp_path,
        "probe-hook",
        {"event_id": "wh-1", "title": "Bounty Alert", "summary": "500 USDC issue"},
        token="secret-tok",
        stores=stores,
        now=63.0,
    )
    assert dup_hook["status"] == "duplicate" and dup_hook["emitted"] == 0


def test_star_topology_event_delegation_and_auto_callback(tmp_path, monkeypatch):
    stores = _register_bots(tmp_path)
    stages: list[tuple[str, str]] = []

    def fake_structured(self, schema, system, prompt, stopping, adapter, *, stage, long_form=False, **kwargs):
        stages.append((stage, system[:40]))
        if "你是派大星" in system or "@dafeiyu" in system:
            body = json.loads(prompt)
            steps_taken = body.get("steps_taken") or []
            goal_text = body.get("goal") or ""
            if "专职 Bot 回执验收" in goal_text:
                return schema.model_validate({
                    "action": "finish",
                    "thought": "Receipt looks great",
                    "answer": "已验收 GitHub 助手回执，总结完毕。",
                })
            if not steps_taken:
                assert any(s["bot_id"] == "auto-github" for s in body.get("available_specialists", []))
                return schema.model_validate({
                    "action": "delegate",
                    "delegate_bot_id": "auto-github",
                    "delegate_channel": "github",
                    "delegate_goal": "核查该仓库是否为高质量 Agent 开源项目并整理 3 个要点。",
                    "thought": "Delegate GitHub verification to specialist",
                })
            return schema.model_validate({
                "action": "finish",
                "thought": "Ticket dispatched",
                "answer": "已派单给 GitHub助手 跟进。",
            })
        if "@auto-github" in system:
            body = json.loads(prompt)
            # Specialists must not receive available_specialists (max_hops=1)
            assert "available_specialists" not in body
            steps_taken = body.get("steps_taken") or []
            if not steps_taken:
                # Try attempting re-delegation first to prove controller blocks max_delegation_depth
                return schema.model_validate({
                    "action": "delegate",
                    "delegate_bot_id": "analyst",
                    "delegate_goal": "Should be blocked",
                    "thought": "Attempt re-delegate",
                })
            assert steps_taken[0]["observation"]["reason"] == "max_delegation_depth"
            return schema.model_validate({
                "action": "finish",
                "thought": "Finish specialist work cleanly",
                "answer": "仓库验证通过：Star 增速高，适合制作英文技术拆解。",
            })
        raise AssertionError(f"Unexpected model call: {system[:120]}")

    monkeypatch.setattr(ControllerModels, "structured", fake_structured)

    receipt = submit_bot_event(
        tmp_path,
        "probe:github",
        "ev-repo-1",
        bot_id="dafeiyu",
        channel="github",
        event_kind="signal",
        title="New AI Agent Repo Trending",
        summary="github.com/example/agent-kit",
        stores=stores,
    )
    assert receipt.outcome == "queued"

    worker = CodingWorker(tmp_path, "w1", lambda: None, pool="light", stores=stores, sweep_background=False)

    # 1) dafeiyu runs event -> delegates ticket to auto-github
    t1 = worker.run_once()
    assert t1 is not None and t1.status == "completed"
    delegations = MuseStore(tmp_path).list_delegations()
    assert len(delegations) == 1
    assert delegations[0]["from_bot_id"] == "dafeiyu" and delegations[0]["to_bot_id"] == "auto-github"
    assert delegations[0]["status"] == "queued"

    # 2) auto-github runs delegated ticket -> max_delegation_depth blocks re-delegate -> finishes & auto-emits callback
    t2 = worker.run_once()
    assert t2 is not None and t2.status == "completed"
    delegations_after_child = MuseStore(tmp_path).list_delegations()
    assert delegations_after_child[0]["status"] == "completed"
    assert "Star 增速高" in delegations_after_child[0]["result_summary"]
    assert delegations_after_child[0]["callback_task_id"] is not None

    # 3) dafeiyu runs callback review -> finishes closed loop
    t3 = worker.run_once()
    assert t3 is not None and t3.status == "completed"
    assert "已验收 GitHub 助手回执" in t3.result["summary"]


def test_web_office_probes_and_delegations_api_security(tmp_path):
    stores = _register_bots(tmp_path)
    app = create_app(tmp_path, stores=stores)

    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 5000)) as local_client:
        create_res = local_client.post(
            "/api/v1/office/probes",
            json={
                "probe_id": "probe-hook-api",
                "name": "API Hook",
                "channel": "github",
                "kind": "webhook",
                "target_bot_id": "dafeiyu",
                "webhook_token": "top-secret-token",
            },
        )
        assert create_res.status_code == 200, create_res.text
        live = create_res.json()
        assert len(live["probes"]) == 1
        assert live["probes"][0]["has_token"] is True
        assert "token_sha256" not in json.dumps(live["probes"][0])

        # Wrong token rejected
        bad = local_client.post(
            "/api/v1/office/probes/probe-hook-api/ingest",
            json={"title": "Issue #1", "summary": "New bounty", "token": "wrong"},
        )
        assert bad.status_code == 403

        # Correct token queues event
        good = local_client.post(
            "/api/v1/office/probes/probe-hook-api/ingest",
            json={"event_id": "iss-1", "title": "Issue #1", "summary": "New bounty", "token": "top-secret-token"},
        )
        assert good.status_code == 200, good.text
        assert good.json()["ingest_result"]["status"] == "event_queued"

        # Toggle & manual delegation
        tog = local_client.post("/api/v1/office/probes/probe-hook-api/toggle", json={"enabled": False})
        assert tog.status_code == 200 and tog.json()["probes"][0]["enabled"] is False

        dlg = local_client.post(
            "/api/v1/office/delegations",
            json={"from_bot_id": "dafeiyu", "to_bot_id": "auto-github", "channel": "github", "goal": "Check Issue #1"},
        )
        assert dlg.status_code == 200, dlg.text
        assert len(dlg.json()["delegations"]) == 1

        deleted = local_client.delete("/api/v1/office/probes/probe-hook-api")
        assert deleted.status_code == 200 and deleted.json()["probes"] == []

    # Non-loopback host rejected
    with TestClient(app, base_url="http://example.com", client=("127.0.0.1", 5000)) as remote_client:
        res = remote_client.get("/api/v1/office/probes")
        assert res.status_code == 403


def test_probe_exclude_keywords_min_score_and_batch_digest(tmp_path):
    from deepheart.scheduling.scheduler import TaskQueue

    stores = _register_bots(tmp_path)
    store = MuseStore(tmp_path)
    probe = store.upsert_probe(
        "probe-digest",
        name="Bounty Digest",
        channel="github",
        kind="http_feed",
        target_bot_id="dafeiyu",
        max_wakes_per_hour=2,
        config={
            "url": "https://example.com/bounties.json",
            "format": "json",
            "keywords": ["bounty", "grant"],
            "exclude_keywords": ["spam", "closed"],
            "min_score": 50,
            "seed_on_first_run": False,
            "batch_digest": True,
        },
        now=1000.0,
    )

    feed_payload = {
        "items": [
            {"id": "1", "title": "Spam bounty offer", "summary": "spam", "url": "https://example.com/1", "score": 90},
            {"id": "2", "title": "Low score bounty", "summary": "bounty tiny", "url": "https://example.com/2", "score": 10},
            {"id": "3", "title": "Real Rust Bounty #1", "summary": "Open bounty 300 USD", "url": "https://example.com/3", "score": 120},
            {"id": "4", "title": "Real Python Grant #2", "summary": "Active grant 500 USD", "url": "https://example.com/4", "score": 80},
            {"id": "5", "title": "Real TS Bounty #3", "summary": "Open bounty 200 USD", "url": "https://example.com/5"},
        ]
    }
    client = httpx.Client(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=feed_payload))
    )
    res = run_probe_once(tmp_path, probe, stores=stores, now=1000.0, http_client=client)
    assert res["status"] == "event_queued"
    assert res["emitted"] == 1
    assert res["bundled"] == 3
    assert len(res["task_ids"]) == 1

    queued_task = TaskQueue(tmp_path / "queue.sqlite").get(res["task_ids"][0])
    assert queued_task is not None
    assert queued_task.payload["event_kind"] == "signal_digest"
    assert queued_task.payload["data"]["digest_count"] == 3
    assert "Real Rust Bounty #1" in queued_task.payload["summary"]
    assert "Real TS Bounty #3" in queued_task.payload["summary"]
    assert "Spam bounty" not in queued_task.payload["summary"]
    assert "Low score" not in queued_task.payload["summary"]
    assert store.count_probe_wakes_since("probe-digest", 0.0) == 1

