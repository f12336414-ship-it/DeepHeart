"""Exercise the installed Tencent SDK through its HTTP boundary."""

import asyncio
from hashlib import md5, sha1
from io import BytesIO
import json
from types import SimpleNamespace

import httpx
from openpyxl import Workbook, load_workbook
import pytest

from deepheart.capabilities.notifications import qq


@pytest.mark.parametrize("scenario, state", [
    ("reply", "accepted"), ("proactive", "accepted"), ("expired", "accepted"),
    ("upload_denied", "failed"), ("upload_unconfirmed", "pending"),
    ("send_timeout", "unknown"), ("send_missing_id", "unknown"),
])
def test_qq_document_uses_recipient_bound_sdk_upload(monkeypatch, scenario, state):
    workbook = Workbook()
    workbook.active["A1"] = 396
    data = BytesIO()
    workbook.save(data)
    attachment = SimpleNamespace(filename="盘点清单.xlsx", content=data.getvalue())
    recipient = "bound-to-this-user"
    directory = f"/v2/users/{recipient}/"
    transfers, messages = [], []

    def endpoint(request):
        path = request.url.path
        if request.method == "PUT":
            assert str(request.url) == "https://example.test/part"
            assert "Authorization" not in request.headers
            transfers.append(request.content)
            return httpx.Response(200)
        assert path.startswith(directory)
        body = json.loads(request.content)
        if path.endswith("/upload_prepare"):
            assert body["file_name"] == attachment.filename and body["file_type"] == 4
            assert body["file_size"] == len(attachment.content)
            assert body["md5"] == md5(attachment.content).hexdigest()
            assert body["sha1"] == sha1(attachment.content).hexdigest()
            if scenario == "upload_denied":
                return httpx.Response(403, json={"code": 11253})
            if scenario == "upload_unconfirmed":
                return httpx.Response(502)
            return httpx.Response(200, json={
                "upload_id": "upload-1", "block_size": len(attachment.content),
                "parts": [{"index": 1, "presigned_url": "https://example.test/part"}],
            })
        if path.endswith("/upload_part_finish"):
            assert body["upload_id"] == "upload-1" and body["part_index"] == 1
            return httpx.Response(200, json={})
        if path.endswith("/files"):
            assert body == {"upload_id": "upload-1"}
            return httpx.Response(200, json={"file_info": "media-for-recipient"})
        assert path == directory + "messages" and body["media"] == {"file_info": "media-for-recipient"}
        assert body["msg_type"] == 7
        messages.append(body)
        if scenario == "expired" and len(messages) == 1:
            return httpx.Response(400, json={"code": 40034128})
        if scenario == "send_timeout":
            raise httpx.ReadTimeout("response lost")
        return httpx.Response(200, json={} if scenario == "send_missing_id" else {
            "id": "sent-1", "ext_info": {"ref_idx": "reply-index"},
        })

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(endpoint), **kw))
    monkeypatch.setattr(qq.QQApiClient, "ensure_token_sync", lambda self: "test-token")
    reply_id = None if scenario == "proactive" else "incoming"
    attempt = qq.send_qq(("app", "secret", recipient), "文件已生成", document=attachment,
                         reply_to=reply_id, sequence=2)
    if state == "accepted":
        result = asyncio.run(attempt)
        assert result == "sent-1" and result.quote_alias == "reply-index"
    else:
        with pytest.raises(qq.SendFailure) as exc:
            asyncio.run(attempt)
        assert exc.value.state == state

    if scenario.startswith("upload_"):
        assert not transfers and not messages
        return
    assert transfers == [attachment.content]
    assert load_workbook(BytesIO(transfers[0])).active["A1"].value == 396
    if reply_id:
        assert messages[0]["msg_id"] == reply_id and messages[0]["msg_seq"] == 2
    if scenario in ("proactive", "expired"):
        assert "msg_id" not in messages[-1] and "msg_seq" not in messages[-1]
    assert len(messages) == (2 if scenario == "expired" else 1)
