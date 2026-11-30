import json
import time
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from deepheart.capabilities.browser import browser
from deepheart.entrypoints.web.app import create_app
from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.scheduler import TaskConflict
from deepheart.workflows import connector_selection
from deepheart.workflows.worker import CodingWorker


def test_default_entry_hands_feed_read_to_specialist_and_returns_browser_evidence(tmp_path, monkeypatch):
    title = "山路边的秋色"
    url = "https://www.xiaohongshu.com/explore/67aaa1112222333344445555"
    request = "请交给小红书专用 Bot，在官方推荐页任选一篇笔记并读回标题和链接。"
    called = []

    def select(system, prompt, **kwargs):
        tools = json.loads(prompt)["tools"]
        assert "xiaohongshu.read_feed" in tools
        return {"tool": "xiaohongshu.read_feed", "arguments_json": "{}",
                "recipient": {"bot_id": "auto-xiaohongshu", "name": "小红书助手", "duty": "阅读小红书推荐笔记"}}

    def read(root, *args, **kwargs):
        called.append(root)
        return {"status": "completed", "detail_status": "opened", "title": title, "url": url}

    monkeypatch.setattr(connector_selection, "resolve_assistant_acp_adapter",
                        lambda *args: SimpleNamespace(select_tool=select))
    monkeypatch.setattr(browser, "read_xiaohongshu_note", read, raising=False)
    with TestClient(create_app(tmp_path)) as ui:
        submitted = ui.post("/api/v1/tasks/dispatch", json={"request": request})
        assert submitted.status_code == 201
        worker = CodingWorker(tmp_path, "light-test", lambda: pytest.fail("unexpected coding tool"), pool="light")
        creation = worker.run_once()
        assert creation.pause_detail["action"]["kind"] == "create_specialist"
        assert ui.post(f"/api/v1/tasks/{creation.task_id}/approve", json={
            "pause_version": creation.pause_version, "action_sha256": creation.pause_detail["action_sha256"]}).status_code == 200
        task = worker.run_once()
        assert task.task_id == submitted.json()["task_id"]
        assert task.status == "completed"
        assert task.payload["routed_from"] == "analyst" and task.payload["bot_id"] == "auto-xiaohongshu"
        assert task.result["tool"] == "xiaohongshu.read_feed" and task.result["detail_status"] == "opened"
        assert task.result["summary"] == title + "\n" + url
        assert called == [tmp_path]


@pytest.mark.parametrize("arguments", [{"url": "https://example.org"}, {"action": "post"}, {"profile": "/home"}])
def test_feed_read_has_no_model_selected_action_origin_or_session(arguments):
    with pytest.raises(ValueError):
        connector_selection.validate_call(
            connector_selection.ToolCall(tool="xiaohongshu.read_feed", arguments_json=json.dumps(arguments)),
            {}, "在推荐页选一篇")


def read_with_login(monkeypatch, tmp_path, observations, *, feed_limit=None):
    headed_calls = []
    results = iter(observations)

    def read(root, *, headed, cancelled, **kwargs):
        assert root == tmp_path and not cancelled()
        assert kwargs == ({"feed_limit": feed_limit} if feed_limit else {})
        headed_calls.append(headed)
        return next(results)

    def select(*args, **kwargs):
        if feed_limit:
            return {"tool": "xiaohongshu.list_feed_cards", "arguments_json": json.dumps({"limit": feed_limit})}
        return {"tool": "xiaohongshu.read_feed", "arguments_json": "{}"}

    monkeypatch.setattr(connector_selection, "resolve_assistant_acp_adapter",
                        lambda *args: SimpleNamespace(select_tool=select))
    monkeypatch.setattr(browser, "read_xiaohongshu_note", read)
    return CodingWorker(tmp_path, "light-test", lambda: None, pool="light"), headed_calls


def test_list_pauses_and_returns_only_verified_cards_without_detail_claim(tmp_path, monkeypatch):
    url = "https://www.xiaohongshu.com/explore/67aaa1112222333344445555"
    worker, calls = read_with_login(monkeypatch, tmp_path, [
        {"status": "verification_required", "error": "小红书需要验证。"},
        {"status": "completed", "cards": [{"title": "山间春色", "url": url}]},
    ], feed_limit=3)
    with TestClient(create_app(tmp_path)) as owner, TestClient(create_app(tmp_path)) as other:
        key = owner.post("/api/v1/tasks/dispatch", json={"request": "列出小红书推荐页可见的三条标题"}).json()["task_id"]
        first = worker.run_once()
        assert first.status == "paused" and first.pause_detail["reason"] == "verification_required"
        path = f"/api/v1/tasks/{key}/resume"
        assert other.post(path, json={"pause_version": first.pause_version}).status_code == 404
        assert owner.post(path, json={"pause_version": first.pause_version}).status_code == 200
        task = worker.run_once()
        assert task.status == "completed"
        assert task.result["tool"] == "xiaohongshu.list_feed_cards" and task.result["proof"] == "visible_feed_cards"
        assert task.result["cards"] == [{"title": "山间春色", "url": url}]
        assert "山间春色" in task.result["summary"] and url in task.result["summary"]
        assert "detail_status" not in task.result and calls == [False, True]


@pytest.mark.parametrize("cards", [[], [{"title": "伪造", "url": "https://example.org/"}]])
def test_list_without_real_cards_cannot_succeed(tmp_path, monkeypatch, cards):
    worker, _ = read_with_login(monkeypatch, tmp_path, [{"status": "completed", "cards": cards}], feed_limit=1)
    with TestClient(create_app(tmp_path)) as owner:
        owner.post("/api/v1/tasks/dispatch", json={"request": "浏览推荐卡片"})
        task = worker.run_once()
        assert task.status == "failed" and task.result["public_error"]


def test_feed_login_resumes_same_task_only_on_owner_and_version_confirmation(tmp_path, monkeypatch):
    note_url = "https://www.xiaohongshu.com/explore/67aaa1112222333344445555"
    worker, calls = read_with_login(monkeypatch, tmp_path, [
        {"status": "login_required", "error": "请登录小红书。"},
        {"status": "completed", "detail_status": "opened", "title": "山间春色", "url": note_url},
    ])
    app = create_app(tmp_path)
    with TestClient(app) as owner, TestClient(app) as other:
        key = owner.post("/api/v1/tasks/dispatch", json={"request": "读一篇小红书推荐笔记"}).json()["task_id"]
        task = worker.run_once()
        assert task.status == "paused" and task.pause_detail["kind"] == "xiaohongshu_login"
        assert task.pause_detail["reason"] == "login_required"
        assert worker.run_once() is None
        version = task.pause_version
        path = f"/api/v1/tasks/{key}/resume"
        assert other.post(path, json={"pause_version": version}).status_code == 404
        assert owner.post(path, json={}).status_code == 409
        assert owner.post(path, json={"pause_version": version - 1}).status_code == 409
        with pytest.raises(TaskConflict):
            worker.queue.resume(key, {"action": "retry"}, pause_version=version)
        assert owner.post(path, json={"pause_version": version}).status_code == 200
        assert owner.post(path, json={"pause_version": version}).status_code == 200
        task = worker.run_once()
        assert task.status == "completed" and task.task_id == key
        assert task.result["title"] == "山间春色" and task.result["url"] == note_url
        assert calls == [False, True]


def test_login_timeout_waits_for_new_confirmation(tmp_path, monkeypatch):
    worker, calls = read_with_login(monkeypatch, tmp_path, [
        {"status": "verification_required", "error": "小红书需要验证。"},
        {"status": "expired", "error": "等待登录超时。"},
    ])
    with TestClient(create_app(tmp_path)) as ui:
        key = ui.post("/api/v1/tasks/dispatch", json={"request": "在小红书看看推荐"}).json()["task_id"]
        first = worker.run_once()
        path = f"/api/v1/tasks/{key}/resume"
        version = {"pause_version": first.pause_version}
        assert ui.post(path, json=version).status_code == 200
        second = worker.run_once()
        assert second.status == "paused" and second.pause_detail["reason"] == "expired"
        assert second.pause_version > first.pause_version and second.approval is None
        assert ui.post(path, json=version).status_code == 409
        assert worker.run_once() is None and calls == [False, True]


def test_cancelling_attended_read_stops_browser_and_discards_card(tmp_path, monkeypatch):
    worker, _ = read_with_login(monkeypatch, tmp_path, [{"status": "login_required", "error": "请登录。"}])
    with TestClient(create_app(tmp_path)) as ui:
        key = ui.post("/api/v1/tasks/dispatch", json={"request": "给我一条小红书推荐"}).json()["task_id"]
        first = worker.run_once()
        path = f"/api/v1/tasks/{key}"
        assert ui.post(path + "/resume", json={"pause_version": first.pause_version}).status_code == 200

        def read(root, *, headed, cancelled):
            assert headed
            assert ui.post(path + "/cancel", json={}).status_code == 200
            deadline = time.monotonic() + 4
            while not cancelled() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert cancelled()
            return {"status": "cancelled"}

        monkeypatch.setattr(browser, "read_xiaohongshu_note", read)
        final = worker.run_once()
        assert final.status == "cancelled" and final.result is None


def test_chat_binding_revoked_during_browser_read_discards_result(tmp_path, monkeypatch):
    chat = Conversations(tmp_path)
    bot = "auto-xiaohongshu"
    chat.configure("binding", "app", "peer", [bot], new_binding=(bot, b"test"))
    key = chat.receive("app", "peer", "message", "推荐一篇小红书笔记")
    chat.pin(key, {"bot": bot, "ref": None})
    chat.submitted(key)
    worker = CodingWorker(tmp_path, "light-test", lambda: None, pool="light")
    worker.queue.submit({"kind": "connection", "bot_id": bot,
                         "chat_context": {"inbound": key, "ref": None},
                         "tool_call": {"tool": "xiaohongshu.read_feed", "arguments": {}}}, task_id=key)

    def read(root, *, headed, cancelled):
        assert not cancelled()
        chat.disable("binding")
        assert cancelled()
        return {"status": "completed", "title": "山间春色",
                "url": "https://www.xiaohongshu.com/explore/67aaa1112222333344445555"}

    monkeypatch.setattr(browser, "read_xiaohongshu_note", read)
    final = worker.run_once()
    assert final.status == "failed" and not final.result


@pytest.mark.parametrize("result", [
    {"status": "unavailable", "error": "小红书推荐页暂不可用。"},
    {"status": "completed", "title": "推荐", "url": "https://www.xiaohongshu.com/"},
    {"status": "completed", "title": "", "url": "https://www.xiaohongshu.com/explore/67aaa1112222333344445555"},
    {"status": "completed", "title": "只有推荐卡片", "url": "https://www.xiaohongshu.com/explore/67aaa1112222333344445555"},
])
def test_feed_without_evidence_fails_with_user_visible_reason(tmp_path, monkeypatch, result):
    worker, calls = read_with_login(monkeypatch, tmp_path, [result])
    with TestClient(create_app(tmp_path)) as ui:
        assert ui.post("/api/v1/tasks/dispatch", json={"request": "给我一条小红书笔记"}).status_code == 201
        task = worker.run_once()
        assert task.status == "failed" and task.result["public_error"]
        assert "url" not in task.result and calls == [False]


@pytest.mark.parametrize("card,expected", [
    ({"title": "周末的花园", "url": "https://www.xiaohongshu.com/explore/67aaa1112222333344445555?tracking=private"}, True),
    ({"title": "其他网站", "url": "https://example.org/post"}, False),
    (None, False),
])
def test_restricted_detail_reports_only_verified_card_and_does_not_request_login(tmp_path, monkeypatch, card, expected):
    worker, calls = read_with_login(monkeypatch, tmp_path, [{
        "status": "access_restricted", "error": "小红书限制了当前网络的访问。", "reason_code": "300012",
        "observed_card": card,
    }])
    with TestClient(create_app(tmp_path)) as ui:
        key = ui.post("/api/v1/tasks/dispatch", json={"request": "去小红书读一篇推荐的笔记"}).json()["task_id"]
        task = worker.run_once()
        assert task.status == "failed" and task.pause_detail is None
        message = task.result["public_error"]
        assert "300012" in message and "详情" in message and "登录" not in message
        assert task.error == message
        assert ("周末的花园" in message) == expected
        assert ("https://www.xiaohongshu.com/explore/67aaa1112222333344445555" in message) == expected
        assert "tracking" not in message and "example.org" not in message
        assert ui.post(f"/api/v1/tasks/{key}/resume", json={}).status_code == 409
        assert worker.run_once() is None and calls == [False]
