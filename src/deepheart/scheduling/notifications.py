"""Durable inbox cursors and a per-recipient notification outbox."""

import hashlib
import json
import time
from pathlib import Path

from deepheart.runtime.storage.store import _SQLite

MAX_WAIT = 15 * 24 * 60 * 60
DELIVERY_LEASE = 180


def identity(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True).encode()).hexdigest()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS bindings(
 id TEXT PRIMARY KEY, bot TEXT NOT NULL, channel TEXT NOT NULL, sealed BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS subscriptions(
 id TEXT PRIMARY KEY, bot TEXT NOT NULL, provider TEXT NOT NULL, account TEXT NOT NULL,
 endpoint TEXT NOT NULL, username_format TEXT NOT NULL, validity INTEGER NOT NULL,
 last_uid INTEGER NOT NULL, retention INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1,
 error TEXT, checked REAL);
CREATE TABLE IF NOT EXISTS targets(sub TEXT NOT NULL, binding TEXT NOT NULL,
 validity INTEGER NOT NULL, after_uid INTEGER NOT NULL, PRIMARY KEY(sub,binding));
CREATE TABLE IF NOT EXISTS subscription_accounts(
 sub TEXT PRIMARY KEY REFERENCES subscriptions(id), binding TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS subscription_generations(
 sub TEXT PRIMARY KEY REFERENCES subscriptions(id), generation INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS notices(id TEXT PRIMARY KEY, sub TEXT NOT NULL, uid INTEGER NOT NULL,
 created REAL NOT NULL, content TEXT NOT NULL,validity INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS deliveries(
 id TEXT PRIMARY KEY, notice TEXT NOT NULL, binding TEXT NOT NULL, state TEXT NOT NULL,
 expires REAL NOT NULL, next_try REAL NOT NULL, attempt INTEGER NOT NULL DEFAULT 0,
 claimed REAL, receipt TEXT, error TEXT, published REAL NOT NULL DEFAULT 0,
 lane TEXT NOT NULL DEFAULT 'notifications', accepted_at REAL, quote_alias TEXT);
CREATE INDEX IF NOT EXISTS delivery_due ON deliveries(state,next_try);
CREATE INDEX IF NOT EXISTS delivery_by_notice_state ON deliveries(notice,state);
CREATE INDEX IF NOT EXISTS notices_with_content ON notices(id) WHERE content!='';
CREATE INDEX IF NOT EXISTS notices_by_scan ON notices(sub,created);
CREATE TABLE IF NOT EXISTS chat_endpoints(
 binding TEXT PRIMARY KEY REFERENCES bindings(id), peer TEXT UNIQUE NOT NULL, bots TEXT NOT NULL, enabled INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS notification_link_requests(
 owner TEXT NOT NULL, bot TEXT NOT NULL, digest TEXT NOT NULL UNIQUE, expires REAL NOT NULL,
 PRIMARY KEY(owner,bot));
CREATE TABLE IF NOT EXISTS notification_web_links(
 owner TEXT NOT NULL, bot TEXT NOT NULL, binding TEXT NOT NULL REFERENCES chat_endpoints(binding),
 PRIMARY KEY(owner,bot,binding));
CREATE TABLE IF NOT EXISTS chat_inbox(
 id TEXT PRIMARY KEY, binding TEXT NOT NULL, platform_id TEXT NOT NULL, text TEXT NOT NULL, quoted TEXT,
 created REAL NOT NULL, expires REAL NOT NULL, state TEXT NOT NULL DEFAULT 'new', route TEXT,
 published REAL NOT NULL DEFAULT 0, error TEXT, UNIQUE(binding,platform_id));
CREATE INDEX IF NOT EXISTS chat_due ON chat_inbox(state,published);
CREATE TABLE IF NOT EXISTS chat_simulations(inbound TEXT PRIMARY KEY REFERENCES chat_inbox(id));
CREATE TABLE IF NOT EXISTS chat_dialog_starts(
 binding TEXT NOT NULL REFERENCES bindings(id), started REAL NOT NULL,
 PRIMARY KEY(binding,started));
CREATE TABLE IF NOT EXISTS chat_event_order(
 position INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT UNIQUE NOT NULL, binding TEXT NOT NULL,
 kind TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS chat_reset_order ON chat_event_order(binding,position) WHERE kind='reset';
CREATE TRIGGER IF NOT EXISTS chat_receipt_order AFTER UPDATE OF state ON deliveries
WHEN NEW.state='accepted' AND OLD.state!='accepted'
BEGIN
 INSERT INTO chat_event_order(ref,binding,kind) VALUES(NEW.id,NEW.binding,'receipt');
END;
CREATE TRIGGER IF NOT EXISTS chat_notice_order AFTER INSERT ON notices
BEGIN INSERT INTO chat_event_order(ref,binding,kind) VALUES(NEW.id,'','notice'); END;
CREATE TRIGGER IF NOT EXISTS chat_forget_notice AFTER DELETE ON notices
BEGIN DELETE FROM chat_event_order WHERE ref=OLD.id; END;
CREATE TRIGGER IF NOT EXISTS chat_forget_arrival AFTER DELETE ON chat_inbox
BEGIN DELETE FROM chat_event_order WHERE ref=OLD.id; END;
CREATE TRIGGER IF NOT EXISTS chat_forget_receipt AFTER DELETE ON deliveries
BEGIN DELETE FROM chat_event_order WHERE ref=OLD.id; END;
CREATE TABLE IF NOT EXISTS chat_reply_context(inbound TEXT PRIMARY KEY REFERENCES chat_inbox(id), sealed BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS chat_poll_cursors(binding TEXT PRIMARY KEY REFERENCES bindings(id), cursor TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chat_materials(
 inbound TEXT NOT NULL REFERENCES chat_inbox(id), position INTEGER NOT NULL, name TEXT NOT NULL, body TEXT NOT NULL,
 PRIMARY KEY(inbound,position));
CREATE TABLE IF NOT EXISTS chat_material_photos(
 inbound TEXT NOT NULL, position INTEGER NOT NULL, jpeg BLOB NOT NULL,
 PRIMARY KEY(inbound,position),
 FOREIGN KEY(inbound,position) REFERENCES chat_materials(inbound,position) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS chat_replies(
 id TEXT PRIMARY KEY, inbound TEXT NOT NULL, content TEXT NOT NULL, bot TEXT, ref TEXT);
CREATE TABLE IF NOT EXISTS chat_reply_files(
 reply TEXT PRIMARY KEY REFERENCES chat_replies(id), artifact TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS chat_replies_by_inbound ON chat_replies(inbound);
CREATE TABLE IF NOT EXISTS chat_web_forms(
 reply TEXT PRIMARY KEY REFERENCES chat_replies(id), token TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS chat_listed_mail(
 reply TEXT NOT NULL REFERENCES chat_replies(id), position INTEGER NOT NULL, ref TEXT NOT NULL,
 provider TEXT NOT NULL, account TEXT NOT NULL, endpoint TEXT NOT NULL, username_format TEXT NOT NULL,
 validity INTEGER NOT NULL, uid INTEGER NOT NULL, PRIMARY KEY(reply,position));
CREATE INDEX IF NOT EXISTS chat_listed_mail_by_ref ON chat_listed_mail(ref);
CREATE INDEX IF NOT EXISTS chat_inbox_binding_time ON chat_inbox(binding,created);
CREATE INDEX IF NOT EXISTS chat_delivery_by_peer ON deliveries(binding) WHERE state='accepted';
CREATE VIEW IF NOT EXISTS chat_resets AS
 SELECT e.binding,i.rowid AS turn_order,1 AS ordered,e.position AS order_value
 FROM chat_event_order e JOIN chat_inbox i ON i.id=e.ref WHERE e.kind='reset'
 UNION ALL
 SELECT s.binding,i.rowid,0,s.started FROM chat_dialog_starts s
 JOIN chat_inbox i ON i.binding=s.binding AND i.created=s.started
 WHERE NOT EXISTS(SELECT 1 FROM chat_event_order e WHERE e.ref=i.id)
 AND json_extract(i.route,'$.question')='已开启新对话。';
CREATE VIEW IF NOT EXISTS chat_arrivals AS
 SELECT i.*,i.rowid AS turn_order,e.position,e.position IS NOT NULL AS ordered,
        coalesce(e.position,i.created) AS order_value,
        coalesce((SELECT max(c.turn_order) FROM chat_resets c
                  WHERE c.binding=i.binding AND c.turn_order<=i.rowid),0) AS dialog_start,
        NOT EXISTS(SELECT 1 FROM chat_resets c WHERE c.binding=i.binding AND c.turn_order>i.rowid) AS in_current_dialog
 FROM chat_inbox i LEFT JOIN chat_event_order e ON e.ref=i.id;
CREATE VIEW IF NOT EXISTS delivery_receipts AS
 SELECT d.*,e.position,e.position IS NOT NULL AS ordered,coalesce(e.position,d.accepted_at) AS order_value
 FROM deliveries d LEFT JOIN chat_event_order e ON e.ref=d.id;
CREATE VIEW IF NOT EXISTS chat_visible_deliveries AS
 SELECT cur.id AS inbound,d.id AS delivery
 FROM chat_arrivals cur JOIN delivery_receipts d ON d.binding=cur.binding
 LEFT JOIN chat_replies r ON d.lane='replies' AND r.id=d.notice
 LEFT JOIN chat_inbox original ON original.id=r.inbound AND original.binding=cur.binding
 LEFT JOIN notices n ON d.lane='notifications' AND n.id=d.notice
 LEFT JOIN chat_event_order issued ON issued.ref=n.id
 LEFT JOIN chat_resets cut ON cut.turn_order=cur.dialog_start AND cut.binding=cur.binding
 WHERE d.state='accepted' AND d.accepted_at IS NOT NULL AND (d.ordered,d.order_value)<(cur.ordered,cur.order_value)
 AND ((original.rowid>=cur.dialog_start AND original.rowid<cur.turn_order) OR (n.id IS NOT NULL AND
      (cut.turn_order IS NULL OR (issued.position IS NOT NULL,coalesce(issued.position,n.created))>(cut.ordered,cut.order_value))));
CREATE VIEW IF NOT EXISTS chat_file_scope AS
 SELECT i.id,i.binding,i.state,i.created,i.expires,i.turn_order,i.ordered,i.order_value,
        sim.inbound IS NOT NULL AS simulated,
        coalesce(json_extract(i.route,'$.bot'), json_extract(i.route,'$.entry_bot')) AS recipient
 FROM chat_arrivals i JOIN bindings b ON b.id=i.binding AND length(b.sealed)>0
 JOIN chat_endpoints e ON e.binding=i.binding AND e.enabled=1
 LEFT JOIN chat_reply_context ctx ON ctx.inbound=i.id
 LEFT JOIN chat_simulations sim ON sim.inbound=i.id
 WHERE i.state IN ('routed','submitted','done')
 AND (b.channel='qq' OR (b.channel='weixin' AND length(ctx.sealed)>0 AND sim.inbound IS NULL))
 AND coalesce(json_extract(i.route,'$.bot'),json_extract(i.route,'$.entry_bot')) IN
     (SELECT value FROM json_each(e.bots))
 AND i.in_current_dialog;
DROP VIEW IF EXISTS chat_file_turns;
DROP VIEW IF EXISTS chat_document_turns;
"""


_VISIBLE_LINKS = """WITH links AS (
    SELECT l.bot,l.binding FROM notification_web_links l JOIN chat_endpoints e ON e.binding=l.binding
    WHERE l.owner=:binding AND e.enabled=1 AND l.bot IN (SELECT value FROM json_each(e.bots))) """
_VISIBLE_TARGET = "(t.binding=:binding OR (s.bot,t.binding) IN (SELECT bot,binding FROM links))"
_VISIBLE_SUB = f"""(a.binding=:owner OR EXISTS (SELECT 1 FROM targets t
    WHERE t.sub=s.id AND {_VISIBLE_TARGET}))"""
_CURRENT_SCAN = """id=:id AND active=1 AND validity=:validity AND last_uid=:last_uid
    AND coalesce((SELECT generation FROM subscription_generations
                  WHERE sub=subscriptions.id),0)=:generation"""


def _notification_scope(binding):
    return {"binding": binding, "owner": binding if binding == "local" or binding.startswith("web:") else None}


class Notifications:
    def __init__(self, state_dir: Path):
        self.db = _SQLite(state_dir / "notifications.sqlite", _SCHEMA)

    def subscribe(self, bot, provider, account, plan, cursor, channel, binding, sealed, retention=MAX_WAIT,
                  *, account_binding="local"):
        if not 1 <= retention <= MAX_WAIT:
            raise ValueError("待领取时长须在 1 秒到 15 天之间。")
        sub = identity(bot, provider, account, "INBOX", account_binding)
        with self.db.write() as con:
            con.execute("INSERT INTO bindings VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET sealed=excluded.sealed",
                        (binding, bot, channel, sealed))
            enrollment = con.execute("""INSERT INTO subscriptions
                (id,bot,provider,account,endpoint,username_format,validity,last_uid,retention)
                VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET active=1,error=NULL,checked=NULL,
                validity=excluded.validity,last_uid=excluded.last_uid,endpoint=excluded.endpoint,
                username_format=excluded.username_format,retention=excluded.retention
                WHERE active=0 OR validity!=excluded.validity""",
                        (sub, bot, provider, account, plan.endpoint, plan.username_format, *cursor, retention))
            if enrollment.rowcount:
                con.execute("""INSERT INTO subscription_generations(sub,generation) VALUES(?,1)
                    ON CONFLICT(sub) DO UPDATE SET generation=generation+1""", (sub,))
            con.execute("INSERT OR IGNORE INTO subscription_accounts(sub,binding) VALUES(?,?)", (sub, account_binding))
            con.execute("""INSERT INTO targets(sub,binding,validity,after_uid) VALUES(?,?,?,?)
                ON CONFLICT(sub,binding) DO UPDATE SET validity=excluded.validity,after_uid=excluded.after_uid
                WHERE targets.validity!=excluded.validity""", (sub, binding, *cursor))
            original = identity(bot, provider, account, "INBOX")
            # Re-enrolling one destination replaces only its old subscription, leaving other recipients intact.
            removed = con.execute("DELETE FROM targets WHERE sub=? AND binding=?", (original, binding))
            if removed.rowcount:
                con.execute("""UPDATE subscriptions SET active=0, error='replaced' WHERE id=?
                    AND NOT EXISTS(SELECT 1 FROM targets WHERE sub=?)""", (original, original))
        return sub

    def subscriptions(self):
        with self.db.connect() as con:
            return [dict(r) for r in con.execute("""SELECT s.*,a.binding AS account_binding,
                coalesce(g.generation,0) AS generation FROM subscriptions s
                LEFT JOIN subscription_accounts a ON a.sub=s.id
                LEFT JOIN subscription_generations g ON g.sub=s.id WHERE s.active=1""")]

    def is_original_mail_subscription(self, sub, bot, provider, account):
        """An unowned historical credential can only poll its already-enrolled subscription."""
        if sub != identity(bot, provider, account, "INBOX"):
            return False
        with self.db.connect() as con:
            return bool(con.execute("""SELECT 1 FROM subscriptions s WHERE s.id=? AND s.bot=?
                AND s.provider=? AND s.account=? AND s.active=1
                AND NOT EXISTS(SELECT 1 FROM subscription_accounts a WHERE a.sub=s.id)
                AND EXISTS(SELECT 1 FROM targets t JOIN bindings b ON b.id=t.binding
                           WHERE t.sub=s.id AND length(b.sealed)>0)""", (sub, bot, provider, account)).fetchone())

    def stop(self, bot, sub):
        with self.db.write() as con:
            changed = con.execute("UPDATE subscriptions SET active=0,error='stopped' WHERE bot=? AND id=?",
                                  (bot, sub))
            if changed.rowcount:
                con.execute("""UPDATE deliveries SET state='stopping' WHERE state IN ('claimed','sending')
                               AND notice IN (SELECT id FROM notices WHERE sub=?)""", (sub,))
                con.execute("""UPDATE deliveries SET state='cancelled' WHERE state IN ('pending','preparing')
                               AND notice IN (SELECT id FROM notices WHERE sub=?)""", (sub,))
                con.execute("DELETE FROM targets WHERE sub=?", (sub,))
                con.execute("""UPDATE bindings SET sealed=X'' WHERE bot=? AND id NOT IN (SELECT binding FROM targets)
                               AND id NOT IN (SELECT binding FROM chat_endpoints WHERE enabled=1)""",
                            (bot,))
            return bool(changed.rowcount)

    def eligible_targets(self, sub_id: str, validity: int, uids: list[int]) -> list[str]:
        if not uids:
            return []
        max_uid = max(int(u) for u in uids)
        with self.db.connect() as con:
            rows = con.execute(
                "SELECT binding FROM targets WHERE sub=? AND validity=? AND after_uid < ?",
                (sub_id, validity, max_uid),
            ).fetchall()
            return [str(r["binding"]) for r in rows if r["binding"]]

    def commit_page(self, sub, validity, uids, clock=time.time, *, create_notices: bool = True):
        now = clock()
        with self.db.write() as con:
            row = con.execute("SELECT * FROM subscriptions WHERE " + _CURRENT_SCAN, sub).fetchone()
            if not row:
                return
            if validity != row["validity"]:
                con.execute("UPDATE subscriptions SET error='mailbox_identity_changed',active=0,checked=? WHERE id=?",
                            (now, row["id"]))
                return
            if create_notices:
                targets = con.execute("SELECT binding,after_uid FROM targets WHERE sub=? AND validity=?",
                                      (row["id"], validity)).fetchall()
                for uid in sorted(set(uids)):
                    if uid <= row["last_uid"]:
                        continue
                    notice = identity(row["id"], validity, uid)
                    content = f"DeepHeart 邮箱通知：你的收件箱收到了一封新邮件。\n通知编号 FB-{notice[:10]}"
                    con.execute("INSERT OR IGNORE INTO notices(id,sub,uid,created,content,validity) VALUES(?,?,?,?,?,?)",
                                (notice, row["id"], uid, now, content, validity))
                    for dest in targets:
                        if uid <= dest["after_uid"]:
                            continue
                        binding = dest["binding"]
                        con.execute("""INSERT OR IGNORE INTO deliveries(id,notice,binding,state,expires,next_try)
                                       VALUES(?,?,?,'pending',?,0)""",
                                    (identity(notice, binding), notice, binding, now + row["retention"]))
            con.execute("UPDATE subscriptions SET last_uid=?,checked=?,error=NULL WHERE id=?",
                        (max([row["last_uid"], *uids]), now, row["id"]))

    def pending(self, now, lane="notifications"):
        with self.db.write() as con:
            con.execute("""UPDATE deliveries SET state='expired' WHERE lane=? AND expires<=?
                           AND state IN ('pending','preparing')""", (lane, now))
            # Advance the attempt to fence a worker which resumes after losing its preparation lease.
            con.execute("""UPDATE deliveries SET state='pending',attempt=attempt+1,claimed=NULL,published=0,
                           next_try=?,error='interrupted_before_send'
                           WHERE lane=? AND state='preparing' AND claimed<=?""", (now, lane, now - DELIVERY_LEASE))
            # 'claimed' is an earlier on-disk state. Those workers could already have contacted the platform.
            con.execute("""UPDATE deliveries SET state='unknown',error='interrupted_during_send'
                           WHERE lane=? AND state IN ('claimed','sending','stopping') AND claimed<=?""",
                        (lane, now - DELIVERY_LEASE))
            if lane == "notifications":
                con.execute("""UPDATE notices SET content='' WHERE id IN (
                    SELECT id FROM notices WHERE content!='' AND NOT EXISTS(
                        SELECT 1 FROM deliveries WHERE notice=notices.id
                        AND state IN ('pending','preparing','sending','claimed','stopping')) LIMIT 250)""")
            return [dict(r) for r in con.execute("""SELECT id,expires,attempt FROM deliveries
                WHERE state='pending' AND next_try<=? AND published<=? AND lane=?
                ORDER BY published,next_try,rowid LIMIT 250""", (now, now, lane))]

    def published(self, rows, now):
        with self.db.write() as con:
            con.executemany("UPDATE deliveries SET published=? WHERE id=? AND attempt=? AND state='pending'",
                            ((now + 30, row["id"], row["attempt"]) for row in rows))

    def read_failed(self, sub, now):
        with self.db.write() as con:
            con.execute(f"""UPDATE subscriptions SET checked=:now,error='imap_read_failed'
                WHERE {_CURRENT_SCAN} AND checked IS :checked""", {**sub, "now": now})

    @staticmethod
    def _reply_target(con, delivery, now):
        return con.execute("""SELECT b.*,r.content,ctx.sealed AS reply_context,f.token AS form_token,
                    i.id AS inbound_id, file.artifact AS file_artifact,
                    CASE WHEN sim.inbound IS NULL THEN i.platform_id END AS reply_to,
                    (SELECT count(*) FROM chat_replies other WHERE other.inbound=r.inbound AND other.rowid<=r.rowid)
                    AS sequence FROM deliveries d
                    JOIN chat_replies r ON r.id=d.notice JOIN chat_inbox i ON i.id=r.inbound
                    LEFT JOIN chat_simulations sim ON sim.inbound=i.id
                    LEFT JOIN chat_reply_context ctx ON ctx.inbound=i.id
                    LEFT JOIN chat_web_forms f ON f.reply=r.id
                    LEFT JOIN chat_reply_files file ON file.reply=r.id
                    JOIN bindings b ON b.id=i.binding AND b.id=d.binding AND length(b.sealed)>0
                    JOIN chat_endpoints e ON e.binding=b.id AND e.enabled=1 WHERE d.id=?
                    AND (r.bot IS NULL OR r.bot IN (SELECT value FROM json_each(e.bots)))
                    AND ((file.reply IS NULL AND NOT EXISTS(SELECT 1 FROM chat_materials m WHERE m.inbound=i.id))
                         OR EXISTS(
                         SELECT 1 FROM chat_file_scope allowed WHERE allowed.id=i.id
                         AND (allowed.recipient=r.bot OR (file.reply IS NULL AND r.bot IS NULL))
                         AND allowed.expires>?))""", (delivery, now)).fetchone()

    def claim(self, delivery, attempt, now, lane="notifications"):
        with self.db.write() as con:
            changed = con.execute("""UPDATE deliveries SET state='preparing',claimed=?
                WHERE id=? AND state='pending' AND attempt=? AND next_try<=? AND expires>? AND lane=?""",
                                  (now, delivery, attempt, now, now, lane))
            if not changed.rowcount:
                return None
            if lane == "replies":
                row = self._reply_target(con, delivery, now)
                if not row:
                    con.execute("UPDATE deliveries SET state='cancelled' WHERE id=?", (delivery,))
                    return None
            else:
                row = con.execute("""SELECT b.*, n.content FROM deliveries d JOIN bindings b ON b.id=d.binding
                                      JOIN notices n ON n.id=d.notice WHERE d.id=?""", (delivery,)).fetchone()
            return dict(row)

    def can_send_file(self, delivery, attempt):
        with self.db.connect() as con:
            return con.execute("""SELECT 1 FROM deliveries d
                JOIN chat_replies r ON r.id=d.notice
                JOIN chat_reply_files f ON f.reply=r.id
                JOIN chat_file_scope t ON t.id=r.inbound AND t.binding=d.binding AND t.recipient=r.bot
                WHERE d.id=? AND d.attempt=? AND d.state='preparing' AND t.expires>?""",
                (delivery, attempt, time.time())).fetchone() is not None

    def begin_send(self, delivery, attempt, now, *, after_rejection=False):
        """Fence this preparation and revalidate the destination immediately before posting."""
        with self.db.write() as con:
            row = con.execute("""SELECT lane,expires FROM deliveries
                WHERE id=? AND attempt=? AND state=?""",
                (delivery, attempt, "sending" if after_rejection else "preparing")).fetchone()
            if not row:
                return False
            if row["expires"] <= now:
                con.execute("UPDATE deliveries SET state='expired' WHERE id=?", (delivery,))
                return False
            if row["lane"] == "replies" and not self._reply_target(con, delivery, now):
                con.execute("UPDATE deliveries SET state='cancelled',error='reply_scope_changed' WHERE id=?", (delivery,))
                return False
            con.execute("UPDATE deliveries SET state='sending',claimed=? WHERE id=?", (now, delivery))
            return True

    def finish(self, delivery, attempt, state, *, receipt=None, error=None, retry_at=0, quote_alias=None):
        with self.db.write() as con:
            con.execute("""UPDATE deliveries SET state=CASE WHEN state='stopping' AND ?='pending'
                           THEN 'cancelled' ELSE ? END, receipt=?, error=?,next_try=?,published=0,attempt=attempt+?,
                           accepted_at=?,quote_alias=?
                           WHERE id=? AND attempt=? AND (state IN ('sending','stopping')
                           OR (state='preparing' AND ? IN ('pending','failed','cancelled','unknown'))
                           OR (state='unknown' AND ?='accepted'))""",
                        (state, state, receipt, error, retry_at, int(state == "pending"),
                         time.time() if state == "accepted" else None, quote_alias, delivery, attempt, state, state))

    def subscribed_bots(self, binding):
        with self.db.connect() as con:
            return {row[0] for row in con.execute(_VISIBLE_LINKS + f"""SELECT DISTINCT s.bot FROM subscriptions s
                LEFT JOIN subscription_accounts a ON a.sub=s.id WHERE s.active=1 AND {_VISIBLE_SUB}""",
                _notification_scope(binding))}

    def delivery_history(self, bot, binding):
        """Read only this Bot's proactive deliveries visible to the verified task principal."""
        # A private channel can report only its own deliveries, including on shared subscriptions.
        scope = {"bot": bot, **_notification_scope(binding)}
        with self.db.connect() as con:
            con.execute("BEGIN")
            subscriptions = con.execute(_VISIBLE_LINKS + f"""SELECT s.provider,s.active,s.checked,s.error,
                EXISTS(SELECT 1 FROM notices n WHERE n.sub=s.id AND n.created=s.checked) AS found_new,
                (SELECT group_concat(DISTINCT b.channel) FROM targets t JOIN bindings b ON b.id=t.binding
                 WHERE t.sub=s.id AND (a.binding=:owner OR {_VISIBLE_TARGET})) AS channels
                FROM subscriptions s LEFT JOIN subscription_accounts a ON a.sub=s.id
                WHERE s.bot=:bot AND {_VISIBLE_SUB} ORDER BY s.active DESC,s.checked DESC,s.id""", scope).fetchall()
            linked = con.execute(_VISIBLE_LINKS + "SELECT count(*) FROM links WHERE bot=:bot", scope).fetchone()[0]
            recent = con.execute(_VISIBLE_LINKS + """SELECT b.channel, CASE WHEN d.state='accepted' AND
                    (d.receipt IS NULL OR d.receipt='') THEN 'unknown' ELSE d.state END AS state,
                    n.created, d.accepted_at
                FROM subscriptions s JOIN notices n ON n.sub=s.id
                JOIN deliveries d ON d.notice=n.id JOIN bindings b ON b.id=d.binding
                LEFT JOIN subscription_accounts a ON a.sub=s.id
                WHERE s.bot=:bot AND d.lane='notifications' AND (a.binding=:owner OR d.binding=:binding OR
                    (s.bot,d.binding) IN (SELECT bot,binding FROM links))
                ORDER BY n.created DESC, d.rowid DESC LIMIT 5""", scope).fetchall()
        return {"active": sum(row["active"] for row in subscriptions), "linked": bool(linked),
                "subscriptions": [dict(row) for row in subscriptions], "recent": [dict(row) for row in recent]}

    def enqueue_proactive(self, source_id: str, binding: str, content: str, *, uid: int = 0) -> str:
        """Queue a proactive notification delivery for an existing channel binding."""
        clean = content.strip()
        if not clean:
            raise ValueError("主动通知内容不能为空。")
        now = time.time()
        notice_id = identity("proactive", source_id, binding, uid, now)
        delivery_id = identity(notice_id, binding)
        with self.db.write() as con:
            row = con.execute("SELECT 1 FROM bindings WHERE id=? AND length(sealed)>0", (binding,)).fetchone()
            if row is None:
                raise ValueError("找不到有效的渠道绑定，无法推送主动通知。")
            con.execute(
                "INSERT OR IGNORE INTO notices(id,sub,uid,created,content,validity) VALUES(?,?,?,?,?,0)",
                (notice_id, source_id, int(uid), now, clean[:4000]),
            )
            con.execute(
                """INSERT OR IGNORE INTO deliveries(id,notice,binding,state,expires,next_try,lane)
                   VALUES(?,?,?,'pending',?,0,'notifications')""",
                (delivery_id, notice_id, binding, now + MAX_WAIT),
            )
        return delivery_id

    def status(self, bot):
        with self.db.connect() as con:
            subs = con.execute("SELECT id,provider,active,checked,error FROM subscriptions WHERE bot=?", (bot,))
            deliveries = con.execute("""SELECT substr(d.notice,1,10) AS marker,b.channel,d.lane,d.state,d.receipt,d.error
                FROM deliveries d JOIN bindings b ON d.binding=b.id
                LEFT JOIN chat_replies r ON d.lane='replies' AND r.id=d.notice
                WHERE b.bot=? OR r.bot=? ORDER BY d.rowid DESC LIMIT 20""", (bot, bot))
            return {"subscriptions": [dict(r) for r in subs], "deliveries": [dict(r) for r in deliveries]}
