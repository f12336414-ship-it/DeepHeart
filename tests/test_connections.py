import json
from contextlib import contextmanager
from datetime import datetime

import pytest
from starlette.testclient import TestClient

from deepheart.capabilities import connections
from deepheart.entrypoints.web.app import create_app
from deepheart.workflows.worker import CodingWorker


from deepheart.workflows import connector_selection
from deepheart.workflows.connector_selection import ToolCall, validate_call


@pytest.fixture
def tool_choices(monkeypatch):
    """Script only the model's output. Exercise real validation, queue, discovery and reads."""
    replies = {}
    def choose(state_dir, stores, task, cancel, factory):
        tool, args = replies[task.payload["request"]]
        return validate_call(ToolCall(tool=tool, arguments_json=json.dumps(args)), connections.installed_connectors(),
                             task.payload["request"])
    monkeypatch.setattr(connector_selection, "select_tool", choose)
    return replies


@pytest.mark.parametrize("tool,args", [
    ("imap.delete", {}), ("imap.read_inbox", {"count": -1}), ("imap.read_inbox", {"endpoint": "other"}),
    ("imap.read_inbox", {"where": "received >"}), ("imap.read_inbox", {"criteria": ["ALL\r\nLOGOUT"]}),
    ("github.list_issues", {"repository": "stranger/private"}), ("conversation", {"summary":"invented"}),
])
def test_invalid_or_invented_tool_call_is_rejected(tool, args):
    with pytest.raises(ValueError):
        validate_call(ToolCall(tool=tool, arguments_json=json.dumps(args)), connections.installed_connectors(), "hello")


def test_request_cli_uses_connection_channel_and_replays_same_operation(tmp_path, capsys, monkeypatch):
    from deepheart.entrypoints.cli import main
    from deepheart.workflows.planning import RequestDecision
    monkeypatch.setattr("deepheart.entrypoints.cli.resolve_request", lambda *a, **kw: RequestDecision(
        action="new", role="analyst", task_id=None, instruction=None, plan=None, candidate_ids=[]))
    args = ["--state-dir", str(tmp_path / "state"), "request", "--request", "接入一个QQ邮箱", "--operation-id", "mail-setup"]
    assert main(args) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["payload"]["choose_tool"]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["task_id"] == first["task_id"]


def test_connect_verify_and_reuse_without_exposing_credentials(tmp_path, monkeypatch, tool_choices):
    tool_choices.update({
        "连接 demo.example 邮箱": ("imap.connect", {}), "能看到邮箱嘛": ("imap.check", {}),
        "我的第一条邮件是什么": ("imap.read_inbox", {}), "能看看邮箱里最近三封邮件吗？": ("imap.read_inbox", {"count": 3}),
        "说说你现在有哪些对接能力": ("conversation", {}), "验证 demo.example 邮箱连接": ("imap.check", {}),
        "接入 demo.example 邮箱": ("imap.connect", {}), "看看 owner@demo.example 邮箱的第一封邮件": ("imap.read_inbox", {"mailbox": "owner@demo.example"}),
        "能访问 owner@demo.example 吗？": ("imap.check", {}),
    })
    state = tmp_path / "state"
    xml = b"""<clientConfig><emailProvider><domain>demo.example</domain>
      <incomingServer type="imap"><hostname>mail.demo.example</hostname><port>993</port>
      <socketType>SSL</socketType><username>%EMAILADDRESS%</username>
      <authentication>password-cleartext</authentication></incomingServer></emailProvider></clientConfig>"""
    monkeypatch.setattr(connections, "_get", lambda url: xml)
    secret = "fixture-credential"
    accounts = {"owner@demo.example", "second@demo.example"}
    messages = [b"Subject: Older\r\nFrom: Alice <alice@example.org>\r\n\r\n",
                b"Subject: =?utf-8?b?5rWL6K+V?=\r\nFrom: Bob <bob@example.org>\r\n\r\n"]
    inbox = FixtureInbox({i: (msg, 18) for i, msg in enumerate(messages, 101)})
    fetches = inbox.fetches
    class Mail:
        def login(self, account, password):
            if account not in accounts or password != secret:
                raise connections.LoginError("authentication rejected")

        def select_folder(self, name, readonly):
            assert name == "INBOX" and readonly
            return {b"UIDVALIDITY": 8, b"EXISTS": len(messages)}

        search = inbox.search
        fetch = inbox.fetch

    @contextmanager
    def open_mail(host, port, *, ssl, ssl_context, timeout):
        assert host == "mail.demo.example" and port == 993 and ssl and ssl_context.check_hostname
        yield Mail()

    monkeypatch.setattr(connections, "IMAPClient", open_mail)
    def worker():
        return CodingWorker(state, "test-light", lambda: pytest.fail("unexpected coding tool"), pool="light")

    with TestClient(create_app(state), base_url="http://127.0.0.1") as client:
        for name in ("bot-a", "bot-b"):
            assert client.post("/api/v1/bots", json={"bot_id": name, "name": name, "duty": "mail", "system_prompt": "mail"}).status_code == 201

        def submit(text, bot="bot-a"):
            response = client.post("/api/v1/tasks/dispatch", json={"request": text, "bot_id": bot})
            assert response.status_code == 201, response.text
            return response.json()["task_id"]

        task_id = submit("连接 demo.example 邮箱")
        url = f"/api/v1/tasks/{task_id}"
        paused = worker().run_once()
        assert paused.status == "paused" and paused.pause_detail["kind"] == "connection_authorization"
        assert client.post(url + "/resume", json={"pause_version": paused.pause_version}).status_code == 409
        fields = {"pause_version": paused.pause_version, "account": "owner@demo.example", "secret": secret}
        grant = url + "/connection/authorize"
        assert client.post(grant, json=fields, headers={"Origin":"https://foreign.example"}).status_code == 403
        assert client.post(grant, json={**fields, "pause_version": 999}).status_code == 409
        bad = client.post(grant, json={**fields, "secret": "invalid"})
        assert bad.status_code == 400 and "invalid" not in bad.text
        assert client.get(url).json()["status"] == "paused"
        result = client.post(grant, json=fields)
        assert result.status_code == 200 and result.json()["status"] == "completed"
        assert "EXAMINE INBOX" in result.json()["result"]["proof"] and secret not in result.text
        assert secret not in client.get(url).text
        assert client.get("/api/v1/tasks?bot_id=bot-a").json()[0]["task_id"] == task_id
        assert client.get("/api/v1/tasks?bot_id=bot-b").json() == []
        assert all(secret.encode() not in f.read_bytes() for f in state.rglob("*") if f.is_file())
        submit("能看到邮箱嘛")
        checked = worker().run_once()
        assert checked.payload["kind"] == "connection" and checked.status == "completed"
        assert checked.result["provider"] == "demo.example" and "EXAMINE INBOX" in checked.result["proof"]
        submit("我的第一条邮件是什么")
        read = worker().run_once()
        assert read.status == "completed" and read.result["messages"][0]["subject"] == "测试"
        assert "Bob" in read.result["summary"] and fetches[-1][0] == [102]
        assert "HEADER.FIELDS" in fetches[-1][1][0]
        submit("能看看邮箱里最近三封邮件吗？")
        assert [m["subject"] for m in worker().run_once().result["messages"]] == ["测试", "Older"]
        submit("我的第一条邮件是什么", "bot-b")
        unbound = worker().run_once()
        assert unbound.status == "paused" and unbound.pause_detail["kind"] == "connection_identification"
        assert len(fetches) == 2
        submit("能看到邮箱嘛", "bot-b")
        absent = worker().run_once()
        assert absent.result["available"] is False and "demo.example" not in str(absent.result)
        from test_assistance import _Scripted, call
        for bot in ("bot-a", "bot-b"):
            model = _Scripted(responses=[call("finish_task", "done", summary="Account information", artifact_ids=[])])
            submit("说说你现在有哪些对接能力", bot)
            assistant = CodingWorker(state, "test-light", lambda: None, lambda: model, pool="light")
            assert assistant.run_once().status == "completed"
            prompt = json.loads(model.seen_requests[0])
            operations = json.loads(prompt["handoff"]["summary"])["controller_operations"]
            assert "github.list_issues" in operations and "csdn.search_articles" in operations
            assert "unavailable" not in operations and "conversation" not in operations
            if bot == "bot-a":
                assert prompt["bot_connections"]["saved_authorizations"] == [
                    {"connector": "imap", "provider": "demo.example", "accounts": 1}
                ]
            else:
                assert "bot_connections" not in prompt
            assert secret not in model.seen_requests[0] and "owner@" not in model.seen_requests[0]
        submit("验证 demo.example 邮箱连接")
        assert worker().run_once().status == "completed"
        submit("验证 demo.example 邮箱连接", "bot-b")
        assert worker().run_once().result["available"] is False
        second = submit("接入 demo.example 邮箱")
        challenge = worker().run_once()
        assert client.post(f"/api/v1/tasks/{second}/connection/authorize", json={
            **fields, "account": "second@demo.example", "pause_version": challenge.pause_version,
        }).status_code == 200
        submit("能看到邮箱嘛")
        ambiguous = worker().run_once()
        assert ambiguous.status == "paused" and "多个" in ambiguous.pause_detail["summary"] and ambiguous.result is None
        submit("我的第一条邮件是什么")
        choice = worker().run_once()
        assert choice.status == "paused" and "多个" in choice.pause_detail["summary"] and len(fetches) == 2
        submit("看看 owner@demo.example 邮箱的第一封邮件")
        assert worker().run_once().result["messages"][0]["subject"] == "测试"
        submit("能访问 owner@demo.example 吗？")
        assert worker().run_once().result["available"] is True
        accounts.remove("owner@demo.example")
        submit("能访问 owner@demo.example 吗？")
        rejected = worker().run_once()
        assert rejected.status == "paused" and rejected.result is None
        accounts.add("owner@demo.example")
        identified = client.post(f"/api/v1/tasks/{unbound.task_id}/connection/identify", json={
            "account": "owner@demo.example", "pause_version": unbound.pause_version,
        })
        assert identified.status_code == 200
        ready = worker().run_once()
        assert ready.task_id == unbound.task_id and ready.pause_detail["kind"] == "connection_authorization"
        first_read = client.post(f"/api/v1/tasks/{ready.task_id}/connection/authorize", json={
            **fields, "pause_version": ready.pause_version,
        })
        assert first_read.status_code == 200 and first_read.json()["result"]["messages"][0]["subject"] == "测试"


@pytest.mark.parametrize("reject_after_id", [False, True])
def test_netease_requires_client_id_before_readonly_inbox(monkeypatch, reject_after_id):
    from contextlib import nullcontext
    from unittest.mock import Mock

    session = Mock()
    session.has_capability.side_effect = lambda name: name == "ID"

    def examine(folder, readonly):
        assert (folder, readonly) == ("INBOX", True)
        if not session.id_.called or reject_after_id:
            raise connections.IMAPClientError("EXAMINE Unsafe Login. private-server-detail")
        return {b"UIDVALIDITY": 11}

    session.select_folder.side_effect = examine
    monkeypatch.setattr(connections, "IMAPClient", lambda *a, **k: nullcontext(session))
    plan = connections.ConnectionPlan("163.com", "imap.163.com", "只读")
    if reject_after_id:
        with pytest.raises(connections.ConnectionUnavailable, match="安全策略") as failure:
            connections.ImapConnector().verify(plan, "demo@163.com", "grant")
        assert "private-server-detail" not in str(failure.value)
    else:
        account = connections.ImapConnector().verify(plan, "demo@163.com", "grant")
        assert account.identity == "demo@163.com"
    assert [call[0] for call in session.method_calls] == ["login", "has_capability", "id_", "select_folder"]
    fields, = session.id_.call_args.args
    assert fields["name"] == "DeepHeart" and fields["version"]
    assert "demo@" not in str(fields) and "grant" not in str(fields)


class FixtureInbox:
    def __init__(self, messages):
        self.messages = messages
        self.fetches = []
        self.searches = []

    def search(self, criteria, charset=None):
        self.searches.append((criteria, charset))
        return list(self.messages)

    def fetch(self, uids, fields):
        self.fetches.append((uids, fields))
        assert fields[0].startswith("BODY.PEEK[")
        body = fields[0].startswith("BODY.PEEK[]")
        key = b"BODY[]<0>" if body else b"BODY[HEADER.FIELDS (SUBJECT FROM TO CC DATE)]<0>"
        return {
            uid: {key: msg if body else msg.partition(b"\r\n\r\n")[0] + b"\r\n\r\n",
                  b"FLAGS": (), b"RFC822.SIZE": len(msg), b"INTERNALDATE": datetime(2026, 11, day, 12).astimezone()}
            for uid in uids if uid in self.messages for msg, day in [self.messages[uid]]
        }


def test_read_inbox_handles_empty_range_limits_and_mime():
    from deepheart.capabilities.mailbox import MailboxReadError, MailboxQuery, read_inbox

    inbox = FixtureInbox({})
    folder = {b"UIDVALIDITY": 8}
    query = MailboxQuery(oldest=True, body=True)
    result = read_inbox(inbox, folder, query)
    assert result["messages"] == [] and "空" in result["summary"] and not inbox.fetches
    html = b"Content-Type: text/html; charset=utf-8\r\n\r\n<head>hidden</head><p>Hello</p><script>ignore</script>"
    inbox.messages.update({i: (html, 10) for i in range(101, 118)})
    result = read_inbox(inbox, folder, query)
    assert inbox.fetches[-1][0] == [101] and result["messages"][0]["excerpt"] == "Hello"
    assert result["uidvalidity"] == 8 and result["uids"] == [101]
    read_inbox(inbox, folder, MailboxQuery(offset=1))
    assert inbox.fetches[-1][0] == [116]
    inbox.search = lambda *args, **kw: [118]
    with pytest.raises(MailboxReadError, match="移动或删除"):
        read_inbox(inbox, folder, MailboxQuery())


@pytest.mark.parametrize("where,expected", [
    ("received >= '2026-11-10' && received <= '2026-11-18' && contains(sender, 'alice')", [41, 40]),
    ("received == '2026-11-20'", []),
    ("contains(subject, 'special') || received == '2026-11-09'", [42, 39]),
])
def test_generic_search_fetches_only_matching_bodies(where, expected):
    from deepheart.capabilities.mailbox import MailboxQuery, read_inbox

    inbox = FixtureInbox({
        uid: (f"Subject: {subject}\r\nFrom: alice@example.org\r\n\r\nmessage-{uid}".encode(), day)
        for uid, day, subject in [(39, 9, "old"), (40, 10, "first"), (41, 18, "last"), (42, 19, "special")]
    })
    args = {"criteria": ["TEXT", "邮件"], "where": where, "body": True, "count": 5}
    call = validate_call(ToolCall(tool="imap.read_inbox", arguments_json=json.dumps(args)),
                         connections.installed_connectors(), "查找符合条件的邮件")
    result = read_inbox(inbox, {b"UIDVALIDITY": 8}, MailboxQuery.model_validate(call["arguments"]))
    assert inbox.searches == [(["TEXT", "邮件"], "UTF-8")]
    assert result.get("uids", []) == expected
    assert [uid for ids, fields in inbox.fetches if fields[0].startswith("BODY.PEEK[]") for uid in ids] == expected
    assert [msg["excerpt"] for msg in result["messages"]] == [f"message-{uid}" for uid in expected]


def test_mailbox_scope_is_independent_of_sender():
    connector = connections.ImapConnector()
    request = "在 QQ 邮箱里查 alice@example.com 发来的邮件"
    assert connector.search_scope(None, request) == (None, None)
    assert connector.search_scope("qq.com", request) == ("qq.com", None)
    with pytest.raises(connections.ConnectionUnavailable):
        connector.search_scope("someone@else.com", request)
    with pytest.raises(connections.ConnectionUnavailable):
        connector.search_scope("ice@example.com", request)


def test_console_assigns_missing_specialist_and_resumes_original_request(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from deepheart.capabilities.browser import browser

    actions = iter([
        {"tool": "clarify", "arguments_json": '{"question":"想在 CSDN 做什么？"}',
         "recipient": {"bot_id": "auto-csdn", "name": "CSDN 助手", "duty": "处理 CSDN 文章请求"}},
        {"tool": "csdn.search_articles", "arguments_json": '{"query":"Python"}'},
        {"tool": "csdn.search_articles", "arguments_json": '{"query":"SQLite"}',
         "recipient": {"bot_id": "auto-csdn"}},
    ])
    prompts = []
    def select(system, prompt, **kwargs):
        prompts.append(json.loads(prompt))
        return next(actions)
    monkeypatch.setattr(connector_selection, "resolve_assistant_acp_adapter",
                        lambda *args: SimpleNamespace(select_tool=select))
    monkeypatch.setattr(browser, "search_csdn", lambda root, query, executable:
                        {"status": "completed", "title": query + " 教程", "url": "https://blog.csdn.net/example/article/details/1"})
    worker = CodingWorker(tmp_path, "light-test", lambda: None, pool="light")
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as ui:
        def dispatch(text):
            return ui.post("/api/v1/tasks/dispatch", json={"request": text}).json()["task_id"]
        key = dispatch("我想让你帮我操作csdn")
        creation = worker.run_once()
        assert creation.status == "paused" and creation.pause_detail["action"]["kind"] == "create_specialist"
        assert ui.get("/api/v1/bots/auto-csdn").status_code == 404
        assert ui.post(f"/api/v1/tasks/{key}/approve", json={"pause_version": creation.pause_version,
                       "action_sha256": creation.pause_detail["action_sha256"]}).status_code == 200
        paused = worker.run_once()
        assert paused.status == "paused" and paused.pause_detail["kind"] == "clarification"
        assert paused.payload["bot_id"] == "auto-csdn"
        bot = ui.get("/api/v1/bots/auto-csdn").json()
        assert bot["name"] == "CSDN 助手" and not bot["permissions"]
        url = f"/api/v1/tasks/{key}/resume"
        version = {"pause_version": paused.pause_version}
        assert ui.post(url, json=version).status_code == 409
        answer = {**version, "clarification": "搜 Python 的文章"}
        assert ui.post(url, json=answer).status_code == 200
        assert ui.post(url, json=answer).status_code == 200
        done = worker.run_once()
        assert done.task_id == key and done.result["title"] == "Python 教程"
        assert "搜 Python 的文章" in prompts[1]["request"]
        dispatch("去 CSDN 找 SQLite 的文章")
        assert worker.run_once().payload["bot_id"] == "auto-csdn"
        assert any(b["bot_id"] == "auto-csdn" for b in prompts[2]["available_bots"])
        assert len([b for b in ui.get("/api/v1/bots").json() if b["bot_id"] == "auto-csdn"]) == 1


def test_default_entry_is_pinned_and_explicit_recipient_skips_directory(tmp_path, monkeypatch):
    from types import SimpleNamespace

    calls = []
    def planner(root, who):
        def decide(system, prompt, **kwargs):
            calls.append((who, "available_bots" in json.loads(prompt)))
            return {"tool": "clarify", "arguments_json": '{"question":"需要查询什么？"}'}
        return SimpleNamespace(select_tool=decide)
    monkeypatch.setattr(connector_selection, "resolve_assistant_acp_adapter", planner)
    worker = CodingWorker(tmp_path, "test", lambda: None, pool="light")
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as ui:
        assert ui.post("/api/v1/bots", json={"bot_id":"desk","name":"Desk","duty":"intake",
                       "system_prompt":"route","primary":True}).status_code == 201
        def submit(**params):
            res = ui.post("/api/v1/tasks/dispatch", json={"request": "帮我查一下", **params})
            assert res.status_code == 201, res.text
            return res.json()
        first = submit(task_id="entry-test")
        assert first["payload"]["entry_bot"] == first["payload"]["bot_id"] == "desk"
        assert ui.patch("/api/v1/bots/analyst/profile", json={"primary":True}).status_code == 200
        assert submit(task_id="entry-test")["payload"]["entry_bot"] == "desk"
        assert worker.run_once().status == "paused"
        assert "entry_bot" not in submit(bot_id="analyst")["payload"]
        assert worker.run_once().status == "paused"
        assert "entry_bot" not in submit(bot_id="desk")["payload"]
        assert worker.run_once().status == "paused"
        assert calls == [("desk", True), ("analyst", False), ("desk", False)]


def test_specialist_registration_reuses_races_and_respects_scope(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from deepheart.bots.registry import BotCard, BotRegistry
    from deepheart.workflows.connector_selection import local_dispatch
    from deepheart.workflows.specialists import Recipient, resolve_recipient

    registry = BotRegistry(tmp_path / "registry.sqlite")
    specs = [Recipient(bot_id="auto-notes", name="笔记助手", duty=duty)
             for duty in ("查阅笔记", "整理笔记")]
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(lambda spec: resolve_recipient(registry, spec, create=True), specs)) == ["auto-notes"] * 2
    assert len(registry.list_all()) == 1
    registry.set_archived("auto-notes", True)
    with pytest.raises(ValueError):
        resolve_recipient(registry, specs[0])
    registry.register(BotCard("writer", "writer", "write", "write", permissions=frozenset({"write"})))
    with pytest.raises(ValueError):
        resolve_recipient(registry, Recipient(bot_id="writer"))
    assert not local_dispatch({"choose_tool": True, "chat_context": {}})
    assert not local_dispatch({"choose_tool": True, "document_manifest_id": "private"})


def test_other_protocol_and_unavailable_service(tmp_path, monkeypatch, tool_choices):
    tool_choices.update({"接入 GitHub": ("github.connect", {}), "请接入未知服务": ("unavailable", {})})
    state = tmp_path / "state"
    def profile(url, headers):
        assert url == "https://api.github.com/user" and headers == {"Authorization":"Bearer fake-token"}
        return json.dumps({"id": 52, "login": "demo"}).encode()
    monkeypatch.setattr(connections, "_get", profile)
    worker = CodingWorker(state, "light", lambda: pytest.fail("unexpected coding tool"), pool="light")
    with TestClient(create_app(state), base_url="http://127.0.0.1") as client:
        for request, expected in [("接入 GitHub", "connection_authorization"), ("请接入未知服务", "connection_discovery")]:
            task = client.post("/api/v1/tasks/dispatch", json={"request":request}).json()
            paused = worker.run_once()
            if request == "请接入未知服务":
                assert paused.status == "failed" and paused.result is None
                continue
            assert paused.task_id == task["task_id"] and paused.pause_detail["kind"] == expected
            if expected == "connection_authorization":
                url = f"/api/v1/tasks/{paused.task_id}/connection/authorize"
                result = client.post(url, json={"pause_version":paused.pause_version,"account":"","secret":"fake-token"})
                assert result.status_code == 200 and result.json()["result"]["endpoint"] == "api.github.com"


def test_installed_alternative_is_discovered_when_first_method_fails(tmp_path, monkeypatch, tool_choices):
    tool_choices["接入 GitHub"] = ("github.connect", {})
    class Alternative(connections.GitHubConnector):
        name = "installed-example"

        def discover(self, provider):
            return connections.ConnectionPlan(provider, "adapter.example", "read identity")

    class Entry:
        def load(self):
            return Alternative

    monkeypatch.setattr(connections, "entry_points", lambda **_: [Entry()])
    def unavailable(self, provider):
        raise connections.ConnectionUnavailable("Primary unavailable")
    monkeypatch.setattr(connections.GitHubConnector, "discover", unavailable)
    state = tmp_path / "state"
    with TestClient(create_app(state), base_url="http://127.0.0.1") as client:
        task = client.post("/api/v1/tasks/dispatch", json={"request": "接入 GitHub"}).json()
        paused = CodingWorker(state, "test-light", lambda: None, pool="light").run_once()
        assert paused.task_id == task["task_id"]
        assert paused.pause_detail["connector"] == "installed-example"


def test_mailbox_identity_drives_discovery_and_cancellation_fences_grant(tmp_path, monkeypatch, tool_choices):
    tool_choices["帮我绑定一个邮箱"] = ("imap.connect", {})
    state = tmp_path / "state"
    def discover(self, provider):
        assert provider == "demo.example"
        return connections.ConnectionPlan(provider, "imap.demo.example", "read INBOX")
    monkeypatch.setattr(connections.ImapConnector, "discover", discover)
    worker = CodingWorker(state, "light", lambda: None, pool="light")
    with TestClient(create_app(state), base_url="http://127.0.0.1") as client:
        task_id = client.post("/api/v1/tasks/dispatch", json={"request": "帮我绑定一个邮箱"}).json()["task_id"]
        url = "/api/v1/tasks/" + task_id
        paused = worker.run_once()
        assert paused.pause_detail["kind"] == "connection_identification"
        ident = client.post(url + "/connection/identify", json={"account": "user@demo.example", "pause_version": 1})
        assert ident.status_code == 200 and "user@" not in ident.text
        ready = worker.run_once()
        assert ready.pause_detail["plan"]["provider"] == "demo.example"

        def verify(self, plan, account, secret):
            worker.queue.cancel(task_id)
            return connections.VerifiedAccount(account, "fixture verification")
        monkeypatch.setattr(connections.ImapConnector, "verify", verify)
        result = client.post(url + "/connection/authorize", json={
            "account": "user@demo.example", "secret": "dummy", "pause_version": ready.pause_version,
        })
        assert result.status_code == 409
        assert worker.queue.get(task_id).status == "cancelled"
        assert worker.queue.connection_grants("analyst", "imap", "demo.example", "local") == {}


def test_model_selects_github_and_only_service_results_complete(tmp_path, monkeypatch):
    state = tmp_path / "state"
    decisions = iter(["github.list_issues", "github.list_issues", "github.list_issues", "made.up"])
    class Planner:
        def select_tool(self, system, prompt, **kwargs):
            context = json.loads(prompt)
            assert "github.list_issues" in context["tools"] and "imap.read_inbox" in context["tools"]
            return {"tool": next(decisions), "arguments_json": '{"repository":"example/repo","count":1}'}
    monkeypatch.setattr(connector_selection, "resolve_assistant_acp_adapter", lambda *_: Planner())
    responses = iter([
        {"total_count": 1, "incomplete_results": False, "items": [
            {"number": 7, "title": "From GitHub", "html_url": "https://github.com/example/repo/issues/7"}]},
        {"total_count": 0, "incomplete_results": False, "items": []},
        {"total_count": 0, "incomplete_results": True, "items": []},
    ])
    def github(url, headers):
        assert url.startswith("https://api.github.com/search/issues?") and "Authorization" not in headers
        assert "repo%3Aexample%2Frepo" in url and "is%3Aissue" in url
        return json.dumps(next(responses)).encode()
    monkeypatch.setattr(connections, "_get", github)
    worker = CodingWorker(state, "light", lambda: pytest.fail("unexpected runner"), pool="light")
    with TestClient(create_app(state), base_url="http://127.0.0.1") as client:
        def run():
            task = client.post("/api/v1/tasks/dispatch", json={"request": "example/repo 有什么待处理的？"}).json()
            result = worker.run_once()
            assert result.task_id == task["task_id"]
            return result
        result = run()
        assert result.status == "completed" and result.result["issues"][0]["number"] == 7
        assert result.result["tool"] == result.payload["tool_call"]["tool"] == "github.list_issues"
        assert run().result["issues"] == []
        for _ in range(2):
            failed = run()
            assert failed.status == "failed" and failed.result is None


def test_github_personal_query_continues_after_authorization(tmp_path, monkeypatch, tool_choices):
    state = tmp_path / "state"
    request = "分给我的事情有哪些没关？去 GitHub 查一下"
    tool_choices[request] = ("github.list_issues", {"assigned_to_me": True})
    calls = []
    def github(url, headers):
        calls.append(url)
        assert headers["Authorization"] == "Bearer dummy"
        if url.endswith("/user"):
            return b'{"login":"demo","id":52}'
        assert "assignee%3A%40me" in url
        return b'{"total_count":0,"incomplete_results":false,"items":[]}'
    monkeypatch.setattr(connections, "_get", github)
    worker = CodingWorker(state, "light", lambda: None, pool="light")
    with TestClient(create_app(state), base_url="http://127.0.0.1") as client:
        def submit():
            assert client.post("/api/v1/tasks/dispatch", json={"request":request}).status_code == 201
            return worker.run_once()
        first = submit()
        assert first.status == "paused" and first.result is None and not calls
        receipt = client.post(f"/api/v1/tasks/{first.task_id}/connection/authorize", json={
            "account":"", "secret":"dummy", "pause_version":first.pause_version,
        })
        assert receipt.status_code == 200 and receipt.json()["result"]["issues"] == [] and len(calls) == 2
        again = submit()
        assert again.status == "completed" and again.result["tool"] == "github.list_issues" and len(calls) == 4
