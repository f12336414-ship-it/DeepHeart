from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

from fastbot.bots.registry import BotRegistry
from fastbot.entrypoints import cli
from fastbot.entrypoints.web.app import create_app
from fastbot.memory.memory import MemoryPrincipal, MemoryStore
from fastbot.runtime.risk_policy import publication_approval
from fastbot.workflows.worker import CodingWorker, submit_publication_approval
from test_relay import _TEST, FixtureRunner
from test_workspace import git, repo


def test_health_and_origin_security(tmp_path, monkeypatch):
    monkeypatch.setenv("FASTBOT_MODEL_API_KEY", "super-secret-should-never-leak")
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
                "primary": True,
            },
        )
        assert created.status_code == 201, created.text
        created_data = created.json()
        assert created_data["ui_profile"] == {"shape": "prism", "color": "violet", "primary": True}
        assert created_data["effective_tools"] == ["review"]

        # Visual profile must be decoupled from relay.sqlite BotCard schema.
        core_card = BotRegistry(state / "relay.sqlite").get("planner-ops")
        assert core_card.name == "Planner Ops"
        assert not hasattr(core_card, "shape")
        assert (state / "ui_profiles.json").is_file()

        roster = {b["bot_id"]: b for b in client.get("/api/v1/bots").json()}
        assert roster["analyst"]["ui_profile"]["primary"] is False
        assert roster["planner-ops"]["ui_profile"]["primary"] is True

        patched = client.patch(
            "/api/v1/bots/coder/profile",
            json={"shape": "squircle", "color": "emerald", "primary": True},
        )
        assert patched.status_code == 200
        assert patched.json()["ui_profile"] == {"shape": "squircle", "color": "emerald", "primary": True}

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
    note.write_bytes(b"FastBot release note\n")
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
        assert art.json()["text"] == "FastBot release note\n"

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

        # Require approval via FASTBOT_RISK_POLICY, trigger publish -> worker pause -> approve via API.
        policy_file = tmp_path / "risk-policy.json"
        policy_file.write_text(json.dumps({
            "git_publication": {
                "default": "deny",
                "rules": [{"remote": str(bare), "branch": "main", "decision": "require_approval"}],
            },
        }), encoding="utf-8")
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("FASTBOT_RISK_POLICY", str(policy_file))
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
