from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

from deepheart.bots.registry import BotRegistry
from deepheart.entrypoints import cli
from deepheart.entrypoints.web.app import create_app
from deepheart.memory.memory import MemoryPrincipal, MemoryStore
from deepheart.runtime.risk_policy import publication_approval
from deepheart.workflows.worker import CodingWorker, submit_publication_approval
from test_relay import _TEST, FixtureRunner
from test_workspace import git, repo


def test_web_dialogue_isolates_profiles_resets_phone_and_private_events(tmp_path):
    from uuid import uuid4
    from deepheart.scheduling.scheduler import queue_for

    app, q = create_app(tmp_path), queue_for(tmp_path)
    dialog = str(uuid4())
    with TestClient(app) as a, TestClient(app) as b:
        def submit(client, text, room=dialog):
            response = client.post("/api/v1/tasks/dispatch", json={"conversation_id": room, "request": text})
            assert response.status_code == 201, response.text
            return response.json()["task_id"]

        first = submit(a, "记下第一组")
        lease = q.claim("test", pool="light")
        assert lease.task.task_id == first
        q.finish(lease, {"summary": "青藤", "mail_source": {"uids": [12]}})
        assert q.web_turns(submit(a, "上次呢")) == [
            {"user": "记下第一组", "assistant": "青藤", "bot": "analyst", "turn_id": first, "listed_mail": 1}
        ]
        assert not q.web_turns(submit(a, "新房间", str(uuid4())))
        assert not q.web_turns(submit(b, "相同房间编号"))
        phone = q.submit({"kind": "assistance", "chat_context": {"inbound": "wx"}, "request": "private"}, pool="light")
        reflection = q.submit({"kind": "reflection", "thread": "queue:" + phone.task_id}, pool="light")
        for hidden in (first, phone.task_id, reflection.task_id):
            assert b.get("/api/v1/tasks/" + hidden).status_code == 404
            assert not b.get("/api/v1/events", params={"task_id": hidden}).json()["events"]
        assert first not in {t["task_id"] for t in b.get("/api/v1/tasks").json()}
        assert a.get("/api/v1/tasks/" + first).status_code == 200


def test_generated_office_download_requires_own_completed_result(tmp_path):
    from io import BytesIO
    from urllib.parse import unquote
    from uuid import uuid4
    from openpyxl import Workbook, load_workbook

    from deepheart.runtime.state import relay_thread
    from deepheart.scheduling.scheduler import queue_for
    from deepheart.workflows.runtime_stores import SQLiteRuntimeStores

    queue = queue_for(tmp_path)
    stores = SQLiteRuntimeStores(tmp_path)
    workbook = Workbook()
    workbook.active["A1"] = "11月合计"
    stream = BytesIO()
    workbook.save(stream)
    filename = "十一月 合计.xlsx"

    with TestClient(create_app(tmp_path, stores=stores)) as owner, TestClient(create_app(tmp_path)) as other:
        room = str(uuid4())

        def new_task(browser=owner, conversation=room):
            response = browser.post("/api/v1/tasks/dispatch", json={"request": "按我给的数据生成工作簿",
                                                                     "conversation_id": conversation})
            assert response.status_code == 201
            return response.json()["task_id"]

        task = new_task()
        endpoint = f"/api/v1/tasks/{task}/result/file"
        assert owner.get(endpoint).status_code == 404
        artifact = stores.artifacts().put(relay_thread(task), filename, stream.getvalue())
        queue.finish(queue.claim("test", pool="light"), {"summary": "已生成工作簿", "file_artifact": artifact})
        response = owner.get(endpoint)
        assert response.status_code == 200
        assert response.content == stream.getvalue()
        assert load_workbook(BytesIO(response.content)).active["A1"].value == "11月合计"
        assert unquote(response.headers["content-disposition"]) == f"attachment; filename*=UTF-8''{filename}"
        assert "no-store" in response.headers["cache-control"]
        assert other.get(endpoint).status_code == 404
        preview = f"/api/v1/tasks/{task}/artifacts/{artifact}"
        assert owner.get(preview).json()["is_binary"]
        assert other.get(preview).status_code == 404

        other_task = new_task(conversation=str(uuid4()))
        assert queue.last_document_output(other_task, "analyst") is None
        queue.finish(queue.claim("test", pool="light"), {"file_artifact": artifact})
        assert owner.get(f"/api/v1/tasks/{other_task}/result/file").status_code == 404
        assert queue.last_document_output(new_task(other), "analyst") is None
        followup = new_task()
        assert queue.last_document_output(followup, "analyst") == (task, artifact)
        assert queue.last_document_output(followup, "other-bot") is None


def test_mobile_authorization_form_opens_only_the_referenced_task(tmp_path):
    from test_conversations import enrolled
    from deepheart.scheduling.scheduler import queue_for

    chat, binding, _ = enrolled(tmp_path)
    key = chat.receive("qqapp", "owner", "item", "连接邮箱")
    chat.pin(key, {"entry_bot": "analyst", "bot": "mail"})
    chat.submitted(key)
    q = queue_for(tmp_path)
    q.submit({"kind": "connection", "bot_id": "mail", "chat_context": {"inbound": key}}, task_id=key, pool="light")
    lease = q.claim("test", pool="light")
    q.pause(lease, {"kind": "connection_identification", "summary": "请填写账号"})
    chat.reply(key, "请填写账号", "mail", phase="pause-1", web_form=True)
    with chat.db.connect() as conn:
        ticket = conn.execute("SELECT token FROM chat_web_forms").fetchone()[0]
        assert ticket not in conn.execute("SELECT content FROM chat_replies").fetchone()[0]
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        url = "/api/v1/tasks/" + key
        header = {"X-DeepHeart-Form": ticket}
        assert client.get(url).status_code == 404
        assert client.get(url, headers=header).status_code == 200
        assert client.post(url + "/cancel", headers=header, json={}).status_code == 404
        chat.disable(binding)
        assert client.get(url, headers=header).status_code == 404


def test_health_and_origin_security(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPHEART_MODEL_API_KEY", "super-secret-should-never-leak")
    state = tmp_path / "state"
    app = create_app(state)
    with TestClient(app) as client:
        res = client.get("/api/v1/health")
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "ok"
        assert "preflight" in body and isinstance(body["preflight"]["ok"], bool)
        assert body["avatar_options"]["shapes"]
        assert body["avatar_options"]["colors"]
        assert "super-secret-should-never-leak" not in res.text

        for bad_origin in ("https://evil.example", "http://127.0.0.1:9999"):
            rejected = client.post(
                "/api/v1/bots",
                headers={"Origin": bad_origin},
                json={"bot_id": "x", "name": "X", "duty": "D", "system_prompt": "P"},
            )
            assert rejected.status_code == 403


def test_web_pages_keep_owner_and_cursor_and_report_worker_readiness(tmp_path):
    from deepheart.entrypoints.web.service import WebControlService
    from deepheart.scheduling.scheduler import queue_for

    service = WebControlService(tmp_path)
    q = queue_for(tmp_path)
    try:
        for i in range(12):
            q.submit({"kind": "assistance", "bot_id": "analyst",
                      "web_dialog": {"id": "dialog", "owner": "alice" if i % 2 else "bob"}},
                     task_id=f"page-{i}")
        first = service.list_tasks(web_owner="alice", limit=3)
        assert [t["task_id"] for t in first] == ["page-11", "page-9", "page-7"]
        next_page = service.list_tasks(web_owner="alice", limit=3, before="page-7", dialog_id="dialog")
        assert [t["task_id"] for t in next_page] == ["page-5", "page-3", "page-1"]
        assert service.list_tasks(web_owner="alice", before="page-8") == []
        batch = service.list_tasks(web_owner="alice", ids=("page-1", "page-2", "page-3"))
        assert [t["task_id"] for t in batch] == ["page-3", "page-1"]
        latest = service.list_events(web_owner="alice", recent=True, limit=2)
        assert [e["task_id"] for e in latest["events"]] == ["page-9", "page-11"]
        assert service.health("alice")["status"] == "degraded"
        q.observe_worker("light", "test-worker")
        info = service.health("alice")
        pool = info["queue_summary"]["workers"]["light"]
        assert info["status"] == "ok" and pool["online"] == 1 and pool["queued"] == 12
        assert pool["oldest_wait_seconds"] is not None
        q.observe_worker("light", "test-worker", stopped=True)
        assert service.health("alice")["status"] == "degraded"
    finally:
        service.close()


def test_worker_crash_with_only_an_expired_lease_is_visible(tmp_path):
    from deepheart.scheduling.scheduler import TaskQueue

    now = [100.0]
    q = TaskQueue(tmp_path / "queue.sqlite", clock=lambda: now[0])
    q.submit({"kind": "assistance"})
    q.observe_worker("light", "worker")
    assert q.claim("worker", pool="light", lease_seconds=30)
    now[0] += 62
    pool = q.queue_summary("")["workers"]["light"]
    assert (pool["online"], pool["queued"], pool["expired_leases"]) == (0, 0, 1)


def test_bots_crud_avatars_versions_and_recipes(tmp_path):
    state = tmp_path / "state"
    app = create_app(state)
    with TestClient(app) as client:
        seeded = client.get("/api/v1/bots").json()
        by_id = {b["bot_id"]: b for b in seeded}
        assert {"coder", "reviewer", "analyst"} <= set(by_id)
        assert by_id["analyst"]["ui_profile"]["primary"] is True

        created = client.post(
            "/api/v1/bots",
            json={
                "bot_id": "planner-ops",
                "name": "Planner Ops",
                "duty": "Audit release checklists",
                "system_prompt": "Verify checklists carefully.",
                "tools": ["review"],
                "permissions": ["review_code"],
                "model_tier": "reasoning",
                "shape": "prism",
                "color": "violet",
            },
        )
        assert created.status_code == 201, created.text
        created_data = created.json()
        assert created_data["ui_profile"] == {"shape": "prism", "color": "violet", "primary": False}
        assert created_data["effective_tools"] == ["review"]

        # Visual profile must be decoupled from relay.sqlite BotCard schema.
        core_card = BotRegistry(state / "relay.sqlite").get("planner-ops")
        assert core_card.name == "Planner Ops"
        assert not hasattr(core_card, "shape")
        assert (state / "ui_profiles.json").is_file()

        roster = {b["bot_id"]: b for b in client.get("/api/v1/bots").json()}
        assert roster["analyst"]["ui_profile"]["primary"] is True
        assert roster["planner-ops"]["ui_profile"]["primary"] is False

        patched = client.patch(
            "/api/v1/bots/coder/profile",
            json={"shape": "squircle", "color": "emerald"},
        )
        assert patched.status_code == 200
        assert patched.json()["ui_profile"] == {"shape": "squircle", "color": "emerald", "primary": False}
        assert client.patch("/api/v1/bots/coder/profile", json={"primary": True}).status_code == 400

        proposed = client.post(
            "/api/v1/bots/planner-ops/versions",
            json={
                "expected_version": 1,
                "system_prompt": "Verify checklists and security gates.",
                "promote_immediately": True,
                "evidence": "ui:test-promote",
            },
        )
        assert proposed.status_code == 200
        assert proposed.json()["version"] == 2
        assert len(proposed.json()["versions"]) == 2

        rolled = client.post(
            "/api/v1/bots/planner-ops/versions/1/rollback",
            json={"expected_version": 2, "evidence": "ui:test-rollback"},
        )
        assert rolled.status_code == 200
        assert rolled.json()["version"] == 1

        archived = client.post("/api/v1/bots/planner-ops/archive")
        assert archived.status_code == 200 and archived.json()["status"] == "archived"

        revived = client.post("/api/v1/bots/planner-ops/revive")
        assert revived.status_code == 200 and revived.json()["status"] == "active"

        recipe_res = client.get("/api/v1/bots/planner-ops/export")
        assert recipe_res.status_code == 200
        recipe = recipe_res.json()
        assert recipe["schema"] == 2 and recipe["blueprint"]["prompt"] is None

        imported = client.post("/api/v1/bots/import", json={"recipe": recipe, "bot_id": "planner-copy"})
        assert imported.status_code == 201
        imp_data = imported.json()
        assert imp_data["status"] == "archived"
        digest = imp_data["quarantined_import"]["digest"]

        blocked_revive = client.post("/api/v1/bots/planner-copy/revive")
        assert blocked_revive.status_code == 403

        approved = client.post(
            "/api/v1/bots/planner-copy/approve-import",
            json={"sha256": digest, "reviewer": "operator", "evidence": "ticket-1"},
        )
        assert approved.status_code == 200
        now_revived = client.post("/api/v1/bots/planner-copy/revive")
        assert now_revived.status_code == 200 and now_revived.json()["status"] == "active"


def test_direct_readonly_dispatch_keeps_the_selected_bot_from_queue_to_delivery(tmp_path):
    from test_assistance import _Scripted, call

    state = tmp_path / "state"
    with TestClient(create_app(state)) as client:
        registered = client.post("/api/v1/bots", json={
            "bot_id": "mail", "name": "邮箱通知", "duty": "邮件摘要", "system_prompt": "Summarize supplied mail.",
        })
        assert registered.json()["direct_task_mode"] == "readonly"
        url = "/api/v1/tasks/readonly"
        body = {"bot_id": "mail", "task_id": "mail-summary", "request": "Summarize the supplied message"}
        assert client.post(url, json={**body, "bot_id": "missing"}).status_code == 404
        assert client.post(url, json={**body, "bot_id": "reviewer"}).status_code == 400
        submitted = client.post(url, json=body)
        assert submitted.status_code == 201, submitted.text
        assert submitted.json()["payload"]["bot_id"] == "mail"
        assert client.post(url, json={**body, "bot_id": "analyst"}).status_code == 409
        assert [t["task_id"] for t in client.get("/api/v1/tasks?bot_id=mail").json()] == ["mail-summary"]
        assert client.get("/api/v1/tasks?bot_id=analyst").json() == []
        roster = {b["bot_id"]: b for b in client.get("/api/v1/bots").json()}
        assert roster["mail"]["active_tasks_count"] == 1 and roster["analyst"]["active_tasks_count"] == 0

        model = _Scripted(responses=[call("finish_task", "done", summary="Message summarized", artifact_ids=[])])
        worker = CodingWorker(state, "light-worker", lambda: pytest.fail("unexpected coding tool"), lambda: model, pool="light")
        assert worker.run_once().status == "completed"
        delivered = client.get("/api/v1/tasks/mail-summary").json()["relay"]
        assert [hop["role"] for hop in delivered["trace"]] == ["mail"]
        assert delivered["summary"] == "Message summarized"
        client.post("/api/v1/bots/mail/archive")
        assert client.post(url, json=body).json()["status"] == "completed"
        assert client.post(url, json={**body, "task_id": "archived"}).status_code == 400


def test_tasks_submit_control_patch_artifacts_and_approval(tmp_path, repo):
    state = tmp_path / "state"
    note = tmp_path / "note.txt"
    note.write_bytes(b"DeepHeart release note\n")
    app = create_app(state)

    with TestClient(app) as client:
        ro = client.post(
            "/api/v1/tasks/readonly",
            json={"request": "Summarize release note", "inputs": [str(note)], "task_id": "ro-ui-1"},
        )
        assert ro.status_code == 201, ro.text
        ro_data = ro.json()
        assert ro_data["status"] == "queued"
        assert len(ro_data["artifacts"]) == 1
        art_id = ro_data["artifacts"][0]["artifact_id"]

        art = client.get(f"/api/v1/tasks/ro-ui-1/artifacts/{art_id}")
        assert art.status_code == 200
        assert art.json()["text"] == "DeepHeart release note\n"

        steered = client.post("/api/v1/tasks/ro-ui-1/steer", json={"instruction": "Focus on key risks"})
        assert steered.status_code == 200
        assert steered.json()["control"]["steer_version"] == 1

        cancelled = client.post("/api/v1/tasks/ro-ui-1/cancel", json={})
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"

        coding = client.post(
            "/api/v1/tasks/coding",
            json={
                "repo": str(repo),
                "request": "Set the answer",
                "test_command": _TEST,
                "task_id": "code-ui-1",
            },
        )
        assert coding.status_code == 201

    worker = CodingWorker(state, "ui-test-worker", FixtureRunner)
    completed = worker.run_once()
    assert completed is not None and completed.status == "completed"

    with TestClient(app) as client:
        detail = client.get("/api/v1/tasks/code-ui-1").json()
        assert detail["status"] == "completed"
        assert detail["relay"]["status"] == "succeeded"

        patch_res = client.get("/api/v1/tasks/code-ui-1/patch")
        assert patch_res.status_code == 200
        assert "+2\n" in patch_res.json()["patch"]

        bare = tmp_path / "dest.git"
        bare.mkdir()
        git(bare, "init", "--bare", "--template=")
        git(repo, "push", str(bare), "HEAD:refs/heads/main")

        # Require approval via DEEPHEART_RISK_POLICY, trigger publish -> worker pause -> approve via API.
        policy_file = tmp_path / "risk-policy.json"
        policy_file.write_text(json.dumps({
            "git_publication": {
                "default": "deny",
                "rules": [{"remote": str(bare), "branch": "main", "decision": "require_approval"}],
            },
        }), encoding="utf-8")
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("DEEPHEART_RISK_POLICY", str(policy_file))
            pub_res = client.post(
                "/api/v1/tasks/code-ui-1/publish",
                json={"remote": str(bare), "branch": "main"},
            )
            assert pub_res.status_code == 200, pub_res.text
            pub_body = pub_res.json()
            assert pub_body["status"] == "approval_required"
            approval_id = pub_body["approval_task"]["task_id"]

            paused = worker.run_once()
            assert paused is not None and paused.task_id == approval_id and paused.status == "paused"

        pending = client.get(f"/api/v1/tasks/{approval_id}").json()
        assert pending["status"] == "paused"
        assert pending["pending_approval"] is not None

        approved = client.post(
            f"/api/v1/tasks/{approval_id}/approve",
            json={
                "pause_version": pending["pause_version"],
                "action_sha256": pending["pending_approval"]["action_sha256"],
            },
        )
        assert approved.status_code == 200
        assert approved.json()["status"] == "queued"

        events = client.get("/api/v1/events").json()
        assert events["events"] and events["next_cursor"] > 0


def test_memory_hub_and_gc_endpoints(tmp_path, repo):
    state = tmp_path / "state"
    app = create_app(state)
    memory = MemoryStore(state / "memory.sqlite")
    space_id = MemoryStore.space_for_repo(repo)
    principal = MemoryPrincipal("task-mem-1", "coder", space_id, can_write=True)
    cid1 = memory.save_candidate(principal, "test-rule-1", "Always run pytest before merge", source_ref="diff:1")
    cid2 = memory.save_candidate(principal, "stale-fact", "Outdated host note", source_ref="diff:2")

    with TestClient(app) as client:
        rule_res = client.post(
            "/api/v1/memory/rules",
            json={
                "key": "repo-style",
                "text": "Prefer cohesive modules over God files.",
                "verifier": "owner",
                "source_ref": "manual",
                "scope": "space",
                "repo": str(repo),
            },
        )
        assert rule_res.status_code == 201

        rules = client.get("/api/v1/memory/rules").json()
        assert any(r["key"] == "repo-style" for r in rules["rules"])
        assert space_id in rules["spaces"]

        searched = client.get("/api/v1/memory/entries", params={"query": "cohesive"}).json()
        assert len(searched["entries"]) == 1

        cands = client.get("/api/v1/memory/candidates", params={"space_id": space_id}).json()
        assert {c["id"] for c in cands["candidates"]} == {cid1, cid2}

        confirmed = client.post(
            f"/api/v1/memory/candidates/{cid1}/confirm",
            json={"verifier": "owner", "evidence": "pr-1"},
        )
        assert confirmed.status_code == 200 and confirmed.json()["verified"] is True

        rejected = client.post(
            f"/api/v1/memory/candidates/{cid2}/reject",
            json={"reviewer": "owner", "reason": "obsolete"},
        )
        assert rejected.status_code == 200 and rejected.json()["reject_reason"] == "obsolete"

        gc = client.post("/api/v1/maintenance/gc", json={"retention_seconds": 86400})
        assert gc.status_code == 200 and "workspaces_removed" in gc.json()


def test_cli_ui_subcommand_invokes_uvicorn(tmp_path):
    state = tmp_path / "state"
    with patch("uvicorn.run") as mock_run:
        rc = cli.main(["--state-dir", str(state), "ui", "--host", "127.0.0.1", "--port", "9876", "--cors-dev"])
    assert rc == 0
    assert mock_run.call_count == 1
    _args, kwargs = mock_run.call_args
    assert kwargs["host"] == "127.0.0.1" and kwargs["port"] == 9876


def test_office_live_aggregates_states_and_protects_privacy(tmp_path):
    from datetime import datetime
    from deepheart.bots.registry import BotCard
    from deepheart.entrypoints.web.service import WebControlService
    from deepheart.scheduling.muse_store import MuseStore
    from deepheart.scheduling.scheduler import queue_for
    from deepheart.workflows.runtime_stores import SQLiteRuntimeStores

    state = tmp_path / "state"
    stores = SQLiteRuntimeStores(state)
    reg = stores.registry()
    reg.register(
        BotCard(
            bot_id="dafeiyu",
            name="派大星",
            duty="自主调研与运营",
            system_prompt="TOP_SECRET_SYSTEM_PROMPT_NEVER_LEAK",
            tools=("web_search", "python"),
            permissions=frozenset(),
        )
    )
    reg.register(
        BotCard(
            bot_id="night-owl",
            name="夜猫子",
            duty="夜间值守",
            system_prompt="OWL_SECRET_PROMPT",
            tools=("web_search",),
            permissions=frozenset(),
        )
    )
    reg.register(
        BotCard(
            bot_id="fixer",
            name="修锅侠",
            duty="脚本维护",
            system_prompt="FIXER_SECRET",
            tools=("python",),
            permissions=frozenset(),
        )
    )
    reg.register(
        BotCard(
            bot_id="retired-bot",
            name="退休老哥",
            duty="已退居二线",
            system_prompt="RETIRED_SECRET",
            tools=(),
            permissions=frozenset(),
        )
    )
    reg.set_archived("retired-bot", True)

    q = queue_for(state)
    # 1. Running private chat task on analyst (must NOT expose raw message text)
    q.submit(
        {
            "kind": "assistance",
            "bot_id": "analyst",
            "chat_context": {"inbound": "qq:secret"},
            "request": "SUPER_PRIVATE_BOSS_CHAT_MESSAGE_12345",
        },
        task_id="task-chat-run",
        pool="light",
    )
    q.claim("worker-1", pool="light")

    # 2. Paused task waiting for boss on coder
    q.submit({"kind": "coding", "request": "Patch billing bug"}, task_id="task-code-pause", pool="code")
    paused_lease = q.claim("worker-code", pool="code")
    q.pause(paused_lease, {"kind": "approval_required", "summary": "请蟹老板批准合并补丁"})

    # 3. MuseStore heartbeats, playbooks & activities
    ms = MuseStore(state)
    hb_slacker = ms.upsert_heartbeat(
        "dafeiyu",
        "自主巡航",
        60,
        mode="autonomous",
        active_start_hour=0,
        active_end_hour=24,
    )
    ms.record_run(hb_slacker["id"], status="ok", summary="刚发完一篇英文长文，喝杯海草汁")
    ms.log_activity("dafeiyu", heartbeat_id=hb_slacker["id"], action_type="post", goal="Share skills", status="ok", summary="Posted thread")
    ms.log_activity("dafeiyu", heartbeat_id=hb_slacker["id"], action_type="rest", goal="Break", status="rest", summary="Coffee break")
    ms.update_playbook("dafeiyu", "Be concise and technical.", reason="Boss update", source="owner")

    hb_sleep = ms.upsert_heartbeat(
        "night-owl",
        "白天干活夜里睡",
        60,
        mode="autonomous",
        active_start_hour=9,
        active_end_hour=22,
    )
    ms.record_run(hb_sleep["id"], status="sleep", summary="Off hours sleep")

    hb_err = ms.upsert_heartbeat(
        "fixer",
        "脚本自检",
        30,
        mode="autonomous",
        active_start_hour=0,
        active_end_hour=24,
    )
    ms.record_run(hb_err["id"], status="script_error", summary="exit=1 missing cookie selector")

    app = create_app(state, stores=stores)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 5000)) as client:
        res = client.get("/api/v1/office/live")
        assert res.status_code == 200, res.text
        data = res.json()
        assert "TOP_SECRET_SYSTEM_PROMPT_NEVER_LEAK" not in res.text
        assert "SUPER_PRIVATE_BOSS_CHAT_MESSAGE_12345" not in res.text
        assert data["summary"]["needs_boss"] == 1
        assert data["summary"]["working"] == 1
        assert data["summary"]["sleeping"] == 1
        assert data["summary"]["error"] == 1
        assert data["summary"]["archived"] == 1

        by_id = {b["bot_id"]: b for b in data["bots"]}
        assert by_id["analyst"]["state"] == "working"
        assert by_id["analyst"]["zone"] == "workstation"
        assert by_id["coder"]["state"] == "needs_boss"
        assert by_id["coder"]["zone"] == "meeting"
        assert by_id["dafeiyu"]["state"] == "slacking"
        assert by_id["dafeiyu"]["zone"] == "lounge"
        assert by_id["dafeiyu"]["playbook"]["version"] == 1
        assert by_id["dafeiyu"]["today_stats"]["posts"] == 1
        assert by_id["dafeiyu"]["today_stats"]["rests"] == 1
        assert by_id["night-owl"]["state"] == "sleeping"
        assert by_id["night-owl"]["zone"] == "bedroom"
        assert by_id["fixer"]["state"] == "error"
        assert by_id["fixer"]["zone"] == "workshop"
        assert by_id["retired-bot"]["state"] == "archived"
        assert len(data["recent_feed"]) == 2
        assert data["recent_feed"][0]["bot_name"] == "派大星"

        assert client.get("/api/v1/office/live", headers={"X-DeepHeart-Form": "tok"}).status_code == 403

    with TestClient(app, base_url="http://example.com", client=("127.0.0.1", 5000)) as non_local:
        assert non_local.get("/api/v1/office/live").status_code == 403

    # Verify active-hour rollover at 23:30 puts (9..22) heartbeat to sleep even if last_status='ok'
    svc = WebControlService(state, stores=stores)
    try:
        ms.record_run(hb_sleep["id"], status="ok", summary="Still fine earlier")
        late = svc.office_live(now=datetime(2026, 6, 1, 23, 30).timestamp())
        late_by_id = {b["bot_id"]: b for b in late["bots"]}
        assert late_by_id["night-owl"]["state"] == "sleeping"
        assert late_by_id["night-owl"]["zone"] == "bedroom"
    finally:
        svc.close()


def test_office_direct_approve_cancel_and_clarify_chat_tasks(tmp_path):
    from deepheart.bots.registry import BotCard
    from deepheart.scheduling.scheduler import queue_for
    from deepheart.workflows.runtime_stores import SQLiteRuntimeStores

    state = tmp_path / "state"
    stores = SQLiteRuntimeStores(state)
    stores.registry().register(
        BotCard(
            bot_id="dafeiyu",
            name="派大星",
            duty="自主运营",
            system_prompt="SECRET_PROMPT",
            tools=(),
            permissions=frozenset(),
        )
    )
    q = queue_for(state)

    # 1. Chat-originated paused task needing approval
    q.submit(
        {
            "kind": "assistance",
            "bot_id": "dafeiyu",
            "chat_context": {"inbound": "qq:owner"},
            "request": "CHAT_REQUEST_SECRET",
        },
        task_id="chat-approve-1",
        pool="light",
    )
    lease_approve = q.claim("w1", pool="light")
    q.pause(
        lease_approve,
        {
            "kind": "approval_required",
            "summary": "确认开启定时巡航吗？",
            "action": {"kind": "enable_heartbeat", "bot_id": "dafeiyu"},
            "action_sha256": "a" * 64,
        },
    )

    # 2. Chat-originated paused task needing clarification
    q.submit(
        {
            "kind": "assistance",
            "bot_id": "dafeiyu",
            "chat_context": {"inbound": "qq:owner"},
            "request": "CHAT_CLARIFY_SECRET",
        },
        task_id="chat-clarify-1",
        pool="light",
    )
    lease_clarify = q.claim("w1", pool="light")
    q.pause(lease_clarify, {"kind": "clarification", "summary": "要发英文还是中文？"})

    # 3. Chat-originated paused task to cancel
    q.submit(
        {
            "kind": "assistance",
            "bot_id": "dafeiyu",
            "chat_context": {"inbound": "qq:owner"},
            "request": "CHAT_CANCEL_SECRET",
        },
        task_id="chat-cancel-1",
        pool="light",
    )
    lease_cancel = q.claim("w1", pool="light")
    q.pause(lease_cancel, {"kind": "browser_login", "summary": "需要登录 X"})

    app = create_app(state, stores=stores)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 5000)) as client:
        # Web owner isolation for /api/v1/tasks/{task_id} must remain intact (404)
        assert client.get("/api/v1/tasks/chat-approve-1").status_code == 404

        live = client.get("/api/v1/office/live").json()
        assert "CHAT_REQUEST_SECRET" not in json.dumps(live, ensure_ascii=False)
        patrick = next(b for b in live["bots"] if b["bot_id"] == "dafeiyu")
        pending_by_id = {p["task_id"]: p for p in patrick["pending_tasks"]}
        assert pending_by_id["chat-approve-1"]["can_approve"] is True
        assert pending_by_id["chat-approve-1"]["action_sha256"] == "a" * 64
        assert pending_by_id["chat-clarify-1"]["can_clarify"] is True
        assert pending_by_id["chat-cancel-1"]["needs_form_auth"] is True

        # Reject X-DeepHeart-Form on office actions
        blocked = client.post(
            "/api/v1/office/tasks/chat-approve-1/approve",
            headers={"X-DeepHeart-Form": "tok"},
            json={"pause_version": 1, "action_sha256": "a" * 64},
        )
        assert blocked.status_code == 403

        # Approve chat task directly from office endpoint
        approved = client.post(
            "/api/v1/office/tasks/chat-approve-1/approve",
            json={"pause_version": 1, "action_sha256": "a" * 64},
        )
        assert approved.status_code == 200, approved.text
        assert q.get("chat-approve-1").status == "queued"

        # Clarify chat task directly
        clarified = client.post(
            "/api/v1/office/tasks/chat-clarify-1/resume",
            json={"pause_version": 1, "clarification": "全英文"},
        )
        assert clarified.status_code == 200, clarified.text
        assert q.get("chat-clarify-1").status == "queued"
        assert q.get("chat-clarify-1").approval == {"kind": "clarification", "answer": "全英文"}

        # Cancel remaining paused task directly
        cancelled = client.post("/api/v1/office/tasks/chat-cancel-1/cancel", json={})
        assert cancelled.status_code == 200, cancelled.text
        assert q.get("chat-cancel-1").status == "cancelled"

        final_patrick = next(b for b in cancelled.json()["bots"] if b["bot_id"] == "dafeiyu")
        assert final_patrick["pending_tasks"] == []

    with TestClient(app, base_url="http://example.com", client=("127.0.0.1", 5000)) as non_local:
        assert (
            non_local.post(
                "/api/v1/office/tasks/chat-approve-1/cancel",
                json={},
            ).status_code
            == 403
        )


def test_office_wake_bot_enqueues_heartbeat_task(tmp_path):
    from deepheart.bots.registry import BotCard
    from deepheart.scheduling.muse_store import MuseStore
    from deepheart.scheduling.scheduler import queue_for
    from deepheart.workflows.runtime_stores import SQLiteRuntimeStores

    state = tmp_path / "state"
    stores = SQLiteRuntimeStores(state)
    stores.registry().register(
        BotCard(
            bot_id="dafeiyu",
            name="派大星",
            duty="自主运营",
            system_prompt="SECRET_PROMPT",
            tools=(),
            permissions=frozenset(),
        )
    )
    ms = MuseStore(state)
    hb = ms.upsert_heartbeat(
        "dafeiyu",
        "定时巡航任务",
        60,
        mode="autonomous",
        active_start_hour=0,
        active_end_hour=24,
    )
    ms.record_run(hb["id"], status="timeout", summary="Timed out earlier")

    app = create_app(state, stores=stores)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 5000)) as client:
        res = client.post("/api/v1/office/bots/dafeiyu/wake", json={})
        assert res.status_code == 200, res.text
        data = res.json()
        patrick = next(b for b in data["bots"] if b["bot_id"] == "dafeiyu")
        assert patrick["state"] == "queued"
        assert patrick["zone"] == "workstation"
        assert patrick["current_task"]["kind"] == "muse_heartbeat"

        # Second wake call deduplicates cleanly without creating a second queued task
        res2 = client.post("/api/v1/office/bots/dafeiyu/wake", json={})
        assert res2.status_code == 200
        q_tasks = [t for t in queue_for(state).active_tasks() if t.payload.get("bot_id") == "dafeiyu"]
        assert len(q_tasks) == 1

    with TestClient(app, base_url="http://example.com", client=("127.0.0.1", 5000)) as non_local:
        assert non_local.post("/api/v1/office/bots/dafeiyu/wake", json={}).status_code == 403


def test_delete_custom_bot_and_protect_builtin(tmp_path):
    from deepheart.scheduling.muse_store import MuseStore
    from deepheart.scheduling.scheduler import queue_for

    state = tmp_path / "state"
    app = create_app(state)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 5000)) as client:
        created = client.post(
            "/api/v1/bots",
            json={
                "bot_id": "temp-cleaner",
                "name": "Temp Cleaner",
                "duty": "Temporary bot to delete",
                "system_prompt": "Run one-off checks cleanly.",
                "tools": [],
                "permissions": [],
            },
        )
        assert created.status_code == 201, created.text
        assert created.json()["is_builtin"] is False
        assert created.json()["can_delete"] is True

        roster = {b["bot_id"]: b for b in client.get("/api/v1/bots").json()}
        assert roster["analyst"]["is_builtin"] is True
        assert roster["analyst"]["can_delete"] is False
        assert roster["temp-cleaner"]["is_builtin"] is False
        assert roster["temp-cleaner"]["can_delete"] is True

        live = {b["bot_id"]: b for b in client.get("/api/v1/office/live").json()["bots"]}
        assert live["analyst"]["can_delete"] is False
        assert live["temp-cleaner"]["can_delete"] is True

        patched_profile = client.patch("/api/v1/bots/temp-cleaner/profile", json={"color": "amber"})
        assert patched_profile.status_code == 200

        ms = MuseStore(state)
        ms.upsert_heartbeat("temp-cleaner", "巡检", 60, mode="autonomous", active_start_hour=0, active_end_hour=24)
        ms.upsert_probe(
            probe_id="temp-probe",
            name="Temp Probe",
            channel="rss",
            kind="http_feed",
            target_bot_id="temp-cleaner",
            config={"url": "https://example.com/feed.xml"},
        )
        ms.record_health_failure(
            incident_key="account:temp-cleaner:demo",
            bot_id="temp-cleaner",
            source_kind="channel_account",
            source_id="demo",
            severity="sick",
            error_code="account_not_logged_in",
            summary="未登录",
            recovery_hint="去登录",
            max_heal_attempts=0,
        )

        # Builtin core bots cannot be deleted
        assert client.delete("/api/v1/bots/analyst").status_code == 403
        assert client.get("/api/v1/bots/analyst").status_code == 200

        # Non-existent bot returns 404
        assert client.delete("/api/v1/bots/does-not-exist").status_code == 404

        # Queued / running tasks block deletion with 409
        q = queue_for(state)
        queued_task = q.submit(
            {"kind": "readonly", "bot_id": "temp-cleaner", "request": "still queued"},
            pool="light",
        )
        blocked = client.delete("/api/v1/bots/temp-cleaner")
        assert blocked.status_code == 409
        q.cancel(queued_task.task_id)

        deleted = client.delete("/api/v1/bots/temp-cleaner")
        assert deleted.status_code == 200, deleted.text
        payload = deleted.json()
        assert payload["deleted"] is True
        assert payload["bot_id"] == "temp-cleaner"
        assert payload["cleaned"]["heartbeats"] >= 1
        assert payload["cleaned"]["probes"] >= 1
        assert payload["cleaned"]["incidents"] >= 1
        assert payload["cleaned"]["ui_profile"] >= 1

        assert client.get("/api/v1/bots/temp-cleaner").status_code == 404
        assert all(b["bot_id"] != "temp-cleaner" for b in client.get("/api/v1/office/live").json()["bots"])
        assert ms.list_heartbeats(bot_id="temp-cleaner") == []
        assert ms.list_probes() == []
        assert ms.list_health_incidents(bot_id="temp-cleaner", include_resolved=True) == []

        # Re-creating the same bot_id after deletion succeeds without stale fingerprint collision
        recreated = client.post(
            "/api/v1/bots",
            json={
                "bot_id": "temp-cleaner",
                "name": "Temp Cleaner v2",
                "duty": "Re-hired bot",
                "system_prompt": "Fresh prompt.",
                "tools": [],
                "permissions": [],
            },
        )
        assert recreated.status_code == 201, recreated.text


def test_office_playbook_get_update_and_rollback(tmp_path):
    state = tmp_path / "state"
    app = create_app(state)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 5000)) as client:
        res0 = client.get("/api/v1/office/bots/analyst/playbook")
        assert res0.status_code == 200
        assert res0.json()["current"] is None

        upd1 = client.put(
            "/api/v1/office/bots/analyst/playbook",
            json={"content": "v1: 英文硬核工程师风格", "reason": "初始设定"},
        )
        assert upd1.status_code == 200, upd1.text
        assert upd1.json()["current"]["version"] == 1

        # Secrets in playbook content must be blocked by DLP guard
        bad_secret = client.put(
            "/api/v1/office/bots/analyst/playbook",
            json={"content": "Use token ghp_1234567890abcdefghijklmnop"},
        )
        assert bad_secret.status_code == 400

        upd2 = client.put(
            "/api/v1/office/bots/analyst/playbook",
            json={"content": "v2: 改为中文犀利吐槽风格", "reason": "改语气"},
        )
        assert upd2.status_code == 200
        assert upd2.json()["current"]["version"] == 2
        assert len(upd2.json()["versions"]) == 2

        rb = client.post("/api/v1/office/bots/analyst/playbook/rollback", json={})
        assert rb.status_code == 200, rb.text
        assert rb.json()["current"]["version"] == 3
        assert rb.json()["current"]["content"] == "v1: 英文硬核工程师风格"
        assert rb.json()["current"]["source"] == "rollback"

    with TestClient(app, base_url="http://example.com", client=("127.0.0.1", 5000)) as non_local:
        assert non_local.get("/api/v1/office/bots/analyst/playbook").status_code == 403
        assert non_local.put("/api/v1/office/bots/analyst/playbook", json={"content": "hack"}).status_code == 403


def test_create_bot_minimal_payload_auto_generates_id_and_prompt(tmp_path):
    state = tmp_path / "state"
    app = create_app(state)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 5000)) as client:
        cn_res = client.post(
            "/api/v1/bots",
            json={
                "name": "邮箱秘书",
                "duty": "监听重要新邮件并总结汇报",
            },
        )
        assert cn_res.status_code == 201, cn_res.text
        cn_bot = cn_res.json()
        assert cn_bot["bot_id"].startswith("bot-")
        assert "邮箱秘书" in cn_bot["system_prompt"]
        assert "监听重要新邮件并总结汇报" in cn_bot["system_prompt"]

        en_res = client.post(
            "/api/v1/bots",
            json={
                "name": "Growth Bot",
                "duty": "Track X metrics",
            },
        )
        assert en_res.status_code == 201, en_res.text
        assert en_res.json()["bot_id"] == "growth-bot"

        en_dup = client.post(
            "/api/v1/bots",
            json={
                "name": "Growth Bot",
                "duty": "Track more metrics",
            },
        )
        assert en_dup.status_code == 201, en_dup.text
        assert en_dup.json()["bot_id"] == "growth-bot-2"

        blank_res = client.post(
            "/api/v1/bots",
            json={
                "name": "   ",
                "duty": "valid duty",
            },
        )
        assert blank_res.status_code == 400


def test_office_update_schedule_switches_to_24_7_and_wakes_sleeping_bot(tmp_path):
    from deepheart.scheduling.muse_store import MuseStore

    state = tmp_path / "state"
    ms = MuseStore(state)
    hb = ms.upsert_heartbeat(
        "analyst",
        prompt="自主巡航",
        interval_minutes=180,
        mode="autonomous",
        active_start_hour=9,
        active_end_hour=23,
    )
    ms.record_run(hb["id"], status="sleep", summary="已下班补觉")

    app = create_app(state)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 5000)) as client:
        res = client.put(
            "/api/v1/office/bots/analyst/schedule",
            json={"active_start_hour": 0, "active_end_hour": 24, "interval_minutes": 60},
        )
        assert res.status_code == 200, res.text
        analyst = next(b for b in res.json()["bots"] if b["bot_id"] == "analyst")
        assert analyst["heartbeat"]["active_start_hour"] == 0
        assert analyst["heartbeat"]["active_end_hour"] == 24
        assert analyst["heartbeat"]["interval_minutes"] == 60
        assert analyst["state"] != "sleeping"

    with TestClient(app, base_url="http://example.com", client=("127.0.0.1", 5000)) as non_local:
        assert (
            non_local.put(
                "/api/v1/office/bots/analyst/schedule",
                json={"active_start_hour": 0, "active_end_hour": 24},
            ).status_code
            == 403
        )


def test_create_and_delete_bot_syncs_enabled_chat_endpoint_allowlist(tmp_path):
    from deepheart.scheduling.conversations import Conversations

    state = tmp_path / "state"
    conv = Conversations(state)
    conv.configure(
        "qq-bind-1",
        "qqapp",
        "boss-1",
        ["analyst"],
        channel="qq",
        new_binding=("analyst", b"sealed-qq-secret"),
    )

    app = create_app(state)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 5000)) as client:
        ro_res = client.post(
            "/api/v1/bots",
            json={"name": "CSDN 专栏助手", "duty": "写技术教程并发布"},
        )
        assert ro_res.status_code == 201, ro_res.text
        ro_id = ro_res.json()["bot_id"]

        rw_res = client.post(
            "/api/v1/bots",
            json={"bot_id": "custom-coder", "name": "Dev Bot", "duty": "Write code", "tools": ["code"]},
        )
        assert rw_res.status_code == 201, rw_res.text

        eps = {row["id"]: json.loads(row["bots"]) for row in conv.bindings()}
        assert ro_id in eps["qq-bind-1"]
        assert "custom-coder" not in eps["qq-bind-1"]

        del_res = client.delete(f"/api/v1/bots/{ro_id}")
        assert del_res.status_code == 200, del_res.text
        assert del_res.json()["cleaned"]["chat_endpoints"] == 1
        eps_after = {row["id"]: json.loads(row["bots"]) for row in conv.bindings()}
        assert ro_id not in eps_after["qq-bind-1"]



