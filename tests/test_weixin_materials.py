"""Real SDK media and document parsers, with the network replaced at the HTTP boundary."""

import asyncio
from base64 import b64decode
from io import BytesIO
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from zipfile import ZipFile

import httpx
import pytest
from docx import Document
from openpyxl import Workbook
from pptx import Presentation
from reportlab.pdfgen.canvas import Canvas
from weixin_channel.crypto import decrypt_aes_128_ecb, encrypt_aes_128_ecb, encode_hex_key_for_cdn, parse_cdn_aes_key
from weixin_channel.models import MessageItem, MessageItemType, UploadMediaType

from deepheart.capabilities.documents.chat_materials import material_text
from deepheart.capabilities.notifications import weixin
from deepheart.capabilities.notifications.qq import SendFailure


CDN = "https://novac2c.cdn.weixin.qq.com"
# Two printed Chinese characters and a number: 项目 38.
PHOTO = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAOoAAABaAQAAAACeJfeWAAABpklEQVR42u2WMW7UUBCGv7GtrAtL69IFEj5CSgpE"
    "zE04AjVC4IIiXa6wB6F4UTjAHsGRKFw6Ygs72vVPsezaTvKMQKFA2unszzPz3vz/k5+JmbgOmI0TPuH/CHdmVtya"
    "WfT77F0EXTzgO0vHeLMrqe/H2Qst5Q54jWOlcv8wdDPBN8BRUeJ8vcOmwarqiJc3zfiYvkjQWTZd+WhxedD2cdQ8"
    "7H2IYvx1MD/M6NckTP9MsQs1yMwKAMVB06d/W7xPrd3mE3wJJu11+Z7zoS58Y7nLxUUub/EQcvP33sFKM/suKCl8"
    "eNmstRjp/TAS+jjzFw/abXrQ+wlskE8EBUAG4RbgY1tY+xyCPvb5H9thzeUM3hXTd19win3FSxFX/ZDdFe3Yxas+"
    "ptkOuCZjM+B6Q9TWIyuGVd8PuEvToMsHr6Wvw6+6GnqTGwe9kX5I7fuXupV0I8khOZMkyUWQQJ00R0leLeD87CiU"
    "JLk+VAWEmobb7/vaPnnGJkl9KPfZn32fcO6Op+SRJHVKXPkVW70jyv12ePuGsHgSm4A6m715ZKf/2Ak/A/4J6MTE"
    "GMH7YMwAAAAASUVORK5CYII="
)


def sample_word():
    doc = Document()
    doc.add_heading("往年工作总结", 0)
    doc.add_paragraph("去年的目标是缩短审批时间。")
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "参考值：12天"
    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


def cdn_transport(monkeypatch, handler):
    monkeypatch.setattr(weixin, "_cdn_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=False, event_hooks={"request": [weixin._check_cdn]}))


def test_downloaded_encrypted_docx_has_real_paragraph_and_table_text(monkeypatch):
    key = b"x" * 16
    content = encrypt_aes_128_ecb(sample_word(), key)
    def read(req):
        assert req.url == f"{CDN}/c2c/download?encrypted_query_param=synthetic"
        assert not req.headers.get("Authorization")
        return httpx.Response(200, content=content)
    cdn_transport(monkeypatch, read)
    file = MessageItem.model_validate({"type": 4, "file_item": {"file_name": "往年总结.docx",
        "media": {"encrypt_query_param": "synthetic", "aes_key": encode_hex_key_for_cdn(key.hex())}}})
    assert asyncio.run(weixin._read_materials([file])) == [
        ("往年总结.docx", "往年工作总结\n去年的目标是缩短审批时间。\n参考值：12天")]


@pytest.mark.parametrize("url", ["https://other.example/file", "http://a.weixin.qq.com/file",
                                "https://a.weixin.qq.com.evil.example/file", "https://a.weixin.qq.com:444/file",
                                "https://user@a.weixin.qq.com/file"])
def test_download_denies_untrusted_media_before_http(monkeypatch, url):
    def never(req):
        pytest.fail("untrusted media was requested")
    cdn_transport(monkeypatch, never)
    file = MessageItem.model_validate({"type": 4, "file_item": {"file_name": "a.txt", "media": {"full_url": url}}})
    assert asyncio.run(weixin._read_materials([file])) == [("a.txt", "")]


def test_no_redirect_from_cdn(monkeypatch):
    visited = []
    def respond(req):
        visited.append(str(req.url))
        return httpx.Response(302, headers={"Location": "https://outside.example/file"})
    cdn_transport(monkeypatch, respond)
    expected = CDN + "/sample"
    file = MessageItem.model_validate({"type": 4, "file_item": {"file_name": "a.txt", "media": {"full_url": expected}}})
    assert asyncio.run(weixin._read_materials([file])) == [("a.txt", "")]
    assert visited == [expected]


@pytest.mark.skipif(sys.platform != "linux" or not Path("/usr/bin/tesseract").is_file(),
                    reason="needs the native Linux document sandbox and OCR")
def test_photo_ocr_through_weixin_download(monkeypatch):
    cdn_transport(monkeypatch, lambda req: httpx.Response(200, content=PHOTO))
    photo = MessageItem.model_validate({"type": 2, "image_item": {"media": {"full_url": CDN + "/image"}}})
    name, text = asyncio.run(weixin._read_materials([photo]))[0]
    assert name == "照片" and "38" in text and "项" in text


@pytest.mark.skipif(sys.platform != "linux" or not Path("/usr/bin/tesseract").is_file(),
                    reason="needs the native Linux document sandbox and image libraries")
def test_photo_without_text_preserves_only_prepared_jpeg(monkeypatch):
    # A solid-color image exercises the actual OCR and image normalization before model handoff.
    picture = b"P6\n160 100\n255\n" + bytes((22, 101, 170)) * 16000
    cdn_transport(monkeypatch, lambda req: httpx.Response(200, content=picture))
    photo = MessageItem.model_validate({"type": 2, "image_item": {"media": {"full_url": CDN + "/photo"}}})
    (name, text, jpeg), = asyncio.run(weixin._read_materials([photo]))
    assert name == "照片" and not text and jpeg.startswith(b"\xff\xd8") and len(jpeg) < 1024**2


def test_large_or_invalid_document(tmp_path):
    path = tmp_path / "sample.docx"
    with ZipFile(path, "w") as archive:
        for i in range(2049):
            archive.writestr(f"part{i}", b"")
    with pytest.raises(ValueError, match="过大"):
        material_text(path)
    path.write_bytes(b"damaged file")
    with pytest.raises(ValueError, match="损坏"):
        material_text(path)


def sample_file(extension):
    if extension == "docx":
        return sample_word()
    buffer = BytesIO()
    if extension == "xlsx":
        workbook = Workbook()
        workbook.active.append(["数量", 38])
        workbook.save(buffer)
        workbook.close()
    elif extension == "pptx":
        presentation = Presentation()
        slide = presentation.slides.add_slide(presentation.slide_layouts[0])
        slide.shapes.title.text = "结果 38"
        presentation.save(buffer)
    else:
        pdf = Canvas(buffer)
        pdf.drawString(24, 800, "Result 38")
        pdf.save()
    return buffer.getvalue()


@pytest.mark.parametrize("extension", ["docx", "xlsx", "pptx", "pdf"])
@pytest.mark.parametrize("untrusted_upload", [False, True], ids=["trusted", "outside-cdn"])
def test_returned_file_uses_sdk_file_message_and_only_trusted_cdn(monkeypatch, extension, untrusted_upload):
    filename = "测试报告." + extension
    source = sample_file(extension)
    negotiated, uploads, messages = [], [], []
    def api_handler(req):
        assert req.url.host == weixin.PROVIDER and req.headers["Authorization"] == "Bearer test-token"
        payload = json.loads(req.content)
        if req.url.path.endswith("/getuploadurl"):
            negotiated.append(payload)
            url = "https://other.example/upload" if untrusted_upload else CDN + "/upload"
            return httpx.Response(200, json={"ret": 0, "upload_full_url": url})
        assert req.url.path.endswith("/sendmessage")
        messages.append(payload["msg"])
        return httpx.Response(200, json={"ret": 0})
    def upload(req):
        assert str(req.url) == CDN + "/upload" and not req.headers.get("Authorization")
        uploads.append(req.content)
        return httpx.Response(200, headers={"x-encrypted-param": "download-receipt"})
    cdn_transport(monkeypatch, upload)
    async def request(_transport, req):
        return api_handler(req)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", request)
    async def deliver():
        grant = ["app", "test-token", "recipient", "https://" + weixin.PROVIDER]
        return await weixin.send_weixin(grant, "成稿", reply_to="inbound-42", sequence=2, context_token="turn",
                                        document=SimpleNamespace(filename=filename, content=source))
    if untrusted_upload:
        with pytest.raises(SendFailure, match="invalid_upload"):
            asyncio.run(deliver())
        assert len(negotiated) == 1 and not uploads and not messages
        return
    receipt = asyncio.run(deliver())
    assert len(negotiated) == len(uploads) == len(messages) == 1
    assert negotiated[0]["media_type"] == int(UploadMediaType.FILE) and negotiated[0]["rawsize"] == len(source)
    msg = messages[0]
    assert msg["to_user_id"] == "recipient" and msg["context_token"] == "turn" and msg["client_id"] == receipt
    item, = msg["item_list"]
    assert item["type"] == int(MessageItemType.FILE) and item["file_item"]["file_name"] == filename
    media = item["file_item"]["media"]
    assert media["encrypt_query_param"] == "download-receipt"
    assert decrypt_aes_128_ecb(uploads[0], parse_cdn_aes_key(media["aes_key"])) == source
