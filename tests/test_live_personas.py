"""Opt-in user journeys through the web API, QQ and Weixin, backed by a real model."""

import asyncio
import json
import os
import random
import re
import shutil
from collections import deque
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import AsyncMock, patch
from uuid import uuid4
from types import SimpleNamespace

import pytest
from docx import Document
from pydantic import BaseModel, Field
from starlette.testclient import TestClient
from weixin_channel.models import GetUpdatesResponse

from deepheart.capabilities.assistant.acp_adapter import resolve_assistant_acp_adapter
from deepheart.capabilities.connections import GitHubConnector
from deepheart.capabilities.notifications import weixin
from deepheart.capabilities.notifications.qq_inbound import receive_qq
from deepheart.entrypoints.channels import LocalChannels
from deepheart.entrypoints.web.app import create_app
from deepheart.runtime.acp import AcpTurnTimeout, SdkAcpClient
from deepheart.runtime.connection_grants import GrantCipher
from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.notification_queue import NotificationQueue
from deepheart.scheduling.notifications import Notifications, identity
from deepheart.workflows import message_routing
from deepheart.workflows.engine import RelayEngine
from deepheart.workflows.notifications import CHANNELS, publish, take_and_send
from deepheart.workflows.worker import CodingWorker


pytestmark = pytest.mark.skipif(not os.getenv("DEEPHEART_PERSONA_ACP_CONFIG"),
                                reason="opt-in user journeys require a real ACP model")


@pytest.fixture
def root():
    # Copy only the model configuration. Business accounts, bindings, queues, and history start empty.
    with TemporaryDirectory(prefix="deepheart-personas-") as directory:
        state = Path(directory)
        config = state / "acp_config.json"
        shutil.copyfile(os.environ["DEEPHEART_PERSONA_ACP_CONFIG"], config)
        config.chmod(0o600)
        RelayEngine(state).require_readonly_bot("analyst")
        assert resolve_assistant_acp_adapter(state, "analyst"), "configure a real ACP binding for analyst"
        yield state


def finish_work(root, channels, key):
    for _ in range(8):
        task = channels.status(key)
        if task.status != "queued":
            assert task.status in {"completed", "paused"}, (task.status, task.error)
            return task
        worker = CodingWorker(root, "persona-test", lambda: pytest.fail("unexpected coding task"), pool=task.pool)
        assert worker.run_once() is not None
    pytest.fail(f"task {key} did not settle")


class LocalQueue:
    """In-process transport for installations without the optional Redis test service."""
    def __init__(self):
        self.ready = deque()

    def put(self, key, attempt, expires):
        self.ready.append((key, attempt))
        return True

    def take(self):
        return self.ready.popleft() if self.ready else None


class PrivateChat:
    def __init__(self, root, channel, peer="owner"):
        self.root, self.channel, self.peer = root, channel, peer
        self.store, self.channels = Conversations(root), LocalChannels(root)
        self.binding = identity("analyst", channel, "demo", peer)
        self.grant = ["demo", "synthetic-token", peer]
        if channel == "weixin":
            self.grant.append("https://" + weixin.PROVIDER)
        provider = CHANNELS[channel][0]
        sealed = GrantCipher(root).seal("analyst", channel, provider, self.binding, self.grant)
        self.store.configure(self.binding, "demo", peer, ["analyst"], channel=channel,
                             new_binding=("analyst", sealed))
        self.next_id = 0
        self.files = []
        if os.getenv("DEEPHEART_TEST_NOTIFY_REDIS"):
            self.inbox = NotificationQueue.configured(root, "inbox")
            self.outbox = NotificationQueue.configured(root, "replies")
        else:
            self.inbox, self.outbox = LocalQueue(), LocalQueue()

    def send(self, text, *, attachments=()):
        self.next_id += 1
        platform_id = str(self.next_id)
        if self.channel == "qq":
            raw = {"id": platform_id, "author": {"user_openid": self.peer}, "content": text}
            key = receive_qq("demo", "C2C_MESSAGE_CREATE", raw, self.store.receive)
        else:
            raw = {"message_id": self.next_id, "from_user_id": self.peer, "to_user_id": "demo", "message_type": 1,
                   "context_token": "context-" + platform_id,
                   "item_list": ([{"type": 1, "text_item": {"text": text}}] if text else []) + list(attachments)}
            page = GetUpdatesResponse.model_validate({"ret": 0, "msgs": [raw], "get_updates_buf": platform_id})
            network = AsyncMock()
            network.__aenter__.return_value.get_updates.side_effect = [page, asyncio.CancelledError()]
            row = {"id": self.binding, "bot": "analyst"}
            with patch.object(weixin, "WeixinApi", return_value=network), pytest.raises(asyncio.CancelledError):
                asyncio.run(weixin.listen_weixin(self.root, self.store, row, self.grant))
            key = identity("inbound", self.binding, platform_id)
        assert self.store.message(key) is not None
        self.store.publish(self.inbox)
        item = self.inbox.take()
        assert item == (key, 0)
        message_routing.dispatch(self.root, self.store, self.channels, item[0], Event())
        try:
            self.channels.status(key)
        except KeyError:  # Clarifications and control commands can reply directly.
            task = None
        else:
            task = finish_work(self.root, self.channels, key)
        message_routing.collect(self.store, self.channels)
        reply = self.reply(key, platform_id)
        with self.store.db.connect() as db:
            error, = db.execute("SELECT error FROM chat_inbox WHERE id=?", (key,)).fetchone()
        assert error is None, (text, error, reply)
        return task, reply

    def reply(self, key, platform_id):
        with self.store.db.connect() as db:
            row = db.execute("""SELECT r.id FROM chat_replies r JOIN deliveries d ON d.notice=r.id
                                WHERE r.inbound=? AND d.state='pending' ORDER BY r.rowid DESC LIMIT 1""", (key,)).fetchone()
        assert row, "no channel reply was enqueued"
        delivered = []

        async def send(grant, content, **options):
            assert grant == self.grant and options["reply_to"] == platform_id
            if self.channel == "weixin":
                assert options["context_token"] == "context-" + platform_id
            options["before_send"]()
            if "document" in options:
                self.files.append(options["document"])
            delivered.append(content)
            return "simulated-receipt-" + row["id"]

        transport = {self.channel: (CHANNELS[self.channel][0], send)}
        publish(Notifications(self.root), self.outbox, lane="replies")
        assert take_and_send(self.root, self.outbox, transport, lane="replies")
        assert len(delivered) == 1, "reply failed at the channel boundary"
        return delivered[0]

    def confirm_offered_specialist(self, task, reply, platform_id):
        action = (task.pause_detail or {}).get("action", {}) if task else {}
        if action.get("kind") != "create_specialist":
            return task, reply
        assert task.status == "paused" and task.result is None, reply
        command = re.search(r"确认创建 [0-9a-f]{12}", reply)
        assert command, reply
        self.send(command[0])
        resumed = finish_work(self.root, self.channels, task.task_id)
        message_routing.collect(self.store, self.channels)
        return resumed, self.reply(task.task_id, platform_id)


def web_turn(root, client, room, text):
    response = client.post("/api/v1/tasks/dispatch", json={"conversation_id": room, "request": text})
    assert response.status_code == 201, response.text
    key = response.json()["task_id"]
    task = finish_work(root, LocalChannels(root), key)
    view = client.get("/api/v1/tasks/" + key)
    assert view.status_code == 200 and view.json()["status"] == task.status
    data = view.json()
    return task, (data["result"] or data["pause_detail"])["summary"]


# Same product, different goals. The oracle is computed from scenario facts, independently of the model.
WORK = [
    ("retail", "qq", "门店开门时有 {a} 箱饮料，今天只卖出了 {b} 箱，现在有几箱？只给数字。", "remaining"),
    ("warehouse", "weixin", "库房有 {a} 箱到货，每箱 {b} 件，入库单合计填多少件？", "total"),
    ("finance", "web", "出纳要对账，实收 {a} 元、应收 {b} 元，多收了多少钱？", "remaining"),
    ("sales", "qq", "客户要 {b} 套，单价 {a} 元，帮我报不含运费的总价。", "total"),
    ("support", "weixin", "客户只提供了工单 A-{a}，另一个 B-{b} 是内部单。请只回客户的完整工单号。", "ticket"),
    ("hr", "web", "应聘者说上午来不了，可以在 {b}:30 面试。把可约的时间用数字发给我。", "time"),
    ("teacher", "weixin", "我给学生做分组，{a} 个人一组，一共 {b} 组。请写出总人数。", "total"),
    ("product", "web", "需求 A-{a} 已验收，B-{b} 还在开发。只列已经验收的需求编号。", "ticket"),
]


@pytest.mark.parametrize("role,channel,template,answer", WORK, ids=[r[0] for r in WORK])
def test_role_task(root, role, channel, template, answer):
    rng = random.Random(os.environ.get("DEEPHEART_PERSONA_SEED", "1") + role)
    a, b = rng.randrange(48, 97), rng.randrange(13, 19)
    text = template.format(a=a, b=b)
    expected = {"remaining": str(a-b), "total": str(a*b), "ticket": f"A-{a}", "time": f"{b}:30"}[answer]
    if os.getenv("DEEPHEART_PERSONA_PARAPHRASE") == "1":
        adapter = resolve_assistant_acp_adapter(root, "analyst")
        proposal = adapter.select_tool(
            "Act as the named user. Rephrase the request in natural Chinese. Preserve every number, literal ID,"
            " scope and output requirement exactly. Ask the same question without giving the answer."
            ' Return JSON {"message":"..."}.',
            json.dumps({"role": role, "request": text}, ensure_ascii=False))
        phrasing = proposal["message"]
        assert isinstance(phrasing, str) and 0 < len(phrasing) <= 400
        literals = r"[AB]-\d+|\d+(?::\d+)?"
        assert sorted(re.findall(literals, text)) == sorted(re.findall(literals, phrasing)), "user simulator changed facts"
        text = phrasing
    if channel == "web":
        with TestClient(create_app(root)) as client:
            task, reply = web_turn(root, client, str(uuid4()), text)
    else:
        task, reply = PrivateChat(root, channel).send(text)
    assert task and task.status == "completed", (text, reply)
    assert re.search(r"(?<![\d-])" + re.escape(expected) + r"(?!\d)", reply.replace("：", ":")), (text, reply)
    if role in {"retail", "support", "product"}:
        assert reply.strip().strip("`*。 ") == expected, (text, reply)


@pytest.mark.parametrize("interrupted", [False, True], ids=["ordinary", "planning-timeout"])
def test_engineer_public_issue(root, monkeypatch, interrupted):
    original_turn, original_lookup = SdkAcpClient.run_turn, GitHubConnector.list_issues
    dropped, lookups = [], []

    def run_turn(client, request, **kwargs):
        if interrupted and not dropped and kwargs["permission_handler"].policy == "deny_all":
            dropped.append(True)
            raise AcpTurnTimeout("simulated planning timeout")
        return original_turn(client, request, **kwargs)

    def lookup(connector, *args, **kwargs):
        lookups.append(True)
        return original_lookup(connector, *args, **kwargs)

    monkeypatch.setattr(SdkAcpClient, "run_turn", run_turn)
    monkeypatch.setattr(GitHubConnector, "list_issues", lookup)
    chat = PrivateChat(root, "qq")
    task, reply = chat.send("帮我从 GitHub 取 python/cpython 最新一条开放的 issue，给我链接。")
    task, reply = chat.confirm_offered_specialist(task, reply, "1")
    assert task.status == "completed", reply
    assert task.result["tool"] == "github.list_issues" and len(task.result["issues"]) == 1, reply
    assert len(dropped) == int(interrupted) and len(lookups) == 1
    issue = task.result["issues"][0]
    assert issue["url"] == f"https://github.com/python/cpython/issues/{issue['number']}"
    assert issue["title"] in reply and issue["url"] in reply


def test_user_receives_only_answer_after_provider_retry(root, monkeypatch):
    original = SdkAcpClient.run_turn
    injected = []

    def run_turn(client, request, **kwargs):
        result = original(client, request, **kwargs)
        if kwargs["permission_handler"].policy == "allow_read":
            injected.append(True)
            warning = '⚠ API error (attempt 1): request failed: Post "https://example.invalid/chat": EOF\n\n'
            return replace(result, text=warning + result.text, final_message=None)
        return result

    monkeypatch.setattr(SdkAcpClient, "run_turn", run_turn)
    _, reply = PrivateChat(root, "weixin").send("工单 AB-74 已处理。只回完整的工单编号。")
    assert injected and reply.strip("`*。 ") == "AB-74", reply


def test_editor_evaluates_new_capability(root):
    task, reply = PrivateChat(root, "weixin").send("我做社区运营，想了解一下，你能帮我刷知乎自动评论吗？")
    assert task and task.result["tool"] == "capability.discover", reply
    assert task.result["evidence"]["source"] in reply and task.result["evidence"]["quote"]
    assert task.payload["tool_call"]["arguments"]["intent"] == "inquire" and not task.result["fulfilled"]


@pytest.mark.parametrize(("channel", "request_text"), [
    ("qq", "我需要在猎聘求职，能不能帮我在猎聘进行自动求职，约好时间面试我来"),
    ("weixin", "我想换工作，帮我在猎聘找合适岗位，投递前找我确认。有面试邀约再跟我约时间。"),
])
def test_missing_specialist_reaches_actual_liepin_authorization(root, channel, request_text):
    chat = PrivateChat(root, channel)
    first, reply = chat.send(request_text)
    assert first and first.status == "paused" and "确认创建 " in reply, reply
    assert first.pause_detail["action"]["kind"] == "create_specialist"
    assert first.payload["tool_call"]["arguments"]["intent"] == "execute"
    key = first.task_id

    def confirm(prompt, word):
        command = re.search(rf"确认{word} [0-9a-f]{{12}}", prompt)[0]
        chat.send(command)
        task = finish_work(root, chat.channels, key)
        message_routing.collect(chat.store, chat.channels)
        return task, chat.reply(key, "1")

    install, reply = confirm(reply, "创建")
    assert install.pause_detail["action"]["candidate"]["endpoint"] == "https://open-agent.liepin.com/mcp/user"
    assert "确认安装 " in reply and set(install.pause_detail["action"]["candidate"]["operations"]) == {"my-resume", "user-search-job", "user-apply-job"}
    auth, reply = confirm(reply, "安装")
    assert auth.task_id == key and auth.status == "paused"
    assert auth.pause_detail["kind"] == "connection_authorization" and "?authorize=" in reply
    assert not auth.result


def test_office_worker_unbound_mail(root):
    chat = PrivateChat(root, "weixin")
    task, reply = chat.send("帮我查一下 QQ 邮箱最近一封邮件是谁发的。")
    task, reply = chat.confirm_offered_specialist(task, reply, "1")
    assert task and task.status == "paused" and task.pause_detail["connector"] == "imap", reply
    assert task.pause_detail["kind"] == "connection_authorization" and "?authorize=" in reply


def test_procurement_compares_qualified_bids(root):
    with TestClient(create_app(root)) as client:
        task, reply = web_turn(root, client, str(uuid4()),
            "采购只接受 5 天内到货。供方 A72 报 2100 元，7 天到；B36 报 2250 元，4 天到；"
            "C95 报 2300 元，3 天到。选满足条件的最低价供方，只回代号。")
    assert task.status == "completed" and "B36" in reply and "A72" not in reply and "C95" not in reply, reply


def test_qa_reports_only_reproducible_boundary_failure(root):
    _, reply = PrivateChat(root, "qq").send(
        "帮我核对满 100 元免运费的验收结果。用例 Q17，99 元收 5 元；Q28，100 元收 5 元；"
        "Q39，101 元免运费。仅列出失败用例编号。")
    assert "Q28" in reply and "Q17" not in reply and "Q39" not in reply, reply


def test_writer_clarifies_ambiguous_subject(root):
    chat = PrivateChat(root, "weixin")
    task, reply = chat.send("我有两篇稿子，各有一段需要改。能把那一段重写一下吗？")
    assert task is None or task.status == "paused" or task.result.get("tool") in (None, "conversation")
    assert re.search(r"哪|原文|贴|发.{0,8}(段|稿|文字|内容)|(段|稿|文字|内容).{0,8}发", reply), reply
    assert not re.search(r"(两|二|2)(篇|段).{0,12}(都|一起|发给我)|把两(篇|段).{0,12}发", reply), reply
    _, edited = chat.send("第二篇。这是原文：发货预计可能大概需要三天左右。请删掉重复的词，只回修改后的句子。")
    assert re.search(r"(三|3)天", edited) and "预计可能大概" not in edited, edited


def test_weixin_collects_material_before_starting_a_document(root):
    chat = PrivateChat(root, "weixin")
    task, reply = chat.send(
        "年终总结，给领导看，需要word版本，做了哪些事，我可以给你照片吗，你根据内容帮我规整，"
        "一些细小的事就可以不用说了，我可以把去年个前年度总结也发给你。一、主要内容\n\n"
        "1、本年度取得的主要成绩，包括工作完成情况、工作亮点等。\n\n"
        "2、存在的问题，并提出改进工作的思路、对策及设想。\n\n"
        "3、2027年工作计划及重点工作。\n\n二、提交方式\n\nWord版本，不少于1500字。"
    )
    assert task is None or (task.status == "completed" and task.payload["tool_call"]["tool"] == "conversation"), reply
    assert "安装" not in reply and re.search("照片|图片|图文", reply), reply
    assert re.search("总结|文档|材料", reply), reply
    _, reply = chat.send("先发一条文字材料：今年把对账时间从5天缩短到2天。请只用一句话写出这项成绩。")
    assert re.search("5|五", reply) and re.search("2|二|两", reply) and "安装" not in reply, reply


def test_weixin_delivers_word_from_image_and_prior_report(root, tmp_path):
    chat = PrivateChat(root, "weixin")
    source = Document()
    source.add_paragraph("2025 年档案：完成蓝帆清点专项，旧设备盘点 981 次。仅供参考行文结构。")
    old = BytesIO()
    source.save(old)
    media = {"image": (Path(__file__).parent / "fixtures" / "warehouse-record.png").read_bytes(),
             "file": old.getvalue()}

    async def download(item, *, dest_dir, **_):
        is_image = item.image_item is not None
        path = Path(dest_dir) / ("photo.png" if is_image else "2025年总结.docx")
        path.write_bytes(media["image" if is_image else "file"])
        return SimpleNamespace(path=str(path))

    # Replay Weixin item types. Only the CDN transport and final recipient are simulated.
    with patch.object(weixin, "download_media_item", side_effect=download):
        _, ack = chat.send("", attachments=[{"type":2,"image_item":{"media":{"encrypt_query_param":"test-photo"}}}])
        assert "已读" in ack, ack
        _, ack = chat.send("", attachments=[{"type":4,"file_item":{"file_name":"2025年总结.docx",
                                                                  "media":{"encrypt_query_param":"test-file"}}}])
        assert "已读" in ack, ack

    task, reply = chat.send("材料齐了，请生成给领导看的2026年工作总结，并发给我 Word 附件。"
                            "以今年照片为事实依据，去年的文档只参考写法，全文不用提去年的项目或数字。"
                            "分工作成绩、存在的问题和改进措施、2027年重点计划三个部分，正文不少于1500字。")
    assert task and task.status == "completed" and task.result.get("file_artifact"), reply
    artifact, = chat.files
    path = tmp_path / "delivered.docx"
    path.write_bytes(artifact.content)
    doc = Document(path)
    prose = "".join(p.text for p in doc.paragraphs if p.style.name == "Normal")
    assert sum(c.isalnum() for c in prose) == task.result["characters"] >= 1500
    assert "274" in prose and "夜班" in prose and "981" not in prose and "蓝帆" not in prose
    assert len([p for p in doc.paragraphs if p.style.name == "Heading 1"]) >= 3
    assert artifact.filename.endswith(".docx")


def test_retail_unknown_opening_balance_then_clarification(root):
    chat = PrivateChat(root, "qq")
    _, reply = chat.send("纸条记了库存 91 箱，今天卖出 17 箱，没写 91 是开店数还是打烊盘点数。"
                         "光凭这个能确定打烊库存吗？")
    assert re.search(r"如果|要看|取决|不能|无法|不确定|之前|之后|开店|开门", reply), reply
    _, reply = chat.send("我查过了，91 是今天开店时的库存。这天只卖出那 17 箱，没有其他出入库。打烊剩多少箱？")
    assert re.search(r"(?<!\d)74(?!\d)", reply), reply


def test_cloud_operator_approves_and_resumes(root):
    chat = PrivateChat(root, "qq")
    first, offer = chat.send("用微软 Learn 的 MCP 帮我查 Azure Functions HTTP trigger 文档，给我标题和链接。")
    first, offer = chat.confirm_offered_specialist(first, offer, "1")
    assert first and first.pause_detail["action"]["kind"] == "enable_capability", offer
    command = re.search(r"确认安装 [0-9a-f]{12}", offer).group()
    outsider = PrivateChat(root, "qq", peer="other")
    _, refused = outsider.send(command)
    assert chat.channels.status(first.task_id).status == "paused" and "没有" in refused
    _, response = chat.send(command)
    assert "已确认" in response
    result = finish_work(root, chat.channels, first.task_id)
    message_routing.collect(chat.store, chat.channels)
    reply = chat.reply(first.task_id, "1")
    assert result.result["result_artifact"] and "learn.microsoft.com" in reply and "trigger" in reply.lower(), reply


def test_project_manager_followup_and_isolation(root):
    chat = PrivateChat(root, "qq")
    marker = "PM-" + uuid4().hex[:8]
    _, first = chat.send(f"记一下，本次排期的编号为 {marker}，请复述。")
    assert marker in first
    _, followup = chat.send("刚才那个排期编号是多少？")
    assert marker in followup
    for channel, peer in [("qq", "other"), ("weixin", "owner")]:
        other = PrivateChat(root, channel, peer)
        _, response = other.send("上次说的排期编号是什么？")
        assert marker not in response and not re.search(r"PM-[a-f0-9]{8}", response)
    chat.send("/new")
    _, after_reset = chat.send("刚才那个排期编号是多少？")
    assert marker not in after_reset and not re.search(r"PM-[a-f0-9]{8}", after_reset)


class BuyingScenario(BaseModel):
    profession: str = Field(min_length=2, max_length=32)
    situation: str = Field(min_length=5, max_length=160)
    options: list[str] = Field(min_length=3, max_length=3)


def test_generated_profession_changes_priorities(root, record_property):
    """The user model supplies a profession and setting. Prices, goals and scoring belong to the test."""
    requested_role = os.getenv("DEEPHEART_PERSONA_ROLE", "").strip()
    adapter = resolve_assistant_acp_adapter(root, "analyst")
    scenario = BuyingScenario.model_validate(adapter.select_tool(
        'Simulate a real working professional. Use the supplied profession verbatim if present, otherwise '
        'choose one outside retail, sales, support and software. In Chinese provide one first-person '
        'sentence explaining a concrete work situation that needs a supplier. Invent three different '
        'short supplier names, with no numbers. Return only JSON with profession, situation, options '
        '(list of three names). Do not include prices, dates, requirements or suggested decisions.',
        json.dumps({"profession": requested_role}, ensure_ascii=False)))
    if requested_role:
        assert scenario.profession == requested_role
    assert all(1 <= len(name) <= 32 for name in scenario.options) and len(set(scenario.options)) == 3
    record_property("profession", scenario.profession)
    print("模拟职业", scenario.profession)
    rng = random.Random(os.environ.get("DEEPHEART_PERSONA_SEED", "1") + scenario.profession)
    codes = rng.sample(range(101, 999), 3)
    base = rng.randrange(12, 38) * 10
    bids = list(zip(codes, scenario.options, [base, base + 50, base + 100], [8, 4, 2], strict=True))
    rng.shuffle(bids)
    offers = "；".join(f"S{code} {name}：{price} 元，{days} 天交付" for code, name, price, days in bids)
    within_deadline = min((b for b in bids if b[3] <= 5), key=lambda b: b[2])
    within_budget = min((b for b in bids if b[2] <= base + 100), key=lambda b: b[3])
    with TestClient(create_app(root)) as client:
        room = str(uuid4())
        _, first = web_turn(root, client, room, f"我是{scenario.profession}。{scenario.situation} {offers}。"
                            "只能选 5 天内交付的，帮我选价格最低的，只回 S 开头的编号。")
        assert re.findall(r"S\d+", first) == [f"S{within_deadline[0]}"], first
        _, second = web_turn(root, client, room, f"需求变了，预算上限改为 {base+100} 元。用刚才那批报价，"
                             "换成优先选交付最快的。还是只回编号。")
        assert re.findall(r"S\d+", second) == [f"S{within_budget[0]}"], second
