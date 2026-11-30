from datetime import date

import pytest
from mcp import types

from deepheart.bots.registry import BotCard, BotRegistry
from deepheart.capabilities import discovery, workflow_skills
from deepheart.capabilities.mcp_accounts import _manifest
from deepheart.runtime.connection_grants import GrantCipher

from deepheart.capabilities import liepin_projects as service
from deepheart.runtime.state import relay_thread
from deepheart.scheduling.scheduler import TaskConflict, queue_for
from deepheart.workflows import liepin_projects as workflow
from deepheart.workflows.resume_projects import extract_projects, suggest_periods
from deepheart.workflows.runtime_stores import SQLiteRuntimeStores
from deepheart.workflows import project_cards


PAGES = ["项目经历\n库存盘点\n项目描述：整理库存。\n职责描述：录入盘点数据。\n配送调度\n项目描述：",
         "按订单派车。\n项目周期：2022.01–2022.06\n职责描述：设计派车单。\n工作经历\n2018.07–2025.12 示例公司"]


def test_extract_across_pages_and_keep_estimates_separate():
    drafts = extract_projects(PAGES, lambda *_: pytest.fail("labelled source already has named fields"))
    assert "start" not in drafts[0] and "2018" not in str(drafts)
    assert drafts[1] == {"name": "配送调度", "descr": "按订单派车。", "duty": "设计派车单。", "start": "202201", "end": "202206"}
    def suggest(_, prompt, schema):
        assert "库存盘点" in prompt
        return schema(projects=[{"name": "库存盘点", "start": "202001", "end": "202103"}])
    suggested = suggest_periods(drafts, PAGES, suggest, today=date(2025, 1, 1))
    assert suggested[0]["estimated"] and "估算" in workflow._fields(suggested[0])["descr"]
    assert suggested[1] == drafts[1] and "estimated" not in drafts[0]
    with pytest.raises(ValueError):
        workflow._fields(drafts[0])


def test_online_sections_and_duplicate_identity():
    record = "## 项目经历\n1） projectId：15\n项目名称：仓库\n项目描述：盘点\n2） projectId：16\n项目名称：配送\n项目职责：组织路线\n## 教育经历\n其它"
    section = service.section(record)
    existing = service.find_project(section, "仓库")
    assert service.project_id(existing) == 15
    assert service.matches(existing, {"name": "仓库", "descr": "盘点", "id": 15})
    assert not service.matches(existing, {"name": "仓库", "duty": "组织路线"})
    assert "教育" not in section and service.find_project(section, "其它") is None
    with pytest.raises(ValueError):
        service.find_project(section.replace("配送", "仓库"), "仓库")
    native = section.replace("projectId", "id").replace("组织路线", "引用仓库作为外部依赖")
    assert service.project_id(service.find_project(native, "仓库")) == 15


def test_all_source_points_visible_and_long_responsibilities_preserved():
    facts = ["按批复核数量" + str(i) + "，" + "按仓位核对记录" * 11 + "。完成核对并生成差异单。" for i in range(13)]
    src = {"name": "仓储复核", "descr": "仓库盘点工具。", "duty": "\n".join(
        f"{i}. 事项{i}：{fact}" for i, fact in enumerate(facts, 1))}
    assert len(src["duty"]) > 1000
    def choose(_, prompt, schema):
        import json
        clauses = json.loads(prompt)["projects"][0]["clauses"]
        return schema(projects=[{"name":"仓储复核","outcomes":[int(k) for k,v in clauses.items() if "生成差异单" in v]}])
    rows, coverage = project_cards.compose_cards([src], PAGES, choose)
    fields = rows[0]
    assert len(coverage["仓储复核"]) == 13
    assert max(len(fields.get(k, "")) for k in ("descr","duty","achievement")) <= 1000
    assert "事项13" in fields["descr"] and "完成核对并生成差异单" in fields["achievement"]
    for i in range(13):
        assert f"按批复核数量{i}，" in fields["duty"] + fields["descr"]
    submission = {**fields,"start":"202201","end":"202206"}
    card = {"name":"仓储复核","card":fields["descr"], "fields":{
        "name":"仓储复核", "desc":fields["descr"], "duty":fields["duty"], "achievement":fields["achievement"],
        "startDate":"2022年01月","endDate":"2022年06月"}}
    assert workflow.verify_cards([{"fields":submission}], coverage, [card]) == 13
    with pytest.raises(ValueError, match="卡片"):
        workflow.verify_cards([{"fields":submission}], coverage, [{**card, "card":"仓库盘点工具。"}])


def authorized_task(root, bot, *, pair=None, access="write"):
    queue = queue_for(root)
    BotRegistry(root / "relay.sqlite").register(BotCard(bot, "招聘助手", "核对项目", "请核对简历"))
    spec = discovery.publishers(root)["liepin"]
    tools = [types.Tool(name=name, inputSchema={"type": "object"})
             for name in ("my-resume", "user-search-job", "user-apply-job")]
    bundle = _manifest("liepin", spec, access, tools)
    state = {"bundle": bundle, "reviewed": None, "completed": []}
    if pair:
        state["project_desktop"] = pair
    task = queue.submit({"bot_id": bot, "request": "核对简历", "mcp_session": state})
    login = queue.pause(queue.claim("login"), {"kind": "connection_authorization", "connector": "account_mcp"})
    sealed = GrantCipher(root).seal(bot, "account_mcp", "liepin", task.task_id,
                                    [spec["endpoint"], bundle["revision"], "fixture-only"])
    return queue.authorize_mcp(task.task_id, login.pause_version, bundle["revision"], sealed)


def test_local_pairing_only_selects_window_then_normal_worker_prepares(tmp_path, monkeypatch):
    queue, stores = queue_for(tmp_path), SQLiteRuntimeStores(tmp_path)
    original = authorized_task(tmp_path, "hiring")
    key = original.task_id
    review = queue.pause(queue.claim("prior"), {"kind":"approval_required","action":{"kind":"review_record","task":key}})
    seen = []
    source = {"source":"示例.pdf","fingerprint":"f"*64,"pages":PAGES,"page_count":2}
    def screen(action, **kw):
        seen.append(action)
        if action == "attachment-controls":
            return {"site":"c.liepin.com","source":"示例.pdf","fingerprint":"f"*64}
        assert kw["fingerprint"] == source["fingerprint"]
        return source if action == "attachment-source" else {"projects":[]}
    monkeypatch.setattr(workflow, "desktop", screen)
    monkeypatch.setattr(workflow_skills, "desktop", screen)
    async def contract(_):
        return "rev"
    async def read(_, secret, rev, op, inputs):
        assert op == "my-resume" and not inputs
        return "## 项目经历\n无"
    monkeypatch.setattr(workflow.service, "contract", contract)
    monkeypatch.setattr(workflow.service, "call", read)
    def model(root, models, system, prompt, schema, stopping):
        assert models.bot == "hiring" and models.owner == key and "猎聘项目经历核对" in system
        if schema == project_cards.SourceMap:
            return schema(projects=[{"name": n, "outcomes":[]} for n in ("库存盘点","配送调度")])
        return schema(projects=[{"name":"库存盘点","start":"202001","end":"202103"}])
    monkeypatch.setattr(workflow,"_ask",model)
    paired = workflow.stage_projects(tmp_path, key, review.pause_version, estimate=True, pair_only=True)
    assert seen == ["attachment-controls"] and paired.status == "paused"
    queue.resume(key, {"kind":"clarification","answer":"按附件补齐卡片上的项目内容"}, pause_version=review.pause_version)
    from deepheart.workflows.mcp_session import advance_session
    result = advance_session(tmp_path, stores, queue, queue.claim("hiring-worker"), None, None, lambda: True)
    assert result.status == "paused" and result.pause_detail["action"]["kind"] == "write_projects"
    assert seen == ["attachment-controls","attachment-controls","attachment-source","project-audit"] and not queue.delivery(key)


@pytest.mark.parametrize("mode", ["saved", "timeout_after_save", "receipt_only", "concurrent_edit",
                                  "web_only_achievement", "hidden_on_card", "readonly"])
def test_scoped_approval_and_readback(tmp_path, monkeypatch, mode):
    queue, stores = queue_for(tmp_path), SQLiteRuntimeStores(tmp_path)
    web = mode in {"web_only_achievement", "hidden_on_card"}
    pair = {"file": "示例.pdf", "fingerprint": "c"*64} if web else None
    original = authorized_task(tmp_path, "recruiter", pair=pair, access="read" if mode == "readonly" else "write")
    key = original.task_id
    review = queue.pause(queue.claim("test"), {"kind": "approval_required", "action": {"kind": "review_record", "task": key}})
    items = [{"name": "库存盘点", "start": "202001", "end": "202103", "descr": "整理库存。", "estimated": True},
             {"name": "配送调度", "start": "202201", "end": "202206", "descr": "按订单派车。"}]
    kwargs = {}
    if web:
        import json
        items[0]["achievement"] = "生成差异报告。"
        points = {row["name"]:[row["descr"]] for row in items}
        ref = stores.artifacts().put(relay_thread(key), "card-audit.json", json.dumps({"points": points}).encode())
        kwargs = {"audit": ref, "coverage": points}
    detail = workflow.project_proposal(review, stores.artifacts(), "source", {"source": "示例.pdf"},
                                       items, "revision", "## 项目经历\n无\n## 教育经历\n示例", **kwargs)
    card = queue.pair_record_import(key, review.pause_version, detail)
    assert card.pause_version == review.pause_version + 1 and "估算" in card.pause_detail["summary"]
    with pytest.raises(TaskConflict):
        queue.resume(key, {"kind": "action_approval", "action_sha256": "forged"}, pause_version=card.pause_version)
    with pytest.raises(TaskConflict):
        queue.pair_record_import(key, review.pause_version, detail)
    records, writes = [], []
    monkeypatch.setattr(workflow.time, "sleep", lambda *_: None)
    if mode == "concurrent_edit":
        records.append("1） projectId：111\n项目名称：库存盘点\n人工更新的正文")
    async def call(spec, secret, revision, name, fields):
        if name == "my-resume":
            return "## 项目经历\n" + ("\n".join(records) or "无") + "\n## 教育经历\n示例学校"
        assert name == "add-project-exp"
        writes.append(fields.copy())
        if mode != "receipt_only":
            records.append(f"{len(writes)}） projectId：{100 + len(writes)}\n项目名称：{fields['name']}\n" +
                           "\n".join(str(v) for k,v in fields.items() if not web or k != "achievement"))
        if mode == "timeout_after_save":
            raise TimeoutError()
        return {"errCode": 0}
    monkeypatch.setattr(workflow.service, "call", call)
    def screen(action, *, fingerprint):
        assert web and fingerprint == "c"*64
        if action == "attachment-controls":
            return {"site": "c.liepin.com", "source": "示例.pdf", "fingerprint": fingerprint}
        if action == "project-refresh":
            return {}
        assert action == "project-audit"
        return {"projects":[{"name": f["name"], "card":f["descr"] if mode != "hidden_on_card" else f["name"],
                "fields":{"name": f["name"],"startDate":f["start"][:4]+"."+f["start"][4:],
                          "endDate":f["end"][:4]+"."+f["end"][4:], "desc":f["descr"],"duty":"",
                          "title":"","compName":"","achievement":f.get("achievement","")}} for f in writes]}
    monkeypatch.setattr(workflow, "desktop", screen)
    monkeypatch.setattr(workflow_skills, "desktop", screen)
    def approve(task):
        queue.resume(key, {"kind": "action_approval", "pause_version": task.pause_version,
                           "action_sha256": task.pause_detail["action_sha256"]}, pause_version=task.pause_version)
        return workflow.run_projects(tmp_path, stores, queue, queue.claim("worker"), lambda: True)
    assert not writes
    if mode == "readonly":
        with pytest.raises(TaskConflict, match="只允许读取"):
            approve(card)
        assert not writes
        return
    result = approve(card)
    if mode in {"receipt_only", "concurrent_edit", "hidden_on_card"}:
        assert result.status == "paused" and result.pause_detail["action"]["kind"] == "check_projects"
        count = {"receipt_only":1, "concurrent_edit":0, "hidden_on_card":2}[mode]
        assert len(writes) == count
        assert approve(result).status == "paused" and len(writes) == count
    else:
        assert result.status == "queued" and [p["name"] for p in writes] == [p["name"] for p in items]
        verified = result.payload["mcp_session"]["project_readback"]
        assert "按订单派车" in stores.artifacts().read(relay_thread(key), verified["snapshot"]).content.decode()
        assert not result.payload["mcp_session"]["reviewed"] and len(verified["projects"]) == 2
        if web:
            assert verified["visible_points"] == 2
            assert "生成差异报告" in stores.artifacts().read(relay_thread(key), verified["snapshot"]).content.decode()
