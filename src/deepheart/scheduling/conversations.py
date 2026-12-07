"""Durable C2C inbox, route decisions and replies, scoped to the verified binding."""

import json
import re
import secrets
import time
from pathlib import Path

from deepheart.scheduling.notifications import MAX_WAIT, Notifications, identity


MAX_DOCUMENT_PHOTOS = 8
MAX_PHOTO_BYTES = 1024 * 1024


class Conversations:
    def __init__(self, root):
        self.root = Path(root)
        self.db = Notifications(self.root).db

    def configure(self, binding, app, recipient, bots, *, channel="qq", new_binding=None):
        peer = identity(channel, app, recipient)
        allowed = json.dumps(sorted(set(bots)))
        with self.db.write() as con:
            existing = con.execute("SELECT peer FROM chat_endpoints WHERE binding=?", (binding,)).fetchone()
            if existing and existing["peer"] != peer:
                raise ValueError("已有私聊绑定不能改为其他用户。")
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
                (binding, peer, allowed),
            )
            con.execute("""DELETE FROM notification_web_links WHERE binding=?
                AND bot NOT IN (SELECT value FROM json_each(?))""", (binding, allowed))

    def disable(self, binding):
        with self.db.write() as con:
            con.execute("DELETE FROM notification_web_links WHERE binding=?", (binding,))
            con.execute(
                "UPDATE deliveries SET state='stopping' WHERE binding=? AND lane='replies' AND state IN ('sending','claimed')",
                (binding,),
            )
            con.execute("UPDATE chat_endpoints SET enabled=0 WHERE binding=?", (binding,))
            con.execute(
                "UPDATE chat_inbox SET state='cancelled' WHERE binding=? AND state!='done'", (binding,)
            )
            con.execute(
                "UPDATE deliveries SET state='cancelled' WHERE binding=? AND lane='replies' AND state IN ('pending','preparing')",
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
                channel="qq", sealed_context=None, materials=()):
        if not platform_id or not (text.strip() or materials) or len(text) > 8000:
            return None
        reset = text.strip() in {"/new", "新对话"}
        if channel == "weixin" and (simulated or (not sealed_context and (materials or reset))):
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
            if inserted.rowcount:
                con.execute("INSERT INTO chat_event_order(ref,binding,kind) VALUES(?,?,?)",
                            (message, ep["binding"], "reset" if reset else "inbound"))
            if simulated and inserted.rowcount:
                con.execute("INSERT INTO chat_simulations(inbound) VALUES(?)", (message,))
            if inserted.rowcount and reset:
                con.execute("INSERT OR IGNORE INTO chat_dialog_starts VALUES(?,?)", (ep["binding"], now))
                con.execute("UPDATE chat_inbox SET state='routed',route=? WHERE id=?",
                            (json.dumps({"question": "已开启新对话。"}), message))
            if sealed_context and inserted.rowcount:
                con.execute("INSERT INTO chat_reply_context VALUES(?,?)", (message, sealed_context))
            if materials and inserted.rowcount:
                if channel != "weixin":
                    raise ValueError("附件必须来自已验证的微信私聊。")
                photos = 0
                for pos, material in enumerate(materials):
                    name, body = material[:2]
                    con.execute("INSERT INTO chat_materials VALUES(?,?,?,?)", (message, pos, name, body))
                    photo = material[2] if len(material) == 3 else None
                    if photo is not None:
                        photos += 1
                        if (photos > MAX_DOCUMENT_PHOTOS or not isinstance(photo, bytes)
                                or not photo.startswith(b"\xff\xd8") or len(photo) > MAX_PHOTO_BYTES):
                            raise ValueError("单次最多接收 8 张已压缩的 JPEG 照片，每张不超过 1 MiB。")
                        con.execute("INSERT INTO chat_material_photos VALUES(?,?,?)", (message, pos, photo))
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
            con.execute("DELETE FROM chat_material_photos WHERE inbound IN (SELECT id FROM chat_inbox WHERE expires<=?)", (now,))
            con.execute("DELETE FROM chat_materials WHERE inbound IN (SELECT id FROM chat_inbox WHERE expires<=?)", (now,))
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
                ORDER BY published,rowid LIMIT 100""",
                (now,),
            ).fetchall()
        for row in rows:
            if queue.put(row["id"], 0, row["expires"]):
                with self.db.write() as con:
                    con.execute("UPDATE chat_inbox SET published=? WHERE id=?", (now + 15, row["id"]))

    def message(self, key):
        with self.db.connect() as con:
            row = con.execute(
                """SELECT i.*,e.bots,b.channel,
                   EXISTS(SELECT 1 FROM chat_simulations sim WHERE sim.inbound=i.id) AS simulated FROM chat_inbox i
                JOIN chat_endpoints e ON i.binding=e.binding AND e.enabled=1
                JOIN bindings b ON b.id=e.binding
                WHERE i.id=? AND i.state IN ('new','routed') AND i.expires>?""",
                (key, time.time()),
            ).fetchone()
            return dict(row) if row else None

    def current_materials(self, key):
        with self.db.connect() as con:
            return [dict(row) for row in con.execute(
                """SELECT m.name,length(m.body) AS chars,p.inbound IS NOT NULL AS has_photo
                   FROM chat_materials m JOIN chat_arrivals i ON i.id=m.inbound
                   JOIN chat_endpoints e ON e.binding=i.binding AND e.enabled=1
                   LEFT JOIN chat_material_photos p ON p.inbound=m.inbound AND p.position=m.position
                   WHERE m.inbound=? AND i.expires>? AND i.state IN ('new','routed')
                   AND i.in_current_dialog
                   ORDER BY m.position""", (key, time.time()))]

    def channel_for(self, key):
        with self.db.connect() as con:
            row = con.execute("SELECT b.channel FROM chat_inbox i JOIN bindings b ON b.id=i.binding WHERE i.id=?",
                              (key,)).fetchone()
            return row[0] if row else None

    def document_authorized(self, key, bot):
        with self.db.connect() as con:
            return con.execute("""SELECT 1 FROM chat_file_scope WHERE id=? AND recipient=?
                AND state IN ('routed','submitted') AND expires>?""", (key, bot, time.time())).fetchone() is not None

    def document_inputs(self, key, bot):
        """Use scoped materials for platform turns and only the current prompt for QQ simulations."""
        with self.db.connect() as con:
            now = time.time()
            rows = con.execute("""SELECT i.text, m.name, m.body, old.id, p.jpeg
                FROM chat_file_scope cur JOIN chat_file_scope old
                ON old.binding=cur.binding AND old.recipient=cur.recipient AND old.turn_order<=cur.turn_order
                AND (cur.id=old.id OR (NOT cur.simulated AND NOT old.simulated))
                JOIN chat_inbox i ON i.id=old.id
                LEFT JOIN chat_materials m ON m.inbound=old.id
                LEFT JOIN chat_material_photos p ON p.inbound=m.inbound AND p.position=m.position
                WHERE cur.id=? AND cur.recipient=? AND cur.state IN ('routed','submitted')
                AND cur.expires>? AND old.expires>? ORDER BY old.turn_order,m.position""", (key, bot, now, now))
            inputs = []
            size = photos = 0
            previous = None
            for row in rows:
                if row["id"] != previous and row["text"]:
                    inputs.append({"message":row["text"]})
                    size += len(row["text"])
                previous = row["id"]
                if row["name"]:
                    source = {"source": row["name"], "text": row["body"]}
                    if row["jpeg"] is not None:
                        photos += 1
                        if photos > MAX_DOCUMENT_PHOTOS:
                            raise ValueError("本轮超过 8 张需识别的照片，请新开对话并选择最相关的照片。")
                        source["photo_jpeg"] = row["jpeg"]
                    inputs.append(source)
                    size += len(row["body"])
                if size > 70000:
                    raise ValueError("本轮材料超过 7 万字，请新开对话，按主题分批整理。")
            return inputs

    def last_document_output(self, key: str, bot: str) -> tuple[str, str] | None:
        """Resolve a previously delivered file for an authenticated follow-up from this recipient."""
        now = time.time()
        with self.db.connect() as con:
            row = con.execute("""SELECT old.id, f.artifact
                FROM chat_file_scope cur JOIN chat_file_scope old
                  ON old.binding=cur.binding AND old.recipient=cur.recipient AND old.turn_order<cur.turn_order
                JOIN chat_replies r ON r.inbound=old.id AND r.bot=old.recipient
                JOIN chat_reply_files f ON f.reply=r.id
                JOIN delivery_receipts d ON d.notice=r.id AND d.binding=cur.binding AND d.lane='replies'
                WHERE cur.id=? AND cur.recipient=? AND NOT cur.simulated AND cur.state IN ('routed','submitted')
                  AND old.state='done' AND cur.expires>? AND old.expires>?
                  AND d.state='accepted' AND d.accepted_at IS NOT NULL
                  AND (d.ordered,d.order_value)<(cur.ordered,cur.order_value)
                ORDER BY d.ordered DESC,d.order_value DESC,old.turn_order DESC LIMIT 1""",
                              (key, bot, now, now)).fetchone()
        return (row[0], row[1]) if row else None

    def turns_for(self, key, *, bot=None):
        """Recent delivered dialogue, bounded by the verified peer, reset and current authorizations."""
        with self.db.connect() as con:
            rows = con.execute("""SELECT substr(old.text,1,1200) AS user, substr(r.content,1,2400) AS assistant,
                    coalesce(r.bot,json_extract(old.route,'$.entry_bot')) AS bot
                FROM chat_inbox cur JOIN chat_endpoints e ON e.binding=cur.binding AND e.enabled=1
                JOIN chat_inbox old ON old.binding=cur.binding
                JOIN chat_replies r ON r.inbound=old.id
                JOIN delivery_receipts d ON d.notice=r.id AND d.lane='replies'
                JOIN chat_visible_deliveries v ON v.inbound=cur.id AND v.delivery=d.id
                WHERE cur.id=? AND old.text!='' AND r.content!='' AND old.expires>?
                AND old.state IN ('done','submitted')
                AND coalesce(r.bot,json_extract(old.route,'$.entry_bot')) IN (SELECT value FROM json_each(e.bots))
                AND (r.bot IS NOT NULL OR r.content=json_extract(old.route,'$.question'))
                AND (? IS NULL OR ? IN (SELECT value FROM json_each(e.bots)))
                AND (? IS NULL OR
                    coalesce(r.bot,json_extract(old.route,'$.entry_bot')) IN (?,json_extract(cur.route,'$.entry_bot'))
                    OR (json_extract(cur.route,'$.entry_bot')=? AND json_extract(cur.route,'$.direct') IS NULL))
                ORDER BY d.ordered DESC,d.order_value DESC,r.rowid DESC LIMIT 8""",
                (key, time.time(), bot, bot, bot, bot, bot)).fetchall()
        return [dict(row) for row in reversed(rows)]

    def context(self, message):
        # Only use items already visible in this private chat when the user spoke.
        with self.db.connect() as con:
            query = """SELECT d.receipt,d.quote_alias,coalesce(d.accepted_at,n.created,i.created) AS seen,
                coalesce(s.bot,r.bot) AS bot,coalesce(n.id,m.ref,r.ref) AS ref,i.text AS request,m.position
                FROM chat_visible_deliveries v JOIN delivery_receipts d ON d.id=v.delivery
                LEFT JOIN notices n ON d.lane='notifications' AND n.id=d.notice
                LEFT JOIN subscriptions s ON s.id=n.sub LEFT JOIN chat_replies r ON d.lane='replies' AND r.id=d.notice
                LEFT JOIN chat_listed_mail m ON m.reply=r.id
                LEFT JOIN chat_inbox i ON r.inbound=i.id WHERE v.inbound=? AND d.binding=?
                AND (n.id IS NOT NULL OR r.bot IS NOT NULL)"""
            args = [message["id"], message["binding"]]
            marker = re.search(r"(?i)\bFB-([0-9a-f]{10})\b", message["text"])
            quoted = message["quoted"]
            if quoted:
                alias, _, quoted_marker = quoted.partition("\n")
                query += " AND (d.receipt=? OR d.quote_alias=? OR substr(n.id,1,10)=?)"
                args += [alias, alias, quoted_marker if re.fullmatch(r"[0-9a-f]{10}", quoted_marker) else ""]
            elif marker:
                query += " AND substr(n.id,1,10)=?"
                args += [marker[1].lower()]
            rows = con.execute(query + " ORDER BY d.ordered DESC,d.order_value DESC,d.id,m.position LIMIT 12", args)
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
                for r in con.execute("""SELECT i.id,i.binding,i.route,i.text FROM chat_inbox i
                JOIN chat_endpoints e ON i.binding=e.binding AND e.enabled=1 WHERE i.state='submitted'""")
            ]

    def reply(self, key, content, bot=None, ref=None, phase="final", *, mail_source=None, web_form=False, file_artifact=None):
        now = time.time()
        rid = identity("reply", key, phase)
        with self.db.write() as con:
            row = con.execute(
                """SELECT i.binding,i.expires FROM chat_inbox i JOIN chat_endpoints e ON e.binding=i.binding
                WHERE i.id=? AND e.enabled=1 AND i.expires>?
                AND (i.state IN ('routed','submitted') OR (i.state='new' AND ?='processing'))""",
                (key, now, phase),
            ).fetchone()
            if not row:
                return
            con.execute("INSERT OR IGNORE INTO chat_replies VALUES(?,?,?,?,?)", (rid, key, content, bot, ref))
            if file_artifact:
                con.execute("INSERT OR IGNORE INTO chat_reply_files VALUES(?,?)", (rid, file_artifact))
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
                VALUES(?,?,?,'pending',?,0,'replies')""",
                (rid, rid, row["binding"], row["expires"] if file_artifact else now + MAX_WAIT),
            )
            if phase == "final":
                con.execute(
                    "UPDATE deliveries SET state='cancelled' WHERE id=? AND state IN ('pending','preparing')",
                    (identity("reply", key, "processing"),),
                )
                con.execute("UPDATE chat_inbox SET state='done' WHERE id=?", (key,))

    def finish_silently(self, key: str) -> None:
        with self.db.write() as con:
            con.execute(
                "UPDATE deliveries SET state='cancelled' WHERE id=? AND state IN ('pending','preparing')",
                (identity("reply", key, "processing"),),
            )
            con.execute(
                "UPDATE chat_inbox SET state='done' WHERE id=? AND state IN ('new','routed','submitted')",
                (key,),
            )

    def can_open_form(self, key, token, version):
        with self.db.connect() as con:
            return con.execute("""SELECT 1 FROM chat_web_forms f JOIN chat_replies r ON r.id=f.reply
                JOIN chat_inbox i ON i.id=r.inbound JOIN chat_endpoints e ON e.binding=i.binding
                WHERE i.id=? AND f.token=? AND r.id=? AND i.expires>? AND i.state='submitted' AND e.enabled=1
                AND r.bot IN (SELECT value FROM json_each(e.bots))""",
                (key, token, identity("reply", key, f"pause-{version}"), time.time())).fetchone() is not None

    def visible_install_requests(self, key, *, submitted_copy=False):
        """Only an authenticated message may approve a prompt previously delivered to this peer."""
        # SQLite serializes inbox inserts and platform receipts in this database. Wall time
        # enforces retention, but equal timestamps or clock adjustments cannot establish consent.
        with self.db.connect() as con:
            return [dict(row) for row in con.execute("""
                SELECT i.id AS original, r.id AS reply, r.bot FROM chat_inbox cur
                JOIN chat_endpoints e ON e.binding=cur.binding AND e.enabled=1
                JOIN chat_inbox i ON i.binding=cur.binding AND i.rowid<cur.rowid AND i.state='submitted'
                JOIN chat_replies r ON r.inbound=i.id AND r.bot=json_extract(i.route,'$.bot')
                JOIN delivery_receipts d ON d.notice=r.id AND d.binding=i.binding AND d.lane='replies'
                JOIN chat_visible_deliveries v ON v.delivery=d.id AND v.inbound=cur.id
                WHERE cur.id=:key AND (cur.state IN ('new','routed') OR (:copy AND cur.state='submitted'))
                AND i.expires>:now AND cur.expires>:now AND d.expires>:now
                AND r.bot IN (SELECT value FROM json_each(e.bots))
                AND (coalesce(cur.quoted,'')='' OR
                     substr(cur.quoted,1,instr(cur.quoted||char(10),char(10))-1) IN (d.receipt,d.quote_alias))
                AND NOT EXISTS(SELECT 1 FROM chat_simulations WHERE inbound=cur.id)
                AND (NOT :copy OR NOT EXISTS(SELECT 1 FROM chat_resets cut
                     WHERE cut.binding=i.binding AND cut.turn_order>i.rowid))
                ORDER BY d.ordered DESC,d.order_value DESC,r.rowid DESC
            """, {"key": key, "copy": submitted_copy, "now": time.time()})]

    def latest_visible_bot(self, key: str) -> str | None:
        """Return the bot that sent the most recent visible delivered reply before ``key``."""
        now = time.time()
        with self.db.connect() as con:
            row = con.execute(
                """SELECT r.bot FROM chat_inbox cur
                   JOIN chat_endpoints e ON e.binding=cur.binding AND e.enabled=1
                   JOIN chat_visible_deliveries v ON v.inbound=cur.id
                   JOIN delivery_receipts d ON d.id=v.delivery AND d.binding=cur.binding AND d.lane='replies'
                   JOIN chat_replies r ON r.id=d.notice
                   WHERE cur.id=? AND cur.expires>? AND d.expires>?
                     AND r.bot IS NOT NULL
                     AND r.bot IN (SELECT value FROM json_each(e.bots))
                   ORDER BY d.ordered DESC, d.order_value DESC, r.rowid DESC LIMIT 1""",
                (key, now, now),
            ).fetchone()
            return row["bot"] if row else None

    def authorized(self, key, bot):
        return self.authorized_binding(key, bot) is not None

    @staticmethod
    def _specialist_request(con, key, entry, specialist):
        return con.execute("""SELECT i.binding,i.route,e.bots FROM chat_arrivals i
            JOIN chat_endpoints e ON e.binding=i.binding AND e.enabled=1
            WHERE i.id=? AND i.state IN ('routed','submitted') AND i.expires>?
              AND json_extract(i.route,'$.entry_bot')=? AND ? IN (SELECT value FROM json_each(e.bots))
              AND json_extract(i.route,'$.bot') IN (?,?) AND json_extract(i.route,'$.direct') IS NULL
              AND json_extract(i.route,'$.ref') IS NULL AND json_extract(i.route,'$.call.recipient.bot_id')=?
              AND i.in_current_dialog
            """, (key, time.time(), entry, entry, entry, specialist, specialist)).fetchone()

    def specialist_binding(self, key, entry, specialist):
        with self.db.connect() as con:
            row = self._specialist_request(con, key, entry, specialist)
            return row["binding"] if row else None

    def assign_specialist(self, key, entry, specialist, binding):
        """Grant a confirmed private recipient only on the binding which requested it."""
        with self.db.write() as con:
            row = self._specialist_request(con, key, entry, specialist)
            if not row or row["binding"] != binding:
                raise ValueError("私聊绑定或会话已变化。")
            bots, route = json.loads(row["bots"]), json.loads(row["route"])
            if route["bot"] == specialist:
                if specialist not in bots:
                    raise ValueError("专用助手的私聊授权已撤销。")
                return
            if specialist not in bots:
                con.execute("UPDATE chat_endpoints SET bots=? WHERE binding=?",
                            (json.dumps([*bots, specialist]), binding))
            route["bot"] = specialist
            con.execute("UPDATE chat_inbox SET route=? WHERE id=?", (json.dumps(route, ensure_ascii=False), key))

    def authorized_binding(self, key, bot, *, distinguish_simulation=False):
        with self.db.connect() as con:
            return self.authorized_binding_in(con, key, bot, distinguish_simulation=distinguish_simulation)

    @staticmethod
    def authorized_binding_in(con, key, bot, *, distinguish_simulation=False):
        row = con.execute(
            """SELECT i.binding, EXISTS(SELECT 1 FROM chat_simulations s WHERE s.inbound=i.id) AS simulated
                FROM chat_inbox i JOIN chat_endpoints e ON e.binding=i.binding
                WHERE i.id=? AND json_extract(i.route,'$.bot')=?
                AND ? IN (SELECT value FROM json_each(e.bots))
                AND e.enabled=1 AND i.expires>? AND i.state IN ('routed','submitted')""",
            (key, bot, bot, time.time()),
        ).fetchone()
        if row and row["simulated"] and distinguish_simulation:
            return "simulation:" + row["binding"]
        return row[0] if row else None

    def mail_source(self, key, bot, ref):
        with self.db.connect() as con:
            row = con.execute(
                """SELECT s.*,n.validity AS original_validity,n.uid FROM notices n
                JOIN subscriptions s ON n.sub=s.id JOIN deliveries d ON d.notice=n.id
                JOIN chat_visible_deliveries v ON v.delivery=d.id
                JOIN chat_inbox i ON i.binding=d.binding AND i.id=? JOIN chat_endpoints e ON e.binding=i.binding
                WHERE n.id=? AND s.bot=? AND json_extract(i.route,'$.ref')=n.id
                    AND e.enabled=1 AND n.validity IS NOT NULL AND v.inbound=i.id""",
                (key, ref, bot),
            ).fetchone()
            if not row:
                row = con.execute(
                    """SELECT m.provider,m.account,m.endpoint,m.username_format,
                    m.validity AS original_validity,m.uid,r.bot FROM chat_listed_mail m
                    JOIN chat_replies r ON r.id=m.reply JOIN deliveries d ON d.notice=r.id AND d.lane='replies'
                    JOIN chat_visible_deliveries v ON v.delivery=d.id
                    JOIN chat_inbox i ON i.binding=d.binding AND i.id=?
                    WHERE m.ref=? AND r.bot=? AND v.inbound=i.id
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

    def grant_bot(self, binding: str, bot_id: str) -> bool:
        """Allow an additional bot to serve an already-enabled private endpoint."""
        with self.db.write() as con:
            row = con.execute(
                "SELECT bots FROM chat_endpoints WHERE binding=? AND enabled=1",
                (binding,),
            ).fetchone()
            if row is None:
                return False
            bots = json.loads(row["bots"])
            if bot_id not in bots:
                bots.append(bot_id)
                con.execute("UPDATE chat_endpoints SET bots=? WHERE binding=?", (json.dumps(bots), binding))
            return True

    def grant_bot_for_inbound(self, key: str, bot_id: str) -> tuple[str, str] | None:
        """Grant ``bot_id`` on the private channel binding that received ``key``."""
        with self.db.connect() as con:
            row = con.execute(
                """SELECT i.binding, b.channel FROM chat_inbox i
                   JOIN bindings b ON b.id = i.binding
                   JOIN chat_endpoints e ON e.binding = i.binding
                   WHERE i.id = ? AND e.enabled = 1 AND length(b.sealed) > 0""",
                (key,),
            ).fetchone()
        if row is None:
            return None
        if not self.grant_bot(row["binding"], bot_id):
            return None
        return row["binding"], row["channel"]

    def grant_bot_on_enabled_endpoints(self, bot_id: str, *, channels: tuple[str, ...] = ("qq", "weixin")) -> list[str]:
        """Authorize ``bot_id`` on every enabled private endpoint for the given channels."""
        clean_bot = str(bot_id or "").strip()
        if not clean_bot or not channels:
            return []
        placeholders = ",".join("?" for _ in channels)
        updated: list[str] = []
        with self.db.write() as con:
            rows = con.execute(
                f"""SELECT e.binding, e.bots
                    FROM chat_endpoints e
                    JOIN bindings b ON b.id = e.binding
                    WHERE e.enabled = 1 AND length(b.sealed) > 0 AND b.channel IN ({placeholders})""",
                tuple(channels),
            ).fetchall()
            for row in rows:
                bots = json.loads(row["bots"])
                if clean_bot not in bots:
                    bots.append(clean_bot)
                    con.execute("UPDATE chat_endpoints SET bots=? WHERE binding=?", (json.dumps(bots), row["binding"]))
                updated.append(str(row["binding"]))
        return updated

    def revoke_bot_from_all_endpoints(self, bot_id: str) -> int:
        """Remove ``bot_id`` from all private endpoint allowlists and web link grants."""
        clean_bot = str(bot_id or "").strip()
        if not clean_bot:
            return 0
        changed = 0
        with self.db.write() as con:
            rows = con.execute("SELECT binding, bots FROM chat_endpoints").fetchall()
            for row in rows:
                bots = json.loads(row["bots"])
                if clean_bot in bots:
                    filtered = [b for b in bots if b != clean_bot]
                    con.execute(
                        "UPDATE chat_endpoints SET bots=? WHERE binding=?",
                        (json.dumps(filtered), row["binding"]),
                    )
                    changed += 1
            con.execute("DELETE FROM notification_web_links WHERE bot=?", (clean_bot,))
        return changed

    def binding_channel(self, binding: str) -> str | None:
        with self.db.connect() as con:
            row = con.execute(
                "SELECT channel FROM bindings WHERE id=? AND length(sealed)>0",
                (binding,),
            ).fetchone()
            return row["channel"] if row is not None else None

    def default_qq_binding(self) -> str | None:
        """Return the enabled QQ binding for proactive host notifications, if configured."""
        with self.db.connect() as con:
            row = con.execute(
                """SELECT b.id FROM bindings b
                   JOIN chat_endpoints e ON e.binding = b.id
                   WHERE b.channel = 'qq' AND e.enabled = 1 AND length(b.sealed) > 0
                   ORDER BY b.rowid DESC LIMIT 1"""
            ).fetchone()
            return row["id"] if row is not None else None

    def latest_bot_confirm(self, key: str, max_age: float = 900.0) -> dict | None:
        """Return pending multi-bot disambiguation metadata from the immediately prior message, if any."""
        with self.db.connect() as con:
            cur = con.execute("SELECT binding, created FROM chat_inbox WHERE id=?", (key,)).fetchone()
            if not cur:
                return None
            prev = con.execute(
                """SELECT route FROM chat_inbox
                   WHERE binding=? AND id!=? AND created<=? AND created>=?
                   ORDER BY created DESC, rowid DESC LIMIT 1""",
                (cur["binding"], key, cur["created"], cur["created"] - max_age),
            ).fetchone()
            if not prev or not prev["route"]:
                return None
            try:
                data = json.loads(prev["route"])
            except ValueError:
                return None
            confirm = data.get("bot_confirm")
            if isinstance(confirm, dict) and isinstance(confirm.get("candidates"), list) and confirm.get("request"):
                return confirm
            return None

    def latest_confirmed_bot_route(self, key: str, max_age: float = 120.0) -> dict | None:
        """Return the most recent prior message within max_age that already resolved a bot_confirm choice."""
        with self.db.connect() as con:
            cur = con.execute("SELECT binding, created FROM chat_inbox WHERE id=?", (key,)).fetchone()
            if not cur:
                return None
            rows = con.execute(
                """SELECT id, route FROM chat_inbox
                   WHERE binding=? AND id!=? AND created<=? AND created>=?
                   ORDER BY created DESC, rowid DESC LIMIT 3""",
                (cur["binding"], key, cur["created"], cur["created"] - max_age),
            ).fetchall()
        for row in rows:
            if not row["route"]:
                continue
            try:
                data = json.loads(row["route"])
            except ValueError:
                continue
            if isinstance(data, dict) and data.get("confirmed_request") and data.get("bot"):
                return {
                    "inbound_id": str(row["id"]),
                    "bot": str(data["bot"]),
                    "confirmed_request": str(data["confirmed_request"]),
                }
        return None

    def pending_web_form_for_bot(self, key: str, bot_id: str) -> dict | None:
        """Return the latest active authorization form token sent by ``bot_id`` in the same chat."""
        now = time.time()
        with self.db.connect() as con:
            row = con.execute(
                """SELECT i.id AS task_id, f.token AS token, r.content AS content
                   FROM chat_inbox cur
                   JOIN chat_endpoints e ON e.binding = cur.binding AND e.enabled = 1
                   JOIN chat_inbox i ON i.binding = cur.binding
                   JOIN chat_replies r ON r.inbound = i.id
                   JOIN chat_web_forms f ON f.reply = r.id
                   WHERE cur.id = ?
                     AND r.bot = ?
                     AND i.state = 'submitted'
                     AND i.expires > ?
                     AND r.bot IN (SELECT value FROM json_each(e.bots))
                   ORDER BY r.rowid DESC
                   LIMIT 1""",
                (key, bot_id, now),
            ).fetchone()
        if row is None:
            return None
        return {
            "task_id": str(row["task_id"]),
            "token": str(row["token"]),
            "content": str(row["content"] or ""),
        }

    def recent_proactive_messages(self, key: str, *, within_seconds: float = 7200.0, limit: int = 3) -> list[dict]:
        """Return recent proactive heartbeat deliveries shown in the same chat before ``key``."""
        with self.db.connect() as con:
            cur = con.execute("SELECT binding, created FROM chat_inbox WHERE id=?", (key,)).fetchone()
            if not cur:
                return []
            min_ts = float(cur["created"]) - max(60.0, float(within_seconds))
            latest_reply_row = con.execute(
                """SELECT MAX(coalesce(d.accepted_at, i.created)) AS latest_reply_at
                   FROM deliveries d
                   JOIN chat_replies r ON r.id = d.notice
                   JOIN chat_inbox i ON i.id = r.inbound
                   WHERE d.binding = ? AND d.lane = 'replies' AND d.state = 'accepted'
                     AND coalesce(d.accepted_at, i.created) <= ?""",
                (cur["binding"], float(cur["created"])),
            ).fetchone()
            latest_reply_at = (
                float(latest_reply_row["latest_reply_at"])
                if latest_reply_row is not None and latest_reply_row["latest_reply_at"] is not None
                else None
            )
            params: list = [cur["binding"], float(cur["created"]), min_ts]
            after_reply_clause = ""
            if latest_reply_at is not None:
                after_reply_clause = " AND coalesce(d.accepted_at, n.created) > ?"
                params.append(latest_reply_at)
            params.append(max(1, int(limit)))
            rows = con.execute(
                f"""SELECT n.sub AS sub, coalesce(d.accepted_at, n.created) AS sent_at
                    FROM deliveries d
                    JOIN notices n ON n.id = d.notice
                    WHERE d.binding = ? AND d.lane = 'notifications' AND d.state = 'accepted'
                      AND n.sub LIKE 'heartbeat:%'
                      AND coalesce(d.accepted_at, n.created) <= ?
                      AND coalesce(d.accepted_at, n.created) >= ?{after_reply_clause}
                    ORDER BY coalesce(d.accepted_at, n.created) DESC, d.rowid DESC
                    LIMIT ?""",
                params,
            ).fetchall()
        if not rows or not (self.root / "muse.sqlite").is_file():
            return []
        from deepheart.scheduling.muse_store import MuseStore

        muse = MuseStore(self.root)
        activities_cache: dict[str, list[dict]] = {}
        out: list[dict] = []
        for row in rows:
            hb_id = str(row["sub"]).removeprefix("heartbeat:")
            hb = muse.get_heartbeat(hb_id)
            if not hb:
                continue
            bot_id = str(hb["bot_id"])
            sent_at = float(row["sent_at"])
            acts = activities_cache.setdefault(bot_id, muse.recent_activities(bot_id, limit=6))
            matched_summary = ""
            best_delta = 180.0
            for act in acts:
                delta = abs(float(act.get("created_at") or 0.0) - sent_at)
                if delta <= best_delta and act.get("summary"):
                    best_delta = delta
                    matched_summary = str(act["summary"])
            summary = matched_summary or str(hb.get("last_summary") or "")
            if summary:
                out.append({"bot": bot_id, "sent_at": sent_at, "summary": summary[:600]})
        return out
