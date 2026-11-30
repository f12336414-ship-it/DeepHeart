"""Real-model checks for answers available in chat versus actions needing a tool."""

import re
import subprocess
from io import BytesIO
from threading import Event
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from deepheart.entrypoints.web.app import create_app
from deepheart.workflows.message_routing import choose
from test_live_personas import PrivateChat, pytestmark, root, web_turn


def assert_answer(task, reply):
    assert task and task.status == "completed" and reply.strip(), reply
    assert (task.payload.get("tool_call") or {}).get("tool") == "conversation", (task.payload, reply)


def test_web_explains_a_named_service(root):
    with TestClient(create_app(root)) as client:
        task, reply = web_turn(root, client, str(uuid4()), "GitHub 里 PR 的英文全称是什么？只回英文全称。")
    assert_answer(task, reply)
    assert reply.lower().strip("*.。 \n") == "pull request", reply


def test_qq_drafts_a_subject_from_supplied_facts(root):
    task, reply = PrivateChat(root, "qq").send("周五的例会从 15:00 调到 16:30。替我拟个邮件主题，让同事一眼看懂。")
    assert_answer(task, reply)
    assert "16:30" in reply.replace("：", ":") and "会" in reply, reply


def test_web_converts_delivered_workbook_to_pdf(root):
    from openpyxl import load_workbook

    with TestClient(create_app(root)) as client:
        room = str(uuid4())
        task, reply = web_turn(root, client, room,
                               "请生成可下载的 Excel 文件，两列分别是品名和销量，只有一条记录：青梅饮，24。")
        assert task.status == "completed" and task.result.get("file_artifact"), reply
        response = client.get(f"/api/v1/tasks/{task.task_id}/result/file")
        assert response.status_code == 200 and "attachment;" in response.headers["content-disposition"]
        book = load_workbook(BytesIO(response.content), read_only=True)
        try:
            values = list(book.active.values)
        finally:
            book.close()
        assert any("青梅饮" in row and any(str(value) == "24" for value in row) for row in values), values
        task, reply = web_turn(root, client, room, "把刚刚那份工作簿的品名与销量写成一页 PDF，给我可下载的文件。")
        assert task.status == "completed" and task.result.get("file_artifact"), reply
        assert task.payload["tool_call"]["arguments"]["use_last_output"] is True
        pdf = client.get(f"/api/v1/tasks/{task.task_id}/result/file")
        assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF-")
        extracted = subprocess.run(["pdftotext", "-enc", "UTF-8", "-", "-"], input=pdf.content,
                                   capture_output=True, check=True).stdout.decode()
        assert "青梅饮" in extracted and "24" in extracted, extracted


def test_weixin_calculates_and_reuses_the_previous_turn(root):
    chat = PrivateChat(root, "weixin")
    task, reply = chat.send("一瓶饮料 7.5 元，买 12 瓶，整单用 12 元代金券。实际付多少元？只答金额。")
    assert_answer(task, reply)
    assert re.search(r"(?<![\d.])78(?!\d)", reply), reply
    task, reply = chat.send("还是刚才那单，改成 16 瓶，优惠不变。现在实付多少元？只答金额。")
    assert_answer(task, reply)
    assert re.search(r"(?<![\d.])108(?!\d)", reply), reply


@pytest.mark.parametrize("request_text,tool", [
    ("请查我 QQ 邮箱收件箱里最新的一封邮件标题。", "imap.read_inbox"),
    ("请在 https://github.com/python/cpython/issues/123 下发布评论，评论内容是谢谢。", "capability.discover"),
], ids=["private-account-read", "external-write"])
def test_external_actions_still_require_tools(root, request_text, tool):
    chat = PrivateChat(root, "qq")
    key = chat.store.receive("demo", chat.peer, "route-only", request_text, channel="qq")
    route = choose(root, chat.channels, chat.store.message(key), [], Event())
    assert route["call"]["tool"] == tool, route
    if tool == "capability.discover":
        assert route["call"]["arguments"]["requires"] == "write"
