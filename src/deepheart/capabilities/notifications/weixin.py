"""Personal Weixin messages and attachments scoped to the scanning user."""

import asyncio
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import httpx
from weixin_channel.api import WeixinApi
from weixin_channel.cdn import download_media_item, upload_media_file
from weixin_channel.client import WeixinClient
from weixin_channel.errors import WeixinApiError, WeixinSessionExpired
from weixin_channel.models import MessageItemType, UploadMediaType
from weixin_channel.utils import safe_filename

from deepheart.capabilities.documents.office_files import OUTPUT_SUFFIXES
from deepheart.capabilities.notifications.qq import SendFailure
from deepheart.runtime.connection_grants import GrantCipher
from deepheart.scheduling.notifications import identity

PROVIDER = "ilinkai.weixin.qq.com"


def service_origin(url):
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or not host.endswith(".weixin.qq.com")
            or parsed.username or parsed.password or parsed.port not in (None, 443)
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ValueError("微信返回了无效的服务地址。")
    return f"https://{host}"


async def _check_cdn(request):
    url = request.url
    if (url.scheme != "https" or not url.host.endswith(".weixin.qq.com") or url.port not in (None, 443)
            or url.username or url.password or url.fragment):
        raise ValueError("微信附件地址不属于受信任的 CDN")


def _cdn_client():
    return httpx.AsyncClient(follow_redirects=False, event_hooks={"request": [_check_cdn]})


async def _check_send_receipt(response):
    if not response.is_success or response.request.url.path != "/ilink/bot/sendmessage":
        return
    await response.aread()
    try:
        receipt = response.json()
    except ValueError:
        receipt = None
    if isinstance(receipt, dict):
        errcode = receipt.get("errcode", 0)
        if type(errcode) is int and (errcode != 0 or type(receipt.get("ret")) is int):
            return  # The SDK checks nonzero business codes.
    raise SendFailure("unknown", "weixin_missing_receipt")


async def _read_materials(items):
    from deepheart.capabilities.documents.chat_materials import material_text

    results = []
    async with _cdn_client() as client:
        for item in items[:8]:
            photo = item.item_type() == MessageItemType.IMAGE
            name = "照片" if photo else safe_filename(item.file_item.file_name or "文件")
            name = "".join(ch for ch in name if ch.isprintable())[:150] or "文件"
            text = ""
            image = None
            try:
                with TemporaryDirectory(prefix="deepheart-weixin-") as work:
                    media = await download_media_item(item, dest_dir=work, http_client=client, max_bytes=12 * 1024**2)
                    if media and Path(media.path).resolve().parent == Path(work).resolve():
                        path = Path(media.path)
                        try:
                            text = await asyncio.to_thread(material_text, path, photo=photo)
                        except Exception as exc:
                            if not photo:
                                raise
                            logging.getLogger(__name__).warning("Weixin photo OCR unavailable (%s)", type(exc).__name__)
                        if photo and not text:
                            from deepheart.capabilities.documents.photo import prepare_photo
                            image = await asyncio.to_thread(prepare_photo, path)
            except Exception as exc:
                # Provider URLs, filenames and exception messages can contain private material.
                logging.getLogger(__name__).warning("Weixin attachment unreadable (%s)", type(exc).__name__)
            results.append((name, text, image) if image else (name, text))
    if len(items) > 8:
        results.append(("超出单条消息 8 个附件的部分，请分开发送", ""))
    return results


async def listen_weixin(root, store, row, grant):
    app, token, recipient, origin = grant
    binding = row["id"]
    cipher = GrantCipher(root)
    with store.db.connect() as con:
        saved = con.execute("SELECT cursor FROM chat_poll_cursors WHERE binding=?", (binding,)).fetchone()
    cursor = saved[0] if saved else ""
    async with WeixinApi(base_url=service_origin(origin), token=token) as api:
        while True:
            try:
                page = await api.get_updates(cursor)
            except WeixinSessionExpired:
                print("微信登录已过期，请重新扫码。", flush=True)
                await asyncio.sleep(3600)
                continue
            for msg in page.msgs:
                if (not msg.is_user_message or msg.is_group_message or msg.sender_id != recipient
                        or (msg.to_user_id and msg.to_user_id != app) or not msg.context_token):
                    continue
                mid = str(msg.message_id or msg.client_id or "")
                content = "\n".join(i.text_item.text for i in msg.item_list
                                    if i.item_type() == MessageItemType.TEXT and i.text_item and i.text_item.text)
                items = [i for i in msg.item_list if (i.item_type() == MessageItemType.IMAGE and i.image_item)
                         or (i.item_type() == MessageItemType.FILE and i.file_item)]
                if mid and (items or content):
                    materials = await _read_materials(items) if items else ()
                    sealed = cipher.seal(row["bot"], "weixin", PROVIDER, identity("inbound", binding, mid),
                                         [msg.context_token])
                    store.receive(app, recipient, mid, content, channel="weixin", sealed_context=sealed,
                                  **({"materials": materials} if items else {}))
            if page.get_updates_buf and page.get_updates_buf != cursor:
                cursor = page.get_updates_buf
                with store.db.write() as con:
                    con.execute("INSERT INTO chat_poll_cursors VALUES(?,?) ON CONFLICT(binding) "
                                "DO UPDATE SET cursor=excluded.cursor", (binding, cursor))
            if not page.msgs:
                await asyncio.sleep(1)


async def send_weixin(grant, content, *, reply_to=None, sequence=1, context_token=None, document=None, before_send=None):
    app, token, recipient, origin = grant
    if not reply_to or not context_token:
        raise SendFailure("failed", "weixin_missing_reply_context")
    client_id = identity(app, recipient, reply_to, sequence)
    async with (
        httpx.AsyncClient(event_hooks={"response": [_check_send_receipt]}) as http,
        WeixinApi(base_url=service_origin(origin), token=token, http_client=http) as api,
    ):
        try:
            if document:
                with TemporaryDirectory(prefix="deepheart-file-reply-") as work:
                    filename = safe_filename(document.filename)
                    if Path(filename).suffix.lower() not in OUTPUT_SUFFIXES or not document.content:
                        raise SendFailure("failed", "invalid_file_artifact")
                    path = Path(work) / filename
                    path.write_bytes(document.content)
                    try:
                        async with _cdn_client() as client:
                            uploaded = await upload_media_file(
                                api=api, file_path=path, to_user_id=recipient, media_type=UploadMediaType.FILE,
                                http_client=client,
                            )
                    except WeixinApiError:
                        raise
                    except ValueError as exc:
                        raise SendFailure("failed", "weixin_invalid_upload") from exc
                    except (httpx.HTTPError, RuntimeError) as exc:
                        # No send_message has been attempted. The reply queue may safely retry.
                        raise SendFailure("pending", "weixin_upload_unavailable") from exc
                    if before_send is not None:
                        before_send()
                    await WeixinClient(api=api).send_uploaded_media(
                        to_user_id=recipient, uploaded=uploaded, context_token=context_token, client_id=client_id,
                    )
            else:
                if before_send is not None:
                    before_send()
                await api.send_text(to_user_id=recipient, text=content, context_token=context_token, client_id=client_id)
        except WeixinApiError as exc:
            if exc.status_code == 429:
                raise SendFailure("pending", "weixin_rate_limited") from exc
            if exc.errcode:
                raise SendFailure("failed", f"weixin_rejected_{exc.errcode}") from exc
            if exc.status_code is not None and 400 <= exc.status_code < 500:
                raise SendFailure("failed", f"weixin_http_{exc.status_code}") from exc
            raise SendFailure("unknown", "weixin_unconfirmed") from exc
    return client_id
