"""Deliver text or a task-owned file to the QQ contact proven by onboarding."""

from dataclasses import replace
import logging
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from qqbot_agent_sdk import MEDIA_TYPE_FILE, MediaInfo, MediaUploader, MessageToCreate, QQApiClient, QQMessageType

from deepheart.capabilities.documents.office_files import MAX_DELIVERABLE_BYTES, OUTPUT_SUFFIXES


class SendFailure(Exception):
    def __init__(self, state, reason):
        super().__init__(reason)
        self.state = state


class ReplyExpired(SendFailure):
    """The provider explicitly rejected a passive reply before delivering it."""


class QQReceipt(str):
    def __new__(cls, value, quote_alias):
        result = super().__new__(cls, value)
        result.quote_alias = quote_alias
        return result


async def _upload_document(api, client, recipient, document):
    if (Path(document.filename).suffix.lower() not in OUTPUT_SUFFIXES
            or not 0 < len(document.content) <= MAX_DELIVERABLE_BYTES):
        raise SendFailure("failed", "invalid_qq_document")
    try:
        with TemporaryDirectory(prefix="deepheart-qq-file-") as work:
            source = Path(work) / "attachment"
            source.write_bytes(document.content)
            uploader = MediaUploader(api_client=api, http_client=client)
            return await uploader.upload("c2c", recipient, str(source), MEDIA_TYPE_FILE, file_name=document.filename)
    except SendFailure as exc:
        # Upload never posts a chat message, even when the provider response is lost.
        if exc.state == "unknown":
            raise SendFailure("pending", str(exc)) from exc
        raise
    except (OSError, httpx.HTTPError, RuntimeError, ValueError) as exc:
        raise SendFailure("pending", "qq_file_upload_unavailable") from exc


async def send_qq(credentials, content, *, reply_to=None, sequence=1, document=None, before_send=None):
    app_id, secret, recipient = credentials
    logging.getLogger("qqbot_agent_sdk.api_client").disabled = True
    api = QQApiClient(app_id, secret)
    try:
        await api.ensure_token()
    except Exception as exc:
        raise SendFailure("pending", "qq_token_unavailable") from exc

    async def check(response):
        status = response.status_code
        if 200 <= status < 300:
            return
        reason = f"qq_http_{status}"
        try:
            await response.aread()
            code = response.json().get("code")
            if type(code) is int:
                reason += f"_code_{code}"
        except (AttributeError, ValueError, httpx.HTTPError):
            pass
        if status == 429:
            raise SendFailure("pending", reason)
        if 400 <= status < 500 and reason.endswith("_code_40034128"):
            raise ReplyExpired("failed", reason)
        if 400 <= status < 500:
            raise SendFailure("failed", reason)
        raise SendFailure("unknown", reason)

    async with httpx.AsyncClient(event_hooks={"response": [check]}) as client:
        api.setup(client)
        try:
            message = MessageToCreate(content=content, msg_id=reply_to or "", msg_seq=sequence if reply_to else 0)
            if document is not None:
                file_info = await _upload_document(api, client, recipient, document)
                message = replace(message, content=" ", msg_type=QQMessageType.RICH_MEDIA,
                                  media=MediaInfo(file_info=file_info))
            try:
                if before_send is not None:
                    before_send()
                result = await api.post_c2c_message(recipient, message)
            except ReplyExpired:
                if not reply_to:
                    raise
                if before_send is not None:
                    before_send(after_rejection=True)
                result = await api.post_c2c_message(recipient, replace(message, msg_id="", msg_seq=0))
        except SendFailure:
            raise
        except Exception as exc:
            raise SendFailure("unknown", "qq_send_unconfirmed") from exc
    receipt = result.get("id") if isinstance(result, dict) else None
    if not isinstance(receipt, str) or not receipt.strip():
        raise SendFailure("unknown", "qq_missing_receipt")
    alias = (result.get("ext_info") or {}).get("ref_idx")
    return QQReceipt(receipt, alias if isinstance(alias, str) else None)
