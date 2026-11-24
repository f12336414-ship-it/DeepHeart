"""Personal Weixin self-binding using iLink's current QR + optional phone PIN flow."""

import asyncio
from getpass import getpass
import logging

import httpx
import segno
from weixin_channel.api import encode_client_version

from deepheart.capabilities.notifications.weixin import PROVIDER, service_origin
from deepheart.runtime.connection_grants import GrantCipher
from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.notifications import identity
from deepheart.workflows.engine import RelayEngine


async def pair(root, bot=None):
    engine = RelayEngine(root)
    bot = bot or engine.default_chat_bot()
    engine.require_readonly_bot(bot)
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    base = "https://" + PROVIDER
    headers = {"iLink-App-Id": "bot", "iLink-App-ClientVersion": str(encode_client_version("2.4.10"))}
    # The Python SDK currently supports the older GET flow only. Tencent's self-bind
    # uses POST and can ask the operator for a PIN on a subsequent status poll.
    try:
        async with httpx.AsyncClient(headers=headers, timeout=35) as client, asyncio.timeout(900):
            for _ in range(3):
                response = await client.post(base + "/ilink/bot/get_bot_qrcode", params={"bot_type": "3"},
                                             json={"local_token_list": []})
                response.raise_for_status()
                qr = response.json()
                if not qr.get("qrcode") or not qr.get("qrcode_img_content"):
                    raise ValueError("微信未签发个人绑定二维码。")
                print("用手机微信扫描下方二维码并确认。", flush=True)
                segno.make(qr["qrcode_img_content"], micro=False).terminal(compact=True)
                params = {"qrcode": qr["qrcode"]}
                origin = base
                while True:
                    try:
                        response = await client.get(origin + "/ilink/bot/get_qrcode_status", params=params)
                    except httpx.TimeoutException:
                        continue
                    response.raise_for_status()
                    data = response.json()
                    status = data.get("status", "")
                    if status == "confirmed":
                        app, token, user = (data.get(k) for k in ("ilink_bot_id", "bot_token", "ilink_user_id"))
                        if not all(isinstance(v, str) and v.strip() for v in (app, token, user)):
                            raise ValueError("微信未返回完整的扫码身份。")
                        origin = service_origin(data.get("baseurl") or base)
                        binding = identity(bot, "weixin", app, user)
                        sealed = GrantCipher(root).seal(bot, "weixin", PROVIDER, binding, [app, token, user, origin])
                        Conversations(root).configure(binding, app, user, [bot], channel="weixin",
                                                      new_binding=(bot, sealed))
                        print("已绑定。请在微信对话里给 DeepHeart 发一句话。", flush=True)
                        return 0
                    if status in ("expired", "verify_code_blocked"):
                        print("二维码已失效，正在换新。", flush=True)
                        break
                    if "need_verifycode" in status:
                        code = await asyncio.to_thread(getpass, "请在此窗口输入手机微信显示的配对数字：")
                        if not code.isascii() or not code.isdigit():
                            raise ValueError("配对码须为数字。")
                        params["verify_code"] = code
                    elif status == "scaned_but_redirect":
                        origin = service_origin("https://" + data["redirect_host"])
                    elif status == "scaned":
                        params.pop("verify_code", None)
                    elif status == "binded_redirect":
                        raise ValueError("微信提示已有绑定。请先核对当前 DeepHeart 渠道状态。")
                    elif status != "wait":
                        raise ValueError("微信未确认本次绑定。")
                    await asyncio.sleep(1)
    except httpx.HTTPError as exc:
        # HTTP errors can contain the private QR or PIN in the request URL.
        raise ValueError(f"微信绑定服务连接失败（{type(exc).__name__}）。") from None
    raise ValueError("本次扫码已超时。")
