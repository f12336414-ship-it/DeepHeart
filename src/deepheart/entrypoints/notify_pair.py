"""Interactive, loopback-only authorization for one explicitly requested subscription."""

import asyncio
import io
import logging
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import segno
from qqbot_agent_sdk import start_onboard
from qqbot_agent_sdk.onboard import OnboardExpiredError

from deepheart.capabilities.notifications.mail import baseline
from deepheart.capabilities.connections import ConnectionUnavailable
from deepheart.runtime.connection_grants import GrantCipher
from deepheart.scheduling.notifications import Notifications, identity


def _verified_binding(root, bot, result):
    if not all(isinstance(v, str) and v.strip() for v in
               (result.app_id, result.client_secret, result.user_openid)):
        raise ValueError("QQ 未返回扫码者的接收身份。")
    binding = identity(bot, "qq", result.app_id, result.user_openid)
    sealed = GrantCipher(root).seal(bot, "qq", "api.bot.qq.com", binding,
                                    [result.app_id, result.client_secret, result.user_openid])
    return binding,sealed


def bind(root, bot, provider, account, plan, cursor, result):
    binding,sealed=_verified_binding(root,bot,result)
    return Notifications(root).subscribe(bot, provider, account, plan, cursor, "qq", binding, sealed)


async def pair(root, bot, provider, port=0, *, chat_only=False):
    # SDK INFO contains bind task IDs and openids. HTTP request paths can also identify a recipient.
    for name in ("qqbot_agent_sdk", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    if chat_only:
        from deepheart.workflows.runtime_stores import SQLiteRuntimeStores
        card=SQLiteRuntimeStores(root).registry().get(bot)
        if not card.is_readonly_role or card.status!="active":
            raise ValueError("请选择已启用的只读 Bot。")
    else:
        account, plan, _ = await asyncio.to_thread(baseline, root, bot, provider)
    path = "/pair/" + secrets.token_urlsafe(24)
    view = {"state": "正在连接 QQ", "image": b"", "done": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}" or self.path not in (path, path+"/qr.svg"):
                self.send_error(404)
                return
            state = view.copy()
            if self.path.endswith(".svg"):
                body, mime = state["image"], "image/svg+xml"
                if not body:
                    self.send_error(404)
                    return
            else:
                refresh = "" if state["done"] else '<meta http-equiv="refresh" content="5">'
                img = f'<img alt="手机 QQ 授权二维码" src="{path}/qr.svg">' if state["image"] else ""
                body = (f'<!doctype html><html lang="zh"><meta charset="utf-8">{refresh}'
                        '<meta name="viewport" content="width=device-width,initial-scale=1">'
                        '<title>DeepHeart · QQ 授权</title><main><h1>DeepHeart QQ 授权</h1>'
                        f'<p>{state["state"]}</p>{img}</main></html>').encode()
                mime = "text/html; charset=utf-8"
            self.send_response(200)
            for header, val in {"Content-Type": mime, "Content-Length": str(len(body)),
                                "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                                "Content-Security-Policy": "default-src 'none'; img-src 'self'; frame-ancestors 'none'"}.items():
                self.send_header(header, val)
            self.end_headers()
            self.wfile.write(body)

    def show(url):
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname != "q.qq.com":
            return
        svg = io.BytesIO()
        segno.make(url).save(svg, kind="svg", scale=6)
        view.update(state="用接收提醒的手机 QQ 扫码并授权。", image=svg.getvalue())

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"http://127.0.0.1:{server.server_port}{path}", flush=True)
    try:
        async with asyncio.timeout(1800):
            while True:
                try:
                    result = await start_onboard(on_qr_ready=show, source="DeepHeart")
                    break
                except (TimeoutError, OnboardExpiredError):
                    view.update(state="正在刷新二维码", image=b"")
            view.update(state="正在保存绑定", image=b"")
            if chat_only:
                from deepheart.scheduling.conversations import Conversations
                binding,sealed=_verified_binding(root,bot,result)
                store=Conversations(root)
                store.configure(binding,result.app_id,result.user_openid,[bot],new_binding=(bot,sealed))
            else:
                for attempt in range(4):
                    try:
                        current_account, current_plan, cursor = await asyncio.to_thread(baseline, root, bot, provider)
                        break
                    except ConnectionUnavailable:
                        if attempt == 3:
                            raise
                        await asyncio.sleep(3 * (attempt + 1))
                if current_account != account or current_plan.endpoint != plan.endpoint:
                    raise ValueError("邮箱授权已变更。")
                bind(root, bot, provider, account, current_plan, cursor, result)
        view.update(state="已开启 QQ 私聊派单。" if chat_only else "已绑定扫码的 QQ。从现在开始监听新邮件。", done=True)
        print("subscription_active", flush=True)
        await asyncio.sleep(30)
    except Exception as exc:
        view.update(state="授权未完成，请重新发起绑定。", image=b"", done=True)
        print(f"pairing_failed {type(exc).__name__}", flush=True)
        await asyncio.sleep(10)
        return 1
    finally:
        server.shutdown()
        server.server_close()
    return 0
