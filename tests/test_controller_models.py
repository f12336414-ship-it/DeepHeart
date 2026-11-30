import json
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda
from langchain_openai import ChatOpenAI
from starlette.testclient import TestClient

from deepheart.capabilities.browser import browser
from deepheart.entrypoints.web.app import create_app
from deepheart.runtime.models.model_router import BudgetLimit, ModelUnavailable
from deepheart.workflows import capability_planning, connector_selection, message_routing
from deepheart.workflows.engine import RelayEngine
from deepheart.workflows.model_calls import ControllerModels
from deepheart.workflows.public_reads import PUBLIC_READS
from deepheart.workflows.runtime_stores import SQLiteRuntimeStores
from test_live_personas import PrivateChat, web_turn


@pytest.mark.parametrize("channel", ["web", "qq", "weixin"])
def test_notification_question_reads_current_users_actual_deliveries(tmp_path, monkeypatch, channel):
    def select(system, prompt, **kwargs):
        context = json.loads(prompt)
        assert "notifications.status" in context["tools"]
        assert context["bot"]["instructions"] == SQLiteRuntimeStores(tmp_path).registry().get("analyst").system_prompt
        if channel == "web":
            return {"tool": "notifications.status", "arguments_json": "{}"}
        return {"bot": "analyst", "tool": "notifications.status", "arguments": {}}

    adapter = SimpleNamespace(select_tool=select)
    for module in (connector_selection, message_routing):
        monkeypatch.setattr(module, "resolve_assistant_acp_adapter", lambda *_: adapter)
    RelayEngine(tmp_path).require_readonly_bot("analyst")
    question = "最近的消息你主动推送了吗"
    if channel == "web":
        with TestClient(create_app(tmp_path)) as client:
            task, text = web_turn(tmp_path, client, str(uuid4()), question)
    else:
        task, text = PrivateChat(tmp_path, channel).send(question)
    assert task.status == "completed" and task.result["tool"] == "notifications.status"
    assert task.result["proof"] and "没有" in text and "主动通知" in text


def catalog_config(root, monkeypatch, daily):
    specs = [{"id": protocol, "name": "selected-" + protocol, "provider": "fixture", "protocol": protocol,
              "tier": "fast", "capabilities": ["structured", "tools", "vision"], "context_tokens": 100,
              "max_output_tokens": 20, "input_per_million": "1", "output_per_million": "1"}
             for protocol in ("acp", "internal")]
    path = root / "models.json"
    path.write_text(json.dumps({"billing": {"daily": daily}, "models": specs}))
    monkeypatch.setenv("DEEPHEART_MODEL_ROUTER_CONFIG", str(path))
    monkeypatch.delenv("DEEPHEART_FAST_MODEL", raising=False)
    monkeypatch.delenv("DEEPHEART_CODEX_MODEL", raising=False)


def test_web_remembers_only_notification_access_confirmed_by_its_private_recipient(tmp_path, monkeypatch):
    from deepheart.scheduling.notifications import Notifications
    from deepheart.scheduling.task_ownership import task_binding
    root = tmp_path
    RelayEngine(root).require_readonly_bot("analyst")
    participant = PrivateChat(root, "qq")
    store = Notifications(root)
    plan = SimpleNamespace(endpoint="imap.mail.test", username_format="address")
    store.subscribe("analyst", "mail.test", "private-account", plan, (3, 10), "qq", participant.binding, b"sealed")
    sub, = store.subscriptions()
    store.commit_page(sub, 3, [])
    discovered = []
    def select(system, prompt, **options):
        discovered.append(json.loads(prompt)["notification_bots"])
        return {"tool": "notifications.status", "arguments_json": "{}"}
    monkeypatch.setattr(connector_selection, "resolve_assistant_acp_adapter",
                        lambda *_: SimpleNamespace(select_tool=select))
    url = "http://127.0.0.1"
    with TestClient(create_app(root), base_url=url) as first, TestClient(create_app(root), base_url=url) as other:
        original, _ = web_turn(root, first, str(uuid4()), "之前的提醒怎么没发")
        path = f"/api/v1/tasks/{original.task_id}/notification-access"
        assert not first.get(path).json()["notification_access"]["linked"]
        assert other.post(path).status_code in (403, 404)
        assert first.post(path, headers={"Origin": "https://example.test"}).status_code == 403
        command = first.post(path).json()["command"]
        received = participant.store.receive("demo", participant.peer, "approve-status", command)
        message_routing.dispatch(root, participant.store, participant.channels, received, Event())
        assert "未发现新邮件" in first.get(path).json()["summary"]
        remembered = dict(first.cookies)
        _, private = web_turn(root, other, str(uuid4()), "查我之前的推送设置")
        assert "mail.test" not in private
    with TestClient(create_app(root), base_url=url, cookies=remembered) as restarted:
        task, reply = web_turn(root, restarted, str(uuid4()), "为什么没有主动推送邮件最新消息")
        assert "mail.test" in reply and "未发现新邮件" in reply
        assert discovered == [[], [], ["analyst"]]
        assert not SQLiteRuntimeStores(root).queue().connection_grants("analyst", "imap", "mail.test", task_binding(root, task))
        assert restarted.delete(path).json()["notification_access"] == {"linked": False}
        assert "mail.test" not in restarted.get(path).json()["summary"]


@pytest.mark.parametrize("channel", ["web", "qq", "weixin"])
def test_public_read_uses_same_contract_worker_and_verified_result(tmp_path, monkeypatch, channel):
    schema = PUBLIC_READS["csdn.search_articles"].arguments.model_json_schema()
    observed = []
    args = {"query": "sqlite"}
    def select(system, prompt, **kwargs):
        tools = json.loads(prompt)["tools"]
        assert tools["csdn.search_articles"] == schema
        assert "document.create_file" in tools
        if channel == "web":
            return {"tool": "csdn.search_articles", "arguments_json": json.dumps(args)}
        return {"bot": "analyst", "tool": "csdn.search_articles", "arguments": args}
    adapter = SimpleNamespace(select_tool=select)
    monkeypatch.setattr(message_routing, "resolve_assistant_acp_adapter", lambda *_: adapter)
    monkeypatch.setattr(connector_selection, "resolve_assistant_acp_adapter", lambda *_: adapter)
    def search(root, query, executable):
        observed.append(query)
        return {"status": "completed", "title": "事务示例", "url": "https://example.org/article"}
    monkeypatch.setattr(browser, "search_csdn", search)
    RelayEngine(tmp_path).require_readonly_bot("analyst")
    if channel == "web":
        with TestClient(create_app(tmp_path)) as client:
            task, text = web_turn(tmp_path, client, str(uuid4()), "帮我搜索 SQLite 的文章")
    else:
        task, text = PrivateChat(tmp_path, channel).send("帮我搜索 SQLite 的文章")
    assert observed == ["sqlite"] and task.status == "completed"
    assert task.result["tool"] == "csdn.search_articles" and task.result["proof"]
    assert "事务示例" in text and "https://example.org/article" in text


@pytest.mark.parametrize("backend", ["internal", "acp"])
@pytest.mark.parametrize("channel", ["web", "qq", "weixin", "mcp", "office", "photo"])
def test_zero_budget_blocks_provider_before_every_controller_path(tmp_path, monkeypatch, channel, backend):
    catalog_config(tmp_path, monkeypatch, "0")
    RelayEngine(tmp_path).require_readonly_bot("analyst")
    stores = SQLiteRuntimeStores(tmp_path)
    def forbidden(*args, **kwargs):
        pytest.fail("a provider call escaped a zero budget")
    monkeypatch.setattr(ChatOpenAI, "_generate", forbidden)
    adapter = SimpleNamespace(select_tool=forbidden, structured_reply=forbidden,
                              describe_photo=forbidden) if backend == "acp" else None
    for module in (connector_selection, message_routing, capability_planning):
        monkeypatch.setattr(module, "resolve_assistant_acp_adapter", lambda *_: adapter)
    task = stores.queue().submit({"bot_id": "analyst", "request": "Read one article", "choose_tool": True})
    models = ControllerModels.for_task(tmp_path, stores, task)
    with pytest.raises(BudgetLimit):
        if channel == "web":
            connector_selection.select_tool(tmp_path, stores, task, Event())
        elif channel in ("qq", "weixin"):
            chat = PrivateChat(tmp_path, channel)
            message_routing.choose(tmp_path, chat.channels, {"id": task.task_id, "bots": '["analyst"]',
                "binding": chat.binding, "simulated": False, "channel": channel, "text": "Read one article",
                "created": 1, "quoted": None}, [], Event())
        elif channel == "mcp":
            capability_planning._ask(tmp_path, models, "select", "sample", capability_planning.Selection, Event())
        elif channel == "office":
            models.structured(capability_planning.Selection, "draft", "sample", Event(), adapter,
                              stage="compose", long_form=True)
        else:
            models.describe_photo(adapter, b"sample", "describe", Event())


def test_catalog_only_mcp_uses_selected_model_reserves_and_settles_every_call(tmp_path, monkeypatch):
    catalog_config(tmp_path, monkeypatch, "0.00013")
    monkeypatch.setenv("DEEPHEART_MODEL_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("DEEPHEART_MODEL_API_KEY", "fixture")
    monkeypatch.setattr(capability_planning, "resolve_assistant_acp_adapter", lambda *_: None)
    observed = []
    def generate(self, *args, **kwargs):
        observed.append(self.model_name)
        reply = AIMessage(content='{"index":0}', usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15})
        return ChatResult(generations=[ChatGeneration(message=reply)])
    monkeypatch.setattr(ChatOpenAI, "_generate", generate)
    monkeypatch.setattr(ChatOpenAI, "with_structured_output", lambda self, schema, **kwargs:
                        self | RunnableLambda(lambda message: schema.model_validate_json(message.text)))
    RelayEngine(tmp_path).require_readonly_bot("analyst")
    stores = SQLiteRuntimeStores(tmp_path)
    task = stores.queue().submit({"bot_id": "analyst", "request": "sample", "model_overrides": {"analyst": "internal"}})
    models = ControllerModels.for_task(tmp_path, stores, task)
    assert capability_planning._ask(tmp_path, models, "select", "sample", capability_planning.Selection, None).index == 0
    assert models.router.budget.status().day_reserved_or_spent == 15
    assert stores.model_charges([f"capability-Selection:{task.task_id}"])[0] == 15
    with pytest.raises(BudgetLimit):
        capability_planning._ask(tmp_path, models, "verify", "sample", capability_planning.Selection, None)
    assert observed == ["selected-internal"]


def test_acp_without_metering_respects_limits_and_declared_model_health(tmp_path, monkeypatch):
    calls = []
    adapter = SimpleNamespace(select_tool=lambda *_, **opts: calls.append(opts["model"]) or {"index": 0})
    monkeypatch.setattr(capability_planning, "resolve_assistant_acp_adapter", lambda *_: adapter)
    for daily in ("1", None):
        root = tmp_path / ("limited" if daily else "unlimited")
        root.mkdir(mode=0o700)
        catalog_config(root, monkeypatch, daily)
        RelayEngine(root).require_readonly_bot("analyst")
        stores = SQLiteRuntimeStores(root)
        task = stores.queue().submit({"bot_id": "analyst", "request": "sample"})
        models = ControllerModels.for_task(root, stores, task)
        def ask():
            return capability_planning._ask(root, models, "select", "sample", capability_planning.Selection, None)
        if daily:
            with pytest.raises(BudgetLimit):
                ask()
            assert not calls
        else:
            assert ask().index == 0
            models.router.note_timeout("acp")
            with pytest.raises(ModelUnavailable):
                ask()
            assert calls == ["selected-acp"]


def test_pinned_public_url_can_be_revalidated_across_chat_handoff():
    original = "读 https://Example.org:443"
    first = connector_selection.validate_call(connector_selection.ToolCall(
        tool="browser.read_page", arguments_json=json.dumps({"url": "https://Example.org:443"})), {}, original)
    normalized = first["arguments"]["url"]
    assert normalized == "https://example.org/"
    replay = connector_selection.ToolCall(tool=first["tool"], arguments_json=json.dumps(first["arguments"]))
    assert connector_selection.validate_call(replay, {}, original) == first
    with pytest.raises(ValueError, match="只能读取"):
        connector_selection.validate_call(replay, {}, "读 https://example.org/news")
