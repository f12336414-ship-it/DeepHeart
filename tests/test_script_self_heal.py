"""Tests for surgical sandbox patching and air-gapped script_self_heal workflow."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from deepheart.bots.registry import BotCard
from deepheart.scheduling.muse_store import MuseStore
from deepheart.scheduling.scheduler import queue_for
from deepheart.workflows import muse
from deepheart.workflows.runtime_stores import SQLiteRuntimeStores


def _seed_dafeiyu(state_dir: Path) -> None:
    reg = SQLiteRuntimeStores(state_dir).registry()
    reg.register(
        BotCard(
            bot_id="dafeiyu",
            name="派大星",
            duty="自主运营与自修",
            system_prompt="你是派大星。",
            tools=(),
            permissions=frozenset(),
        )
    )


def test_apply_sandbox_plan_edits_large_file_surgically(tmp_path):
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir(parents=True)
    big_js = (
        "// header\n"
        + ("const filler = 'x';\n" * 600)
        + "if (!['post', 'reply'].includes(mode)) {\n"
        + "  throw new Error('Unsupported mode');\n"
        + "}\n"
        + ("const tail = 'y';\n" * 200)
    )
    assert len(big_js) > 10_000
    (proj_dir / "runner.cjs").write_text(big_js, encoding="utf-8")

    plan = muse.SandboxCodePlan(
        edits=[
            muse._FileEdit(
                path="runner.cjs",
                target="if (!['post', 'reply'].includes(mode)) {\n  throw new Error('Unsupported mode');\n}",
                replacement="if (!['post', 'reply', 'search'].includes(mode)) {\n  throw new Error('Unsupported mode');\n}",
            )
        ],
        summary="支持 search 模式",
    )
    written, errs = muse._apply_sandbox_plan(proj_dir, plan)
    assert errs == []
    assert written == ["runner.cjs"]
    updated = (proj_dir / "runner.cjs").read_text(encoding="utf-8")
    assert "'search'" in updated
    assert updated.count("const filler = 'x';") == 600
    assert updated.count("const tail = 'y';") == 200

    bad_plan = muse.SandboxCodePlan(
        edits=[muse._FileEdit(path="runner.cjs", target="nonexistent_snippet()", replacement="x()")],
        summary="bad",
    )
    _w2, bad_errs = muse._apply_sandbox_plan(proj_dir, bad_plan)
    assert len(bad_errs) == 1
    assert "target snippet not found" in bad_errs[0]


def test_run_bot_event_task_script_self_heal_promoted_vs_rolled_back(tmp_path, monkeypatch):
    _seed_dafeiyu(tmp_path)
    ms = MuseStore(tmp_path)
    hb = ms.upsert_heartbeat("dafeiyu", prompt="自主运营", interval_minutes=60, mode="autonomous", now=1_700_000_000.0)
    ms.record_run(hb["id"], status="script_error", summary="Unsupported mode: search", now=1_700_000_100.0)
    ms.record_health_failure(
        "hb:dafeiyu",
        bot_id="dafeiyu",
        source_kind="heartbeat",
        source_id=hb["id"],
        error_code="hb_script_error",
        summary="Unsupported mode: search",
        max_heal_attempts=1,
        now=1_700_000_110.0,
    )

    queue = queue_for(tmp_path)
    stores = SQLiteRuntimeStores(tmp_path)

    # Case 1: evolve_tool rolled back -> heartbeat stays script_error, incident NOT resolved
    t1 = queue.submit(
        {
            "kind": "bot_event",
            "bot_id": "dafeiyu",
            "channel": "health",
            "event_kind": "script_self_heal",
            "title": "后台自动脚本自修",
            "summary": "Unsupported mode: search",
            "data": {
                "incident_key": "hb:dafeiyu",
                "heartbeat_id": hb["id"],
                "script_error": "Unsupported or unconfigured mode in current runner: search",
                "failed_goal": "Use x-test-poster to search X",
            },
        },
        task_id="heal-rollback-case",
        pool="light",
    )
    lease1 = queue.claim("w1", pool="light")
    assert lease1 is not None and lease1.task.task_id == t1.task_id

    observed_modes: list[bool] = []

    def fake_solve_rollback(_sd, _st, q, lease, args, _cancel, **kwargs):
        observed_modes.append(bool(kwargs.get("evolution_mode")))
        return q.finish(
            lease,
            {
                "summary": "补丁单测未通过，已回滚",
                "steps": [{"step": 1, "action": "evolve_tool", "observation": {"status": "rolled_back"}}],
            },
            steer_version=0,
        )

    monkeypatch.setattr(muse, "_run_muse_solve", fake_solve_rollback)
    muse.run_bot_event_task(tmp_path, stores, queue, lease1, SimpleNamespace(is_set=lambda: False))
    assert observed_modes == [True]
    assert ms.get_heartbeat(hb["id"])["last_status"] == "script_error"
    assert ms.get_health_incident("hb:dafeiyu")["status"] == "healing"
    acts_after_rb = ms.recent_activities("dafeiyu", limit=3)
    assert acts_after_rb[0]["action_type"] == "evolve"
    assert acts_after_rb[0]["status"] == "evolve_rolled_back"

    # Case 2: evolve_tool promoted -> heartbeat healed to ok, incident resolved
    t2 = queue.submit(
        {
            "kind": "bot_event",
            "bot_id": "dafeiyu",
            "channel": "health",
            "event_kind": "script_self_heal",
            "title": "后台自动脚本自修",
            "summary": "Unsupported mode: search",
            "data": {
                "incident_key": "hb:dafeiyu",
                "heartbeat_id": hb["id"],
                "script_error": "Unsupported or unconfigured mode in current runner: search",
                "failed_goal": "Use x-test-poster to search X",
            },
        },
        task_id="heal-promoted-case",
        pool="light",
    )
    lease2 = queue.claim("w1", pool="light")
    assert lease2 is not None and lease2.task.task_id == t2.task_id

    def fake_solve_promoted(_sd, _st, q, lease, args, _cancel, **kwargs):
        assert kwargs.get("evolution_mode") is True
        return q.finish(
            lease,
            {
                "summary": "已为 x_poster.cjs 新增 search 模式并通过单元测试",
                "steps": [{"step": 1, "action": "evolve_tool", "observation": {"status": "promoted", "project": "x-test-poster"}}],
            },
            steer_version=0,
        )

    monkeypatch.setattr(muse, "_run_muse_solve", fake_solve_promoted)
    muse.run_bot_event_task(tmp_path, stores, queue, lease2, SimpleNamespace(is_set=lambda: False))
    assert ms.get_heartbeat(hb["id"])["last_status"] == "ok"
    assert ms.get_health_incident("hb:dafeiyu")["status"] == "resolved"
    acts_after_ok = ms.recent_activities("dafeiyu", limit=3)
    assert any(a["action_type"] == "health_ok" and a["status"] == "ok" for a in acts_after_ok)
    assert any(a["action_type"] == "evolve" and a["status"] == "ok" for a in acts_after_ok)
