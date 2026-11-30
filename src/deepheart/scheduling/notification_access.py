"""Explicitly share one private recipient's notification status with a browser."""

import hashlib
import json
import re
import secrets
import time

from .notifications import Notifications


class NotificationAccess:
    command_prefix = "确认共享通知记录 "
    revoke_prefix = "解除网页通知关联 "

    def __init__(self, root):
        self.db = Notifications(root).db

    def issue(self, owner, bot):
        if not re.fullmatch(r"web:[0-9a-f]{64}", owner):
            raise PermissionError("请在当前网页发起关联。")
        code = secrets.token_urlsafe(18)
        digest = hashlib.sha256(code.encode()).hexdigest()
        with self.db.write() as con:
            now = time.time()
            con.execute("DELETE FROM notification_link_requests WHERE expires<=?", (now,))
            con.execute("""INSERT INTO notification_link_requests VALUES(?,?,?,?) ON CONFLICT(owner,bot)
                DO UPDATE SET digest=excluded.digest,expires=excluded.expires""", (owner, bot, digest, now + 600))
        return {"command": self.command_prefix + code}

    def confirm(self, inbound, code):
        digest = hashlib.sha256(code.encode()).hexdigest()
        with self.db.write() as con:
            now = time.time()
            row = con.execute("""SELECT r.owner,r.bot,i.binding,i.text FROM notification_link_requests r
                JOIN chat_inbox i ON i.id=? JOIN chat_endpoints e ON e.binding=i.binding
                WHERE r.digest=? AND r.expires>? AND i.expires>? AND i.state='new' AND e.enabled=1
                AND r.bot IN (SELECT value FROM json_each(e.bots))
                AND NOT EXISTS(SELECT 1 FROM chat_simulations x WHERE x.inbound=i.id)""",
                (inbound, digest, now, now)).fetchone()
            if row and row["text"].strip() == self.command_prefix + code:
                con.execute("INSERT OR IGNORE INTO notification_web_links VALUES(?,?,?)",
                            (row["owner"], row["bot"], row["binding"]))
                con.execute("DELETE FROM notification_link_requests WHERE digest=?", (digest,))
                reply = (f"已关联。该网页可以查看 @{row['bot']} 在本私聊的通知设置、查信状态和投递回执。"
                         f"要收回访问，可发送「{self.revoke_prefix}{row['bot']}」。")
            else:
                reply = "关联未生效。请从接收提醒的已授权私聊发送网页上最新的完整指令（10 分钟有效）。"
            return self._record_reply(con, inbound, reply)

    def revoke_from_chat(self, inbound, bot):
        with self.db.write() as con:
            row = con.execute("""SELECT i.binding,i.text FROM chat_inbox i JOIN chat_endpoints e ON e.binding=i.binding
                WHERE i.id=? AND i.state='new' AND i.expires>? AND e.enabled=1
                AND ? IN (SELECT value FROM json_each(e.bots))
                AND NOT EXISTS(SELECT 1 FROM chat_simulations x WHERE x.inbound=i.id)""",
                (inbound, time.time(), bot)).fetchone()
            reply = "请在已授权的原私聊解除关联。"
            if row and row["text"].strip() == self.revoke_prefix + bot:
                con.execute("DELETE FROM notification_web_links WHERE binding=? AND bot=?", (row["binding"], bot))
                reply = "已解除本私聊对该 Bot 的网页通知关联。"
            return self._record_reply(con, inbound, reply)

    @staticmethod
    def _record_reply(con, inbound, reply):
        # Commit the acknowledgment with the grant and keep the single-use code out of dialogue history.
        con.execute("""UPDATE chat_inbox SET text='[网页通知关联]',state='routed',route=?
            WHERE id=? AND state='new'""", (json.dumps({"notification_link_reply": reply}, ensure_ascii=False), inbound))
        saved = con.execute("SELECT json_extract(route,'$.notification_link_reply') FROM chat_inbox WHERE id=?",
                            (inbound,)).fetchone()
        return saved[0] if saved and saved[0] else reply

    def revoke(self, owner, bot):
        with self.db.write() as con:
            con.execute("DELETE FROM notification_link_requests WHERE owner=? AND bot=?", (owner, bot))
            con.execute("DELETE FROM notification_web_links WHERE owner=? AND bot=?", (owner, bot))
