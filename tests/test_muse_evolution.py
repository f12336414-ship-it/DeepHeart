from __future__ import annotations

import json
import threading
import time
from datetime import datetime

from deepheart.bots.registry import BotCard
from deepheart.scheduling.muse_store import MuseStore
from deepheart.scheduling.scheduler import queue_for
from deepheart.workflows.model_calls import ControllerModels
from deepheart.workflows.muse import (
    MuseSolveStep,
    _AutonomousWakeDecision,
    _maybe_ingest_profile_kpi,
    _run_autonomous_wake,
)
from deepheart.workflows.runtime_stores import SQLiteRuntimeStores


def test_kpi_experiment_lifecycle_and_growth_diagnosis(tmp_path):
    store = MuseStore(tmp_path)
    base_ts = datetime(2026, 12, 5, 14, 0, 0).timestamp()

    # Log 3 posts within the last 48h and 1 low-view, 0-follower KPI snapshot
    for idx in range(3):
        store.log_activity(
            "dafeiyu",
            heartbeat_id="hb1",
            action_type="post",
            goal="post repo",
            status="ok",
            summary=f"Post {idx} at https://x.com/u/status/{100 + idx}",
            now=base_ts - (idx + 1) * 3600,
        )
    store.record_kpi_snapshot(
        "dafeiyu",
        "x",
        handle="@MBene99866",
        followers=0,
        following=15,
        posts_total=3,
        avg_views=2.5,
        total_views=7,
        total_engagements=0,
        now=base_ts - 600,
    )

    diag = store.growth_diagnosis("dafeiyu", now=base_ts)
    assert diag["stagnation_detected"] is True
    assert diag["recommended_action"] == "strategy_pivot"
    assert diag["posts_last_48h"] == 3
    assert diag["latest_kpi"]["followers"] == 0

    # Launch a new experiment track
    exp1 = store.start_experiment(
        "dafeiyu",
        track="kol_hot_reply_growth",
        channel="x",
        hypothesis="在 AI 大 V 高热原帖下写英文对比/实测首评可大幅提升主页点击与关注",
        success_criteria="48h 内平均曝光 >= 100 或新增粉丝 >= 2",
        stop_loss_hours=48,
        stop_loss_posts=4,
        now=base_ts,
    )
    assert exp1["status"] == "active"

    # Right after starting exp1 (0 posts on new track, 0h elapsed), stagnation must reset
    diag2 = store.growth_diagnosis("dafeiyu", now=base_ts + 60)
    assert diag2["stagnation_detected"] is False
    assert diag2["active_experiment"]["track"] == "kol_hot_reply_growth"

    # After 49h with still 0 followers and avg_views < 50 -> triggers active experiment stop-loss
    store.record_kpi_snapshot(
        "dafeiyu",
        "x",
        handle="@MBene99866",
        followers=0,
        following=16,
        posts_total=6,
        avg_views=12.0,
        total_views=48,
        total_engagements=1,
        now=base_ts + 49 * 3600,
    )
    diag3 = store.growth_diagnosis("dafeiyu", now=base_ts + 49 * 3600 + 30)
    assert diag3["stagnation_detected"] is True
    assert "kol_hot_reply_growth" in diag3["stagnation_reason"]

    # Starting exp2 automatically marks exp1 as pivoted and records it in failed_or_pivoted_tracks
    exp2 = store.start_experiment(
        "dafeiyu",
        track="interactive_micro_tool_launch",
        channel="x",
        hypothesis="发布免费互动小工具 + GIF 演示提升转发与关注",
        success_criteria="48h 新增关注 >= 5",
        now=base_ts + 49 * 3600 + 60,
    )
    assert exp2["status"] == "active"
    diag4 = store.growth_diagnosis("dafeiyu", now=base_ts + 49 * 3600 + 120)
    assert diag4["failed_or_pivoted_tracks"] == ["kol_hot_reply_growth"]


def test_maybe_ingest_profile_kpi_parses_structured_and_legacy_stats(tmp_path):
    store = MuseStore(tmp_path)
    output = (
        "log line\n"
        + json.dumps(
            {
                "mode": "profile",
                "ok": True,
                "handle": "@MBene99866",
                "stats": ["15 正在关注", "0 关注者"],
                "metrics": {
                    "followers": 3,
                    "following": 15,
                    "sample_posts": 2,
                    "total_views": 84,
                    "avg_views": 42.0,
                    "total_engagements": 5,
                },
                "recent_tweets": [],
            },
            ensure_ascii=False,
        )
    )
    snap = _maybe_ingest_profile_kpi(store, "analyst", output)
    assert snap is not None
    assert snap["followers"] == 3
    assert snap["following"] == 15
    assert snap["avg_views"] == 42.0
    assert snap["total_engagements"] == 5


def test_autonomous_wake_overrides_stagnant_post_into_airgapped_strategy_pivot(tmp_path, monkeypatch):
    stores = SQLiteRuntimeStores(tmp_path)
    stores.registry().register(
        BotCard(
            bot_id="analyst",
            name="Analyst",
            duty="自主增长运营",
            system_prompt="Analyze and grow.",
        )
    )
    queue = queue_for(tmp_path)
    muse = MuseStore(tmp_path)
    now_ts = datetime(2026, 12, 5, 14, 0, 0).timestamp()
    monkeypatch.setattr(time, "time", lambda: now_ts)

    # Seed stagnant KPI: 3 posts recently, 0 followers, 1.5 avg_views
    hb = muse.upsert_heartbeat(
        "analyst",
        "自主探索 X 涨粉与变现",
        120,
        mode="autonomous",
        active_start_hour=0,
        active_end_hour=24,
        now=now_ts,
    )
    muse.update_playbook("analyst", "v1: 发英文单贴介绍 GitHub 仓库", reason="initial", source="owner", now=now_ts - 7200)
    for idx in range(3):
        muse.log_activity(
            "analyst",
            heartbeat_id=hb["id"],
            action_type="post",
            goal="post repo",
            status="ok",
            summary=f"Repo {idx} https://x.com/u/status/{idx}",
            now=now_ts - (idx + 1) * 3600,
        )
    muse.record_kpi_snapshot(
        "analyst",
        "x",
        handle="@testbot",
        followers=0,
        following=10,
        posts_total=3,
        avg_views=1.5,
        total_views=4,
        total_engagements=0,
        now=now_ts - 300,
    )

    task = queue.submit({"kind": "muse_heartbeat", "bot_id": "analyst", "heartbeat_id": hb["id"]}, pool="light")
    lease = queue.claim("test", pool="light")
    card = stores.registry().get("analyst")

    solve_calls = []

    def fake_structured(self, schema, system, prompt, stopping, adapter, *, stage, long_form=False, **kwargs):
        if stage == "muse-autonomous-wake":
            payload = json.loads(prompt)
            assert payload["growth_diagnosis"]["stagnation_detected"] is True
            # Even if LLM stubbornly tries to keep posting, controller overrides to strategy_pivot
            return _AutonomousWakeDecision(
                intent="act",
                action_type="post",
                thought="再发一条 GitHub 项目试试",
                task_goal="去 X 再发一条单帖",
                next_wake_minutes=90,
            )
        if stage == "muse-solve":
            assert "Air-Gapped Strategic Pivot Mode" in system
            idx = len(solve_calls)
            solve_calls.append(idx)
            if idx == 0:
                # Step 1: verify airgap blocks external web_search during strategy_pivot
                return MuseSolveStep(action="web_search", query="should be blocked")
            if idx == 1:
                # Step 2: launch a genuinely different experiment track
                return MuseSolveStep(
                    action="manage_experiment",
                    experiment_action="start",
                    experiment_track="kol_hot_reply_and_comparison_threads",
                    experiment_channel="x",
                    experiment_hypothesis="转向高热大 V 原帖首评引流 + 对比实测 Thread 突破 0 粉冷启动",
                    experiment_criteria="48h 内均播 >= 80 或新增粉丝 >= 2",
                    stop_loss_hours=48,
                    stop_loss_posts=4,
                    experiment_verdict="单发外链 GitHub 贴均播仅 1.5 且 0 粉，止损切换",
                )
            if idx == 2:
                # Step 3: rewrite tactical playbook
                return MuseSolveStep(
                    action="update_playbook",
                    playbook_reason="0粉止损切换至大V首评引流+对比Thread赛道",
                    playbook_content="## 赛道 v2：高杠杆首评引流 + 实测对比 Thread\n1. 停止盲目单发外链，优先追踪高热帖高质量首评。",
                )
            return MuseSolveStep(
                action="finish",
                answer="已完成止损复盘并切换至高热大 V 首评引流 + 实测对比 Thread 赛道。",
            )
        raise AssertionError(f"Unexpected stage: {stage}")

    monkeypatch.setattr(ControllerModels, "structured", fake_structured)
    cancel = threading.Event()
    res_task = _run_autonomous_wake(tmp_path, stores, queue, lease, cancel, muse, hb, card)
    assert res_task.status == "completed"

    steps = res_task.result["steps"]
    assert steps[0]["action"] == "web_search" and steps[0]["observation"]["blocked"] is True
    assert steps[1]["action"] == "manage_experiment" and steps[1]["observation"]["ok"] is True
    assert steps[2]["action"] == "update_playbook" and steps[2]["observation"]["updated"] is True

    latest_pb = muse.get_playbook("analyst")
    assert latest_pb is not None and latest_pb["version"] == 2 and latest_pb["source"] == "strategy_pivot"
    exps = muse.list_experiments("analyst")
    assert len(exps) == 1 and exps[0]["track"] == "kol_hot_reply_and_comparison_threads"

    recent_acts = muse.recent_activities("analyst", limit=5)
    assert recent_acts[0]["action_type"] == "strategy_pivot"
    assert recent_acts[0]["metrics_json"] is not None

    # After pivot completes, cooldown prevents immediately re-triggering strategy_pivot
    after_diag = muse.growth_diagnosis("analyst", now=now_ts + 60)
    assert after_diag["pivot_cooldown_active"] is True
    assert after_diag["active_experiment"]["track"] == "kol_hot_reply_and_comparison_threads"
