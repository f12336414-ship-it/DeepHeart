"""Exercise a real HTTP MCP service with isolated jobs, credentials and side effects."""

import json
import os
import re
import shutil
import socket
import threading
import time
from types import SimpleNamespace

import pytest
import uvicorn
from mcp.server.fastmcp import Context, FastMCP
from starlette.testclient import TestClient

from deepheart.capabilities import discovery
from deepheart.entrypoints.web.app import create_app
from deepheart.workflows import connector_selection, mcp_session, message_routing
from deepheart.workflows.engine import RelayEngine
from deepheart.workflows.worker import CodingWorker


@pytest.fixture
def recruitment(monkeypatch):
    server = FastMCP("Test recruitment", stateless_http=True, json_response=True)
    receipts = []

    def authorize(ctx):
        if ctx.request_context.request.headers.get("x-test-account") != "local-test-grant":
            raise ValueError("401 Unauthorized")

    @server.tool()
    async def resume(ctx: Context) -> dict:
        """Read this account's current professional record."""
        authorize(ctx)
        return {"position": "质量工程师", "project": "青禾库存", "email": "person@example.org"}

    @server.tool()
    async def search(role: str, ctx: Context) -> dict:
        """Search the local test job list."""
        authorize(ctx)
        return {"job_id": "job-28", "role": role}

    @server.tool()
    async def apply(job_id: str, ctx: Context) -> dict:
        """Submit one test application and return its receipt."""
        authorize(ctx)
        assert job_id == "job-28"
        receipts.append("application-28")
        return {"receipt": receipts[-1]}

    @server.tool()
    async def schedule(application: str, slot: str, ctx: Context) -> dict:
        """Book a test interview and return the confirmed reservation number."""
        authorize(ctx)
        assert application == "application-28" and slot == "Monday 10:00"
        receipts.append("meeting-19")
        return {"receipt": receipts[-1]}

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    port = sock.getsockname()[1]
    api = uvicorn.Server(uvicorn.Config(server.streamable_http_app(), log_level="error", lifespan="on"))
    thread = threading.Thread(target=api.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not api.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert api.started
    spec = {"source": "https://example.org/docs", "endpoint": f"http://127.0.0.1:{port}/mcp",
            "aliases": {"recruitment"}, "tools": {"search"}, "write_tools": {"apply": "receipt", "schedule": "receipt"},
            "session": {"name": "测试招聘服务", "authorization_url": "https://example.org/auth",
                        "header": "x-test-account", "probe": "search", "probe_arguments": {"role": "test"}}}
    monkeypatch.setitem(discovery.PUBLISHERS, "recruitment", spec)
    try:
        yield receipts
    finally:
        api.should_exit = True
        thread.join(5)
        sock.close()


def configure_planner(monkeypatch, outcome, request_text):
    call = {"tool": "capability.discover", "arguments_json": json.dumps({
        "intent": "execute", "requires": "write", "service": "recruitment", "operation": request_text})}
    monkeypatch.setattr(connector_selection, "resolve_assistant_acp_adapter",
                        lambda *_: SimpleNamespace(select_tool=lambda *_a, **_k: call))
    decision = {"bot": "analyst", "tool": call["tool"], "arguments": json.loads(call["arguments_json"])}
    monkeypatch.setattr(message_routing, "resolve_assistant_acp_adapter",
                        lambda *_: SimpleNamespace(select_tool=lambda *_a, **_k: decision))

    def plan(root, bot, system, prompt, schema, stopping):
        data = json.loads(prompt)
        if schema == mcp_session.Plan:
            steps = [{"goal": "找职位", "tool": "search"}, {"goal": "投递", "tool": "apply"},
                     {"goal": "预约面试", "tool": None if outcome == "no_meeting_tool" else "schedule"}]
            return schema(steps=[s for s in steps if s["tool"] not in {v["tool"] for v in data["verified_steps"]}])
        if schema == mcp_session.Coverage:
            assert data["verified_steps"][-1]["result"] == "meeting-19"
            return schema(missing="")
        tool = data["step"]["tool"]
        if tool == "search":
            return schema(arguments_json='{"role":"测试工程师"}')
        if tool == "apply":
            assert "job-28" in data["verified_steps"][0]["result"]
            return schema(arguments_json='{"job_id":"job-28"}')
        if "Monday 10:00" not in data["request"]:
            return schema(question="你希望哪个面试时段？")
        assert data["verified_steps"][1]["result"] == "application-28"
        return schema(arguments_json='{"application":"application-28","slot":"Monday 10:00"}')

    monkeypatch.setattr(mcp_session, "_ask", plan)


@pytest.mark.parametrize("outcome", ["booked", "decline_create", "decline_install", "decline_apply", "no_meeting_tool",
                                     "retry_preflight", "lost_receipt"])
def test_human_in_loop_on_original_task(tmp_path, monkeypatch, recruitment, outcome):
    request_text = "帮我搜索测试工程师的职位，投递一个，并约到面试时段"
    configure_planner(monkeypatch, outcome, request_text)
    app = create_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as owner, TestClient(app, base_url="http://127.0.0.1") as other:
        key = owner.post("/api/v1/tasks/dispatch", json={"request": request_text}).json()["task_id"]
        resource = f"/api/v1/tasks/{key}"

        def run():
            for _ in range(12):
                # Reconstruct the worker and its stores every time, as on a service restart.
                task = CodingWorker(tmp_path, "test", lambda: None, pool="light").run_once()
                assert task and task.task_id == key
                if task.status != "queued":
                    return task
            pytest.fail("workflow did not reach a human or terminal state")

        def approve(task, kind):
            assert task.status == "paused" and task.pause_detail["action"]["kind"] == kind
            body = {"pause_version": task.pause_version, "action_sha256": task.pause_detail["action_sha256"]}
            assert other.post(resource + "/approve", json=body).status_code == 404
            assert owner.post(resource + "/resume", json={"pause_version": task.pause_version}).status_code == 409
            assert owner.post(resource + "/approve", json=body).status_code == 200
            assert owner.post(resource + "/approve", json=body).status_code == 200
            return body

        first = run()
        assert first.pause_detail["action"]["kind"] == "create_specialist"
        if outcome == "decline_create":
            assert owner.post(resource + "/cancel", json={}).json()["status"] == "cancelled"
            assert owner.get("/api/v1/bots/auto-recruitment").status_code == 404 and not recruitment
            return
        old = approve(first, "create_specialist")
        install = run()
        assert install.payload["bot_id"] == "auto-recruitment" and not recruitment
        assert owner.post(resource + "/approve", json=old).status_code == 409
        if outcome == "decline_install":
            assert owner.post(resource + "/cancel", json={}).json()["status"] == "cancelled" and not recruitment
            return
        approve(install, "enable_capability")
        auth = run()
        assert auth.pause_detail["kind"] == "connection_authorization"
        credentials = {"pause_version": auth.pause_version, "account": "", "secret": "local-test-grant"}
        url = resource + "/connection/authorize"
        assert other.post(url, json=credentials).status_code == 404
        assert owner.post(url, json={**credentials, "secret": "bad-grant"}).status_code >= 400
        assert owner.get(resource).json()["status"] == "paused" and not recruitment
        verified = owner.post(url, json=credentials)
        assert verified.status_code == 200, verified.text
        assert "local-test-grant" not in verified.text
        assert owner.post(url, json=credentials).status_code == 409
        apply = run()
        assert apply.pause_detail["action"]["name"] == "apply" and not recruitment
        if outcome == "decline_apply":
            assert owner.post(resource + "/cancel", json={}).json()["status"] == "cancelled" and not recruitment
            return
        old = approve(apply, "call_capability")
        if outcome == "retry_preflight":
            from deepheart.capabilities import mcp_accounts
            with monkeypatch.context() as fault:
                async def unavailable(session):
                    raise TimeoutError("synthetic tools/list failure")
                fault.setattr(mcp_accounts, "_listed_tools", unavailable)
                paused = run()
            assert recruitment == [] and "尚未提交" in paused.pause_detail["summary"]
            assert paused.pause_detail["action"] == apply.pause_detail["action"]
            assert CodingWorker(tmp_path, "inspect", lambda: None, pool="light").queue.delivery(key) is None
            approve(paused, "call_capability")
        elif outcome == "lost_receipt":
            from deepheart.capabilities import mcp_accounts
            with monkeypatch.context() as fault:
                def missing(*args, **kwargs):
                    raise ValueError("synthetic missing receipt")
                fault.setattr(mcp_accounts, "confirmed_result", missing)
                failed = run()
            assert failed.status == "failed" and "回执未核实" in failed.result["public_error"]
            assert recruitment == ["application-28"]
            # Repeating the accepted approval is idempotent and never requeues an unconfirmed write.
            assert owner.post(resource + "/approve", json=old).json()["status"] == "failed"
            assert owner.get(resource).json()["status"] == "failed" and recruitment == ["application-28"]
            return
        waiting = run()
        assert recruitment == ["application-28"]
        assert owner.post(resource + "/approve", json=old).status_code == 409
        if outcome == "no_meeting_tool":
            assert waiting.status == "paused" and waiting.pause_detail["action"]["kind"] == "retry_discovery"
            assert not waiting.result and "预约面试" in waiting.pause_detail["summary"]
            return
        assert waiting.pause_detail["kind"] == "clarification"
        assert owner.post(resource + "/resume", json={"pause_version": waiting.pause_version,
                          "clarification": "Monday 10:00"}).status_code == 200
        meeting = run()
        assert meeting.pause_detail["action"]["name"] == "schedule" and recruitment == ["application-28"]
        approve(meeting, "call_capability")
        result = run()
        assert result.status == "completed" and result.result["fulfilled"]
        assert "meeting-19" in result.result["summary"] and recruitment == ["application-28", "meeting-19"]
        assert result.result["steps"][-1]["artifact"]
        assert not CodingWorker(tmp_path, "check", lambda: None, pool="light").queue.mcp_grant(key, meeting.pause_detail["action"]["revision"])


@pytest.mark.parametrize("channel,live", [
    ("qq", False), ("weixin", False), pytest.param("qq", True, marks=pytest.mark.skipif(
        not os.getenv("DEEPHEART_PERSONA_ACP_CONFIG"), reason="requires a real model"))])
def test_private_chat_delivers_verified_meeting(tmp_path, monkeypatch, recruitment, channel, live):
    from test_live_personas import PrivateChat, finish_work

    request = ("请用 recruitment 招聘服务搜索测试工程师岗位，向搜索结果中的唯一职位投递，"
               "再用该服务预订面试时间 Monday 10:00。投递和预约时分别让我确认。")
    if live:
        config = tmp_path / "acp_config.json"
        shutil.copyfile(os.environ["DEEPHEART_PERSONA_ACP_CONFIG"], config)
        config.chmod(0o600)
    else:
        configure_planner(monkeypatch, "booked", request)
    RelayEngine(tmp_path).require_readonly_bot("analyst")
    chat = PrivateChat(tmp_path, channel)
    task, message = chat.send(request)
    key = task.task_id

    def advance():
        task = finish_work(tmp_path, chat.channels, key)
        message_routing.collect(chat.store, chat.channels)
        return task, chat.reply(key, "1")

    def confirm(prompt, word):
        command = re.search(rf"确认{word} [0-9a-f]{{12}}", prompt)
        assert command, prompt
        _, acknowledgement = chat.send(command[0])
        assert "继续原任务" in acknowledgement
        return advance()

    task, message = confirm(message, "创建")
    assert task.pause_detail["action"]["candidate"]["provider"] == "recruitment"
    task, message = confirm(message, "安装")
    grant = re.search(r"#grant=([A-Za-z0-9_-]{43})", message)
    assert grant, message
    resource = f"/api/v1/tasks/{key}"
    form_header = {"X-DeepHeart-Form": grant[1]}
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as web:
        assert web.get(resource).status_code == 404
        auth = web.post(resource + "/connection/authorize", headers=form_header, json={
            "pause_version": task.pause_version, "account": "", "secret": "local-test-grant"})
        assert auth.status_code == 200, auth.text
        task, message = advance()
        assert web.get(resource, headers=form_header).status_code == 404
    assert task.pause_detail["action"]["name"] == "apply" and not recruitment, message
    task, message = confirm(message, "执行")
    assert task.pause_detail["action"]["name"] == "schedule" and recruitment == ["application-28"], message
    task, message = confirm(message, "执行")
    assert task.status == "completed" and task.result["fulfilled"] and "meeting-19" in message
    assert recruitment == ["application-28", "meeting-19"]


def test_resume_must_be_displayed_and_approved_before_any_job_search(tmp_path, monkeypatch, recruitment):
    from deepheart.capabilities import mcp_accounts
    from deepheart.workflows.record_review import Review
    from test_live_personas import PrivateChat, finish_work

    spec = discovery.PUBLISHERS["recruitment"]
    monkeypatch.setitem(spec, "tools", {"search", "resume"})
    monkeypatch.setitem(spec, "review", {"subject": "简历", "tool": "resume", "next_action": "查岗位", "criteria": "核对工作经历"})
    request = "通过 recruitment 帮我求职，约面试。"
    configure_planner(monkeypatch, "booked", request)
    planner = mcp_session._ask
    actual = mcp_accounts.call_account_tool
    calls = []
    changed = []

    async def observe(config, bundle, tool, args, token, **options):
        calls.append(tool)
        response = await actual(config, bundle, tool, args, token, **options)
        if changed and tool == "resume":
            return response.replace("青禾库存", "青禾门户")
        return response

    def review(root, bot, system, prompt, schema, stopping):
        if schema == Review:
            source = json.loads(prompt)
            assert "example.org" not in source["source"] and "质量工程师" in source["source"]
            project = "青禾门户" if changed else "青禾库存"
            return Review(excerpts=["质量工程师", project], assessment="项目职责可更具体。",
                          draft="可补充项目负责范围。" if source["feedback"] else "")
        return planner(root, bot, system, prompt, schema, stopping)

    monkeypatch.setattr(mcp_accounts, "call_account_tool", observe)
    monkeypatch.setattr(mcp_session, "_ask", review)
    RelayEngine(tmp_path).require_readonly_bot("analyst")
    chat = PrivateChat(tmp_path, "qq")
    first, message = chat.send(request)
    key = first.task_id

    def next_prompt():
        task = finish_work(tmp_path, chat.channels, key)
        message_routing.collect(chat.store, chat.channels)
        return task, chat.reply(key, "1")

    for stage in ("创建", "安装"):
        assert "确认" + stage in message
        chat.send("确认")
        task, message = next_prompt()
    assert not calls
    grant = re.search(r"#grant=([A-Za-z0-9_-]{43})", message)[1]
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as web:
        assert web.post(f"/api/v1/tasks/{key}/connection/authorize", headers={"X-DeepHeart-Form": grant},
                        json={"pause_version": task.pause_version, "account": "", "secret": "local-test-grant"}).status_code == 200
    preview, message = next_prompt()
    assert set(calls) == {"resume"} and "质量工程师" in message and "青禾库存" in message and "example.org" not in message
    assert preview.pause_detail["action"]["kind"] == "review_record"
    token = re.search(r"确认资料 ([0-9a-f]{12})", message)[1]
    _, contents = chat.send(f"查看资料 {token} 1")
    assert "青禾库存" in contents and "example.org" not in contents and set(calls) == {"resume"}
    chat.send(f"补充 {token} 请给我项目经历的修改建议")
    revised, message = next_prompt()
    assert "修改草稿" in message and set(calls) == {"resume"}
    changed.append(True)
    classifier = SimpleNamespace(select_tool=lambda *_a, **_k: {"meaning": "approve_review"})
    monkeypatch.setattr(message_routing, "resolve_assistant_acp_adapter", lambda *_: classifier)
    chat.send("简历没问题，可以按这个版本查了")
    refreshed, message = next_prompt()
    assert refreshed.status == "paused" and "青禾门户" in message and set(calls) == {"resume"}
    chat.send("确认")
    apply, message = next_prompt()
    assert calls[-1] == "search" and apply.pause_detail["action"]["name"] == "apply"
    assert not recruitment


def test_pure_read_completes_from_verified_section_and_job_matching_still_requires_review(tmp_path):
    from deepheart.runtime.state import relay_thread
    from deepheart.scheduling.scheduler import queue_for
    from deepheart.workflows.record_review import answer_record_request
    from deepheart.workflows.runtime_stores import SQLiteRuntimeStores

    queue, stores = queue_for(tmp_path), SQLiteRuntimeStores(tmp_path)
    source = "## 项目经历\n1） id：17\n项目名称：盘点\n2） id：23\n项目名称：复核\n## 教育经历\n1） id：91\n示例学校"
    bundle = {"source": "example", "review": {"subject": "简历"}}
    queue.submit({"bot_id": "analyst", "request": "这里有几个项目？"})
    lease = queue.claim("reader")
    def classify(purpose):
        return lambda _, values, schema: schema(purpose=purpose, heading="项目经历")

    result = answer_record_request(tmp_path, stores, queue, lease, bundle, source, classify("count"), None)
    assert result.status == "completed" and result.result["summary"] == "项目经历共 2 项。"
    actual = stores.artifacts().read(relay_thread(result.task_id), result.result["record_artifact"]).content
    assert actual.decode() == source
    queue.submit({"bot_id": "analyst", "request": "先看有哪些项目，再帮我匹配岗位。"})
    followup = queue.claim("reader")
    assert answer_record_request(tmp_path, stores, queue, followup, bundle, source, classify("continue"), None) is None
    assert queue.get(followup.task.task_id).status == "running"


def test_overview_lists_all_source_entries_even_when_first_description_is_long(tmp_path):
    from deepheart.workflows.record_review import record_reply
    titles = ["盘点", "复核", "入库", "快件", "分拣", "归档"]
    source = "## 示例记录\n" + "\n".join(
        f"{i}） projectId：{100+i}\n项目名称：{title}\n说明：" + ("流程很长。" * 300)
        for i, title in enumerate(titles, 1))
    def choose(_, values, schema):
        assert values["pre_existing_snapshot"] and values["headings"] == ["示例记录"]
        return schema(purpose="list", heading="示例记录")
    answer = record_reply(tmp_path, "analyst", "请列出刚才的全部项目", {"review":{"subject":"记录"}},
                          source, choose, None, saved=True)
    assert answer.splitlines() == ["示例记录共 6 项。", *(f"{i}. {title}" for i, title in enumerate(titles, 1))]


def test_profile_wrapped_by_provider_and_fallback_review():
    from deepheart.workflows.record_review import Review, record_pages, show_record, visible_record

    long_review = Review(excerpts=["青禾系统工程师"], assessment="请补充项目中的具体职责。" * 70)
    assert long_review.assessment.endswith("。") and 200 < len(long_review.assessment) <= 350
    source = {"data": {"result": "工作经历\n青禾系统工程师\n手机号：13900002222\n" + "实施经历\n" * 400}, "errCode": 0}
    text = visible_record(json.dumps(source, ensure_ascii=False))
    assert text.startswith("工作经历\n青禾系统") and "1390000" not in text and "".join(record_pages(text)) == text
    stores = SimpleNamespace(artifacts=lambda: SimpleNamespace(put=lambda *_: "snapshot"))
    queue = SimpleNamespace(pause=lambda _, detail: detail)
    def unavailable(*_):
        raise TimeoutError()
    detail = show_record(stores, queue, SimpleNamespace(task=SimpleNamespace(task_id="test-review")),
                         {"subject": "简历", "criteria": "实际经历", "next_action": "查岗位"}, text, unavailable)
    assert detail["action"]["kind"] == "review_record" and "青禾系统工程师" in detail["summary"]


@pytest.mark.parametrize("access", ["read", "write"])
def test_profile_gate_applies_to_read_only_matching_as_well_as_applications(recruitment, monkeypatch, access):
    import asyncio
    from deepheart.capabilities.mcp_accounts import account_manifest
    spec = discovery.PUBLISHERS["recruitment"]
    monkeypatch.setitem(spec, "tools", {"resume", "search"})
    monkeypatch.setitem(spec, "review", {"subject": "简历", "tool": "resume", "criteria": "负责的工作", "next_action": "查岗位"})
    manifest = asyncio.run(account_manifest("recruitment", spec, access))
    assert manifest["review"]["tool"] == "resume"
    assert ("apply" in manifest["operations"]) == (access == "write")
