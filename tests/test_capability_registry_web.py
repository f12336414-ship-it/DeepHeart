import hashlib

import pytest
from starlette.testclient import TestClient

from deepheart.capabilities import discovery
from deepheart.capabilities.mcp_accounts import digest
from deepheart.entrypoints.web.app import create_app
from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.notifications import identity
from deepheart.scheduling.scheduler import queue_for
from test_mcp_session import recruitment  # noqa: F401 (local HTTP MCP fixture)


API = "/api/v1/capabilities"


def browser(app, *, host="127.0.0.1", peer="127.0.0.1"):
    return TestClient(app, base_url=f"http://{host}", client=(peer, 5000))


@pytest.fixture
def skill_source(monkeypatch):
    document = "---\nname: incident-report\ndescription: Organize an incident report\n---\nRead the supplied timeline."
    body = document.encode()
    blob = hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()

    def get(url, **kwargs):
        if url == discovery.SKILLS_REPO + "/git/trees/main":
            return {"tree": [{"path": "skills/incident-report/SKILL.md", "sha": blob, "mode": "100644",
                              "size": len(body)}]}
        assert url == discovery.SKILLS_REPO + "/git/blobs/" + blob
        return document

    monkeypatch.setattr(discovery, "_get", get)


def test_register_skill_and_scope_grants_to_live_targets(tmp_path, skill_source):
    app = create_app(tmp_path)
    binding = identity("analyst", "qq", "app", "owner")
    weixin = identity("analyst", "weixin", "app", "owner")
    chat = Conversations(tmp_path)
    chat.configure(binding, "app", "owner", ["analyst"], new_binding=("analyst", b"channel-secret"))
    chat.configure(weixin, "app", "owner", ["analyst"], channel="weixin", new_binding=("analyst", b"wx-secret"))
    with browser(app) as owner, browser(app) as other:
        found = owner.post(API + "/discover", json={"service": "incident-report", "requires": "guidance"})
        assert found.status_code == 200, found.text
        discovered = next(entry for entry in found.json()["entries"] if entry["name"] == "incident-report")
        assert discovered["status"] == "discovered" and discovered["kind"] == "skill"
        current_web = next(t["binding"] for t in found.json()["targets"] if t["channel"] == "web")
        dispatched = owner.post("/api/v1/tasks/dispatch", json={"request": "写报告"}).json()["task_id"]
        assert current_web == "web:" + queue_for(tmp_path).get(dispatched).payload["web_dialog"]["owner"]
        assert "channel-secret" not in found.text
        assert "wx-secret" not in found.text
        assert {"binding": binding, "bot_id": "analyst", "channel": "qq"} in found.json()["targets"]
        assert {"binding": weixin, "bot_id": "analyst", "channel": "weixin"} in found.json()["targets"]
        assert {"binding": "local", "bot_id": "analyst", "channel": "local"} in found.json()["targets"]
        assert all(t["bot_id"] != "coder" for t in found.json()["targets"])
        revision = discovered["version"]
        path = API + "/" + discovered["id"]
        generation = discovered["generation"]

        def grant(client, bot, scope, enabled=True):
            nonlocal generation
            response = client.post(path + "/grants", json={"version": revision, "generation": generation,
                                                         "bot_id": bot, "binding": scope, "enabled": enabled})
            if response.status_code == 200:
                generation = next(e["generation"] for e in response.json()["entries"] if e["id"] == discovered["id"])
            return response

        registered = owner.post(path + "/state", json={"version": revision, "generation": generation,
                                                      "status": "registered"})
        assert registered.status_code == 200
        generation = next(e["generation"] for e in registered.json()["entries"] if e["id"] == discovered["id"])
        assert owner.post(path + "/state", json={"version": "0" * 64, "generation": generation,
                                                "status": "disabled"}).status_code == 409
        assert grant(owner, "analyst", current_web).status_code == 200
        pack = {"bot_id": "analyst", "version": 1, "public_prompt": "归纳时间线",
                "dependencies": {discovered["id"]: revision}}
        exported = owner.post("/api/v1/community/package", json=pack)
        assert exported.status_code == 200
        pins = exported.json()["package"]["recipe"]["manifest"]["dependencies"]
        assert pins == [{"id": discovered["id"], "version": revision, "kind": "skill", "name": "incident-report"}]
        assert all(value not in exported.text for value in (current_web, binding, "channel-secret", "wx-secret"))
        assert other.post("/api/v1/community/package", json=pack).status_code == 400
        stale_grant_version = generation
        granted = grant(owner, "analyst", binding)
        assert granted.status_code == 200
        entry = next(e for e in granted.json()["entries"] if e["id"] == discovered["id"])
        assert {item["binding"] for item in entry["grants"]} == {binding, current_web}
        assert owner.post(path + "/grants", json={"version": revision, "generation": stale_grant_version,
                                                 "bot_id": "analyst", "binding": current_web,
                                                 "enabled": False}).status_code == 409
        assert grant(owner, "coder", binding).status_code == 403
        assert grant(owner, "unregistered", "local").status_code == 403
        assert grant(owner, "analyst", identity("some other channel")).status_code == 403
        assert current_web not in other.get(API).text
        assert grant(other, "analyst", current_web).status_code == 403
        assert grant(other, "analyst", current_web, False).status_code == 403
        before_revoke = generation
        assert grant(owner, "analyst", current_web, False).status_code == 200
        assert owner.post(path + "/grants", json={"version": revision, "generation": before_revoke,
                                                 "bot_id": "analyst", "binding": current_web,
                                                 "enabled": True}).status_code == 409

        chat.disable(binding)
        assert grant(owner, "analyst", binding).status_code == 403
        removed = grant(owner, "analyst", binding, False)
        assert removed.status_code == 200
        assert binding not in removed.text
        disabled = owner.post(path + "/state", json={"version": revision, "generation": generation,
                                                    "status": "disabled"})
        assert disabled.status_code == 200
        assert next(e for e in disabled.json()["entries"] if e["id"] == discovered["id"])["status"] == "disabled"
        assert owner.post(path + "/state", json={"version": revision, "generation": generation,
                                                "status": "registered"}).status_code == 409
        assert grant(owner, "analyst", current_web).status_code == 409


def test_registry_rejects_foreign_clients_and_unversioned_changes(tmp_path):
    app = create_app(tmp_path)
    with browser(app, host="example.invalid") as foreign_host, browser(app, peer="198.51.100.7") as remote:
        assert foreign_host.get(API).status_code == 403
        assert remote.get(API, headers={"Host": "localhost"}).status_code == 403

    with browser(app) as local:
        assert local.get(API, headers={"X-DeepHeart-Form": "task-ticket"}).status_code == 403
        data = local.get(API)
        assert data.status_code == 200
        assert data.headers["cache-control"] == "no-store"
        assert "deepheart_browser" in local.cookies
        assert local.post(API + "/discover", json={"service": "example", "requires": "read"},
                          headers={"Origin": "https://other.example"}).status_code == 403
        assert local.post(API + "/discover", data={"service": "example", "requires": "read"}).status_code == 415
        assert local.post(API + "/id/state", json={"status": "registered"}).status_code == 422
        assert local.post(API + "/discover", json={"service": "https://example", "requires": "read"}).status_code == 422
        assert local.post(API + "/id/grants", json={"version": "a", "binding": "local", "bot_id": "analyst",
                                                    "enabled": "yes"}).status_code == 422


def test_register_live_mcp_without_triggering_a_business_tool(tmp_path, recruitment):
    with browser(create_app(tmp_path)) as client:
        discovery_request = {"service": "recruitment", "requires": "write"}
        first = client.post(API + "/discover", json=discovery_request)
        assert first.status_code == 200, first.text
        entry = next(e for e in first.json()["entries"] if e["provider"] == "recruitment")
        assert entry["kind"] == "mcp" and entry["status"] == "discovered"
        assert {"search", "apply"} <= set(entry["tools"])
        path = API + "/" + entry["id"] + "/state"
        assert client.post(path, json={"version": entry["version"], "generation": entry["generation"],
                                       "status": "registered"}).status_code == 200
        again = client.post(API + "/discover", json=discovery_request)
        rows = [e for e in again.json()["entries"] if e["id"] == entry["id"]]
        assert len(rows) == 1 and rows[0]["status"] == "registered"
        assert not rows[0]["grants"] and not recruitment


@pytest.mark.parametrize(("kind", "registry", "accepted"), [
    ("enable_capability", True, True),
    ("grant_capability", True, True),
    ("enable_capability", False, False),
    ("call_capability", True, False),
])
def test_web_once_applies_only_to_displayed_registry_approvals(tmp_path, kind, registry, accepted):
    app = create_app(tmp_path)
    with browser(app) as owner, browser(app) as other:
        create = owner.post("/api/v1/tasks/dispatch", json={"request": "登记此工具"})
        key = create.json()["task_id"]
        path = "/api/v1/tasks/" + key + "/approve"
        q = queue_for(tmp_path)
        lease = q.claim("test", pool="light")
        action = {"kind": kind, "name": "example", "task": key}
        if registry:
            action["registry"] = {"id": "a" * 64, "version": "b" * 64}
        pause = q.pause(lease, {"kind": "approval_required", "action": action,
                               "action_sha256": digest(action), "summary": "待确认"})
        params = {"pause_version": pause.pause_version, "action_sha256": digest(action), "use_once": True}
        assert other.post(path, json=params).status_code == 404
        reply = owner.post(path, json=params)
        assert reply.status_code == (200 if accepted else 409)
        if accepted:
            assert q.get(key).approval["use_once"] is True
        else:
            assert q.get(key).status == "paused"
