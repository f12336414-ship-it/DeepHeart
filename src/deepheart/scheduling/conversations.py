"""Durable C2C inbox, route decisions and replies, scoped to the verified binding."""

import json
import re
import secrets
import time

from deepheart.scheduling.notifications import MAX_WAIT, Notifications, identity


class Conversations:
    def __init__(self, root):
        self.db = Notifications(root).db

    def configure(self, binding, app, recipient, bots, *, channel="qq", new_binding=None):
        peer = identity(channel, app, recipient)
        with self.db.write() as con:
            if new_binding:
                bot, sealed = new_binding
                con.execute(
                    """INSERT INTO bindings VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                    sealed=excluded.sealed""",
                    (binding, bot, channel, sealed),
                )
            if not con.execute(
                "SELECT 1 FROM bindings WHERE id=? AND channel=? AND length(sealed)>0", (binding, channel)
            ).fetchone():
                raise ValueError("需要有效的渠道绑定。")
            con.execute(
                """INSERT INTO chat_endpoints VALUES(?,?,?,1)
                ON CONFLICT(binding) DO UPDATE SET peer=excluded.peer,bots=excluded.bots,enabled=1""",
                (binding, peer, json.dumps(sorted(set(bots)))),
            )

    def disable(self, binding):
        with self.db.write() as con:
            con.execute(
                "UPDATE deliveries SET state='stopping' WHERE binding=? AND lane='replies' AND state='claimed'",
                (binding,),
            )
            con.execute("UPDATE chat_endpoints SET enabled=0 WHERE binding=?", (binding,))
            con.execute(
                "UPDATE chat_inbox SET state='cancelled' WHERE binding=? AND state!='done'", (binding,)
            )
            con.execute(
                "UPDATE deliveries SET state='cancelled' WHERE binding=? AND lane='replies' AND state='pending'",
                (binding,),
            )
            con.execute(
                "UPDATE bindings SET sealed=X'' WHERE id=? AND id NOT IN (SELECT binding FROM targets)",
                (binding,),
            )

    def bindings(self, bot=None):
        query = "SELECT b.*, e.enabled,e.bots FROM bindings b LEFT JOIN chat_endpoints e ON b.id=e.binding"
        with self.db.connect() as con:
            return [
                dict(r)
                for r in con.execute(
                    query
                    + (
                        " WHERE b.bot=? AND length(sealed)>0"
                        if bot
                        else " WHERE e.enabled=1 AND length(sealed)>0"
                    ),
                    (bot,) if bot else (),
                )
            ]

    def receive(self, app, recipient, platform_id, text, quoted=None, *, simulated=False,
                channel="qq", sealed_context=None):
        if not platform_id or not text.strip() or len(text) > 8000:
            return None
        with self.db.write() as con:
            now = time.time()
            ep = con.execute(
                "SELECT binding FROM chat_endpoints WHERE peer=? AND enabled=1",
                (identity(channel, app, recipient),),
            ).fetchone()
            if not ep:
                return None
            message = identity("inbound", ep["binding"], platform_id)
            inserted = con.execute(
                """INSERT OR IGNORE INTO chat_inbox(id,binding,platform_id,text,quoted,created,expires)
                VALUES(?,?,?,?,?,?,?)""",
                (message, ep["binding"], platform_id, text, quoted, now, now + MAX_WAIT),
            )
            if simulated and inserted.rowcount:
                con.execute("INSERT INTO chat_simulations(inbound) VALUES(?)", (message,))
            if inserted.rowcount and text.strip() in {"/new", "新对话"}:
                con.execute("INSERT INTO chat_dialog_starts VALUES(?,?)", (ep["binding"], now))
                con.execute("UPDATE chat_inbox SET state='routed',route=? WHERE id=?",
                            (json.dumps({"question": "已开启新对话。"}), message))
            if sealed_context and inserted.rowcount:
                con.execute("INSERT INTO chat_reply_context VALUES(?,?)", (message, sealed_context))
        return message

    def publish(self, queue):
        now = time.time()
        with self.db.write() as con:
            con.execute(
                """UPDATE chat_inbox SET state='expired',text='' WHERE expires<=?
                AND state IN ('new','routed','submitted')""",
                (now,),
            )
            con.execute("UPDATE chat_inbox SET text='' WHERE expires<=? AND text!=''", (now,))
            con.execute("DELETE FROM chat_dialog_starts WHERE started<=?", (now - MAX_WAIT,))
            con.execute("DELETE FROM chat_reply_context WHERE inbound IN "
                        "(SELECT id FROM chat_inbox WHERE expires<=?)", (now,))
            con.execute("""DELETE FROM chat_web_forms WHERE reply IN (SELECT r.id FROM chat_replies r
                        JOIN chat_inbox i ON i.id=r.inbound WHERE i.expires<=?)""", (now,))
            con.execute(
                """UPDATE chat_replies SET content='' WHERE content!='' AND id IN
                (SELECT notice FROM deliveries WHERE lane='replies' AND expires<=?)""",
                (now,),
            )
            rows = con.execute(
                """SELECT id,expires FROM chat_inbox WHERE state IN ('new','routed') AND published<=?
                ORDER BY published,created LIMIT 100""",
                (now,),
            ).fetchall()
        for row in rows:
            if queue.put(row["id"], 0, row["expires"]):
                with self.db.write() as con:
                    con.execute("UPDATE chat_inbox SET published=? WHERE id=?", (now + 15, row["id"]))

    def message(self, key):
        with self.db.connect() as con:
            row = con.execute(
                """SELECT i.*,e.bots FROM chat_inbox i
                JOIN chat_endpoints e ON i.binding=e.binding AND e.enabled=1
                WHERE i.id=? AND i.state IN ('new','routed') AND i.expires>?""",
                (key, time.time()),
            ).fetchone()
            return dict(row) if row else None

    def turns_for(self, key, *, bot=None):
        """Recent delivered dialogue, bounded by the verified peer, reset and current authorizations."""
        with self.db.connect() as con:
            rows = con.execute("""SELECT substr(old.text,1,1200) AS user, substr(r.content,1,2400) AS assistant,
                    coalesce(r.bot,json_extract(old.route,'$.entry_bot')) AS bot
                FROM chat_inbox cur JOIN chat_endpoints e ON e.binding=cur.binding AND e.enabled=1
                JOIN chat_inbox old ON old.binding=cur.binding AND old.created<cur.created
                JOIN chat_replies r ON r.inbound=old.id
                JOIN deliveries d ON d.notice=r.id AND d.binding=cur.binding AND d.lane='replies'
                WHERE cur.id=? AND old.text!='' AND r.content!='' AND old.expires>?
                AND d.state='accepted' AND d.accepted_at<=cur.created AND old.state IN ('done','submitted')
                AND coalesce(r.bot,json_extract(old.route,'$.entry_bot')) IN (SELECT value FROM json_each(e.bots))
                AND (r.bot IS NOT NULL OR r.content=json_extract(old.route,'$.question'))
                AND (? IS NULL OR ? IN (SELECT value FROM json_each(e.bots)))
                AND (? IS NULL OR
                    coalesce(r.bot,json_extract(old.route,'$.entry_bot')) IN (?,json_extract(cur.route,'$.entry_bot'))
                    OR (json_extract(cur.route,'$.entry_bot')=? AND json_extract(cur.route,'$.direct') IS NULL))
                AND old.created>=coalesce((SELECT max(started) FROM chat_dialog_starts
                    WHERE binding=cur.binding AND started<=cur.created),0)
                ORDER BY d.accepted_at DESC,d.rowid DESC LIMIT 8""", (key, time.time(), bot, bot, bot, bot, bot)).fetchall()
        return [dict(row) for row in reversed(rows)]

    def context(self, message):
        # Only use items already visible in this private chat when the user spoke.
        with self.db.connect() as con:
            query = """SELECT d.receipt,d.quote_alias,coalesce(d.accepted_at,n.created,i.created) AS seen,
                coalesce(s.bot,r.bot) AS bot,coalesce(n.id,m.ref,r.ref) AS ref,i.text AS request,m.position
                FROM deliveries d LEFT JOIN notices n ON d.lane='notifications' AND n.id=d.notice
                LEFT JOIN subscriptions s ON s.id=n.sub LEFT JOIN chat_replies r ON d.lane='replies' AND r.id=d.notice
                LEFT JOIN chat_listed_mail m ON m.reply=r.id
                LEFT JOIN chat_inbox i ON r.inbound=i.id WHERE d.binding=? AND d.state='accepted'
                AND (n.id IS NOT NULL OR r.bot IS NOT NULL)
                AND coalesce(n.created,i.created)>=coalesce((SELECT max(started) FROM chat_dialog_starts
                    WHERE binding=d.binding AND started<=?),0)
                AND coalesce(d.accepted_at,n.created,i.created)<=?"""
            args = [message["binding"], message["created"], message["created"]]
            marker = re.search(r"(?i)\bFB-([0-9a-f]{10})\b", message["text"])
            quoted = message["quoted"]
            if quoted:
                alias, _, quoted_marker = quoted.partition("\n")
                query += " AND (d.receipt=? OR d.quote_alias=? OR substr(n.id,1,10)=?)"
                args += [alias, alias, quoted_marker if re.fullmatch(r"[0-9a-f]{10}", quoted_marker) else ""]
            elif marker:
                query += " AND substr(n.id,1,10)=?"
                args += [marker[1].lower()]
            rows = con.execute(query + " ORDER BY seen DESC,d.rowid DESC,m.position LIMIT 12", args)
            result = [dict(r) for r in rows]
            if quoted or marker:
                if not result or len({r["receipt"] for r in result}) != 1:
                    return []
                for r in result:
                    r["exact"] = True
            return result

    def pin(self, key, route, *, error=None):
        with self.db.write() as con:
            con.execute(
                "UPDATE chat_inbox SET route=?,error=?,state='routed' WHERE id=? AND state='new'",
                (json.dumps(route, ensure_ascii=False), error, key),
            )
            row = con.execute("SELECT route FROM chat_inbox WHERE id=? AND state='routed'", (key,)).fetchone()
            return json.loads(row[0]) if row else None

    def submitted(self, key):
        with self.db.write() as con:
            con.execute("UPDATE chat_inbox SET state='submitted' WHERE id=? AND state='routed'", (key,))

    def outstanding(self):
        with self.db.connect() as con:
            return [
                dict(r)
                for r in con.execute("""SELECT i.id,i.binding,i.route FROM chat_inbox i
                JOIN chat_endpoints e ON i.binding=e.binding AND e.enabled=1 WHERE i.state='submitted'""")
            ]

    def acknowledge_waiting(self):
        now = time.time()
        with self.db.connect() as con:
            keys = con.execute(
                """SELECT i.id FROM chat_inbox i JOIN chat_endpoints e ON e.binding=i.binding
                WHERE e.enabled=1 AND i.state IN ('new','routed','submitted') AND i.created<=? AND i.expires>?
                AND NOT EXISTS(SELECT 1 FROM chat_replies r WHERE r.inbound=i.id)
                ORDER BY i.created LIMIT 100""",
                (now - 5, now),
            ).fetchall()
        for row in keys:
            self.reply(row["id"], "收到，正在处理。", phase="processing")

    def reply(self, key, content, bot=None, ref=None, phase="final", *, mail_source=None, web_form=False):
        now = time.time()
        rid = identity("reply", key, phase)
        with self.db.write() as con:
            row = con.execute(
                """SELECT i.binding FROM chat_inbox i JOIN chat_endpoints e ON e.binding=i.binding
                WHERE i.id=? AND e.enabled=1 AND i.expires>?
                AND (i.state IN ('routed','submitted') OR (i.state='new' AND ?='processing'))""",
                (key, now, phase),
            ).fetchone()
            if not row:
                return
            con.execute("INSERT OR IGNORE INTO chat_replies VALUES(?,?,?,?,?)", (rid, key, content, bot, ref))
            if web_form:
                con.execute("INSERT OR IGNORE INTO chat_web_forms VALUES(?,?)", (rid, secrets.token_urlsafe(32)))
            if mail_source:
                src = mail_source
                for pos, uid in enumerate(src["uids"], 1):
                    mail_ref = identity(
                        "imap", row["binding"], bot, src["provider"], src["account"], src["validity"], uid
                    )
                    con.execute(
                        "INSERT OR IGNORE INTO chat_listed_mail VALUES(?,?,?,?,?,?,?,?,?)",
                        (
                            rid,
                            pos,
                            mail_ref,
                            src["provider"],
                            src["account"],
                            src["endpoint"],
                            src["username_format"],
                            src["validity"],
                            uid,
                        ),
                    )
            con.execute(
                """INSERT OR IGNORE INTO deliveries(id,notice,binding,state,expires,next_try,lane)
                VALUES(?,?,?,'pending',?,?,'replies')""",
                (rid, rid, row["binding"], now + MAX_WAIT, now),
            )
            if phase == "final":
                con.execute(
                    "UPDATE deliveries SET state='cancelled' WHERE id=? AND state='pending'",
                    (identity("reply", key, "processing"),),
                )
                con.execute("UPDATE chat_inbox SET state='done' WHERE id=?", (key,))

    def can_open_form(self, key, token):
        with self.db.connect() as con:
            return con.execute("""SELECT 1 FROM chat_web_forms f JOIN chat_replies r ON r.id=f.reply
                JOIN chat_inbox i ON i.id=r.inbound JOIN chat_endpoints e ON e.binding=i.binding
                WHERE i.id=? AND f.token=? AND i.expires>? AND i.state='submitted' AND e.enabled=1
                AND r.bot IN (SELECT value FROM json_each(e.bots))""", (key, token, time.time())).fetchone() is not None

    def authorized(self, key, bot):
        with self.db.connect() as con:
            row = con.execute(
                """SELECT e.bots FROM chat_inbox i JOIN chat_endpoints e ON e.binding=i.binding
                WHERE i.id=? AND json_extract(i.route,'$.bot')=?
                AND e.enabled=1 AND i.expires>? AND i.state IN ('routed','submitted')""",
                (key, bot, time.time()),
            ).fetchone()
        return bool(row and bot in json.loads(row[0]))

    def mail_source(self, key, bot, ref):
        with self.db.connect() as con:
            row = con.execute(
                """SELECT s.*,n.validity AS original_validity,n.uid FROM notices n
                JOIN subscriptions s ON n.sub=s.id JOIN deliveries d ON d.notice=n.id AND d.state='accepted'
                JOIN chat_inbox i ON i.binding=d.binding AND i.id=? JOIN chat_endpoints e ON e.binding=i.binding
                WHERE n.id=? AND s.bot=? AND json_extract(i.route,'$.ref')=n.id
                    AND e.enabled=1 AND n.validity IS NOT NULL AND d.accepted_at<=i.created AND n.created>=coalesce(
                    (SELECT max(started) FROM chat_dialog_starts WHERE binding=i.binding AND started<=i.created),0)""",
                (key, ref, bot),
            ).fetchone()
            if not row:
                row = con.execute(
                    """SELECT m.provider,m.account,m.endpoint,m.username_format,
                    m.validity AS original_validity,m.uid,r.bot FROM chat_listed_mail m
                    JOIN chat_replies r ON r.id=m.reply JOIN deliveries d ON d.notice=r.id AND d.lane='replies'
                    JOIN chat_inbox prev ON prev.id=r.inbound
                    JOIN chat_inbox i ON i.binding=d.binding AND i.id=?
                    WHERE m.ref=? AND r.bot=? AND d.state='accepted' AND d.accepted_at<=i.created
                    AND prev.created>=coalesce((SELECT max(started) FROM chat_dialog_starts
                        WHERE binding=i.binding AND started<=i.created),0)
                    AND json_extract(i.route,'$.ref')=m.ref LIMIT 1""",
                    (key, ref, bot),
                ).fetchone()
        if not row or not self.authorized(key, bot):
            raise ValueError("无法定位当前私聊有权读取的那封邮件。")
        return dict(row)

    def planned_call(self, key, bot, ref):
        with self.db.connect() as con:
            row = con.execute(
                """SELECT i.route FROM chat_inbox i JOIN chat_endpoints e ON e.binding=i.binding
                WHERE i.id=? AND i.state IN ('routed','submitted') AND e.enabled=1
                AND ? IN (SELECT value FROM json_each(e.bots)) AND json_extract(i.route,'$.bot')=?
                AND json_extract(i.route,'$.ref') IS ?""",
                (key, bot, bot, ref),
            ).fetchone()
        if not row:
            raise ValueError("当前会话的派单权限或引用已变化。")
        return json.loads(row[0]).get("call")
