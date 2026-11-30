"""Opt-in real ACP journeys. Weixin transport uses an isolated simulated recipient and encrypted CDN."""

from io import BytesIO
from pathlib import Path
import re
import subprocess
from uuid import uuid4

import httpx
from openpyxl import load_workbook
from pptx import Presentation
import pytest
from starlette.testclient import TestClient
from weixin_channel.crypto import encode_hex_key_for_cdn, encrypt_aes_128_ecb

from deepheart.entrypoints.web.app import create_app
from test_live_personas import PrivateChat, pytestmark, root, web_turn
from test_weixin_materials import cdn_transport


_EXCEL = "请做一份 Excel 入库清单附件。两列分别是仓库、实收数量，北仓 186 件，南仓 72 件。数量填数字。"
_SLIDES = "请把这次上线工作做成两页可编辑的 PPT 附件。第一页讲回归测试通过，第二页写发布窗口代号 PL-615。"
_PDF = "请做一份可下载的 PDF 交接通知。说明本周五交接库存，交接编号是 HF-318。"


def test_web_missing_previous_file_asks_for_material_instead_of_claiming_success(root):
    with TestClient(create_app(root)) as client:
        task, answer = web_turn(root, client, str(uuid4()), "把刚才你给我的工作簿转成 PDF 附件。")
        assert (task.status, task.pause_detail["kind"]) == ("paused", "clarification"), answer
        assert not (task.result or {}).get("file_artifact")


def _check_excel(content):
    book = load_workbook(BytesIO(content), read_only=True)
    try:
        quantities = {}
        for sheet in book.worksheets:
            for row in sheet.values:
                for location in ("北仓", "南仓"):
                    if location in row:
                        quantities[location] = [v for v in row if type(v) in (int, float)]
        assert quantities == {"北仓": [186], "南仓": [72]}
    finally:
        book.close()


def _check_file(content, suffix):
    if suffix == ".xlsx":
        _check_excel(content)
    elif suffix == ".pptx":
        slides = Presentation(BytesIO(content)).slides
        assert len(slides) == 2
        pages = [" ".join(s.text for s in page.shapes if s.has_text_frame) for page in slides]
        assert "回归" in pages[0] and "PL-615" in pages[1]
    else:
        pdf = subprocess.run(["pdftotext", "-enc", "UTF-8", "-", "-"], input=content,
                             capture_output=True, check=True, timeout=20)
        text = pdf.stdout.decode("utf-8")
        assert "HF-318" in text and "库存" in text


@pytest.mark.parametrize("suffix,request_text,question,expected", [
    (".xlsx", _EXCEL, "附件里南仓的实收数量是多少？只回复数字。", "72"),
    (".pptx", _SLIDES, "附件第二页里的发布窗口代号是什么？只回复完整代号。", "PL-615"),
    (".pdf", _PDF, "附件通知里的交接编号是什么？只回复完整编号。", "HF-318"),
], ids=["excel", "powerpoint", "pdf"])
def test_weixin_bot_creates_and_reads_office_file(root, monkeypatch, suffix, request_text, question, expected):
    author = PrivateChat(root, "weixin", peer="creator")
    task, reply = author.send(request_text)
    assert task and task.status == "completed" and task.result.get("file_artifact"), reply
    attachment, = author.files
    assert Path(attachment.filename).suffix.lower() == suffix
    _check_file(attachment.content, suffix)

    # A second participant sees only the received attachment. The issuing prompt cannot supply the answer.
    reader = PrivateChat(root, "weixin", peer="reader")
    secret = b"office-file-demo"
    encrypted = encrypt_aes_128_ecb(attachment.content, secret)
    requests = []
    def download(request):
        requests.append(request.url)
        assert request.url.host == "novac2c.cdn.weixin.qq.com" and not request.headers.get("Authorization")
        return httpx.Response(200, content=encrypted)
    cdn_transport(monkeypatch, download)
    media = {"encrypt_query_param": "test-office", "aes_key": encode_hex_key_for_cdn(secret.hex())}
    _, ack = reader.send("", attachments=[{
        "type": 4, "file_item": {"file_name": "交接材料" + suffix, "media": media},
    }])
    assert len(requests) == 1 and "已读" in ack, ack
    task, answer = reader.send(question)
    assert task and task.status == "completed" and re.search(r"(?<![\w-])" + re.escape(expected) + r"(?![\w-])",
                                                             answer, flags=re.ASCII), answer
    assert not reader.files, "a question about material should produce a reply"


def test_web_bot_generates_downloadable_workbook(root):
    with TestClient(create_app(root)) as client:
        task, reply = web_turn(root, client, str(uuid4()), _EXCEL)
        assert task.status == "completed" and task.result.get("file_artifact"), reply
        response = client.get(f"/api/v1/tasks/{task.task_id}/result/file")
        assert response.status_code == 200
        assert "attachment" in response.headers["Content-Disposition"] and ".xlsx" in response.headers["Content-Disposition"]
        _check_excel(response.content)


def test_weixin_stocktake_total_tracks_updated_quantities(root, tmp_path):
    chat = PrivateChat(root, "weixin")
    task, reply = chat.send("给我做份能在 Excel 打开的盘点表：甲仓 31 件，乙仓 57 件。"
                           "只写库房、件数两列，末行是合计。我以后改哪个仓的件数，合计都要自动跟着变。")
    assert task and task.status == "completed" and task.result.get("file_artifact"), reply
    attachment, = chat.files
    path = tmp_path / "stocktake.xlsx"
    path.write_bytes(attachment.content)
    book = load_workbook(path)
    try:
        sheet = book.active
        rows = {name.value: cell for name, cell in sheet.iter_rows(min_row=2)}
        first, second = rows["甲仓"], rows["乙仓"]
        assert (first.value, second.value) == (31, 57)
        total, = [cell for name, cell in rows.items() if name not in {"甲仓", "乙仓"}]
        assert total.data_type == "f" and total.row > max(first.row, second.row)
        refs = sorted((first, second), key=lambda cell: cell.row)
        a, b = (cell.coordinate for cell in refs)
        formula = total.value.replace("$", "").replace(" ", "").upper()
        assert formula in {f"=SUM({a}:{b})", f"=SUM({a},{b})", f"=SUM({b},{a})", f"={a}+{b}", f"={b}+{a}"}, formula
    finally:
        book.close()


def test_weixin_generates_empty_excel_template_without_inventing_records(root):
    chat = PrivateChat(root, "weixin")
    task, reply = chat.send("巡检组下星期开始自己填记录。给我一份空白的 xlsx 模板，"
                           "表头用巡检日期、机台、备注这三列，下面留空。")
    assert task and task.status == "completed" and task.result.get("file_artifact"), reply
    attachment, = chat.files
    book = load_workbook(BytesIO(attachment.content), read_only=True)
    try:
        rows = book.active.values
        assert next(rows) == ("巡检日期", "机台", "备注")
        assert all(value in (None, "") for row in rows for value in row)
    finally:
        book.close()
