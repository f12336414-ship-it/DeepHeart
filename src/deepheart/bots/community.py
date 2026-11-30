"""Local console side of community packaging and installation."""

import hashlib
import json
import re
import time
from pathlib import Path
from uuid import UUID, uuid4

import httpx

from .community_package import DRAFT, MAX_PACKAGE, PUBLISHED, origin
from deepheart.runtime.storage.store import submission_digest
from .recipes import export_recipe, import_recipe, validate_recipe
from .registry import BotRegistry, RegistryConflict


def source_for(registry, bot_id):
    with registry._db.connect() as conn:
        row = conn.execute("SELECT issuer, source FROM community_bot_installs WHERE bot_id=?", (bot_id,)).fetchone()
    return {"issuer": row["issuer"], **json.loads(row["source"])} if row else None


def make_package(registry: BotRegistry, state_dir: Path, request, public_skills=(), dependencies=()):
    card = registry.get(request.bot_id)
    if source_for(registry, card.bot_id):
        raise ValueError("请从原社区版本生成自己的分享链接。")
    if card.version != request.version:
        raise RegistryConflict("助手版本已更新，请重新打开打包预览。")
    prompt = request.public_prompt.strip()
    if not prompt:
        raise ValueError("请填写可以公开的助手指令。")
    recipe = export_recipe(card, skill_root=state_dir, approved_skills={})
    recipe["blueprint"]["prompt"] = {"text": prompt, "sha256": hashlib.sha256(prompt.encode()).hexdigest()}
    recipe["skills"] = list(public_skills)
    if dependencies:
        recipe["manifest"]["dependencies"] = sorted(dependencies, key=lambda dep: dep["id"])
    validate_recipe(recipe)
    with registry._db.write() as conn:
        conn.execute("INSERT OR IGNORE INTO community_bot_sources VALUES (?, ?)", (card.bot_id, str(uuid4())))
        source_id = conn.execute("SELECT source_id FROM community_bot_sources WHERE bot_id=?", (card.bot_id,)).fetchone()[0]
    return {"issuer": origin(), "package": {"format": DRAFT, "source_id": source_id, "recipe": recipe}}


def _exchange(path, payload=None):
    try:
        with httpx.Client(timeout=8, follow_redirects=False, trust_env=False) as client:
            method = "GET" if payload is None else "POST"
            with client.stream(method, origin() + path, json=payload) as response:
                if response.status_code != 200:
                    if response.status_code in (400, 403, 404):
                        raise ValueError("社区链接或安装凭据已失效，请回到分享页重试。")
                    raise ConnectionError("社区服务暂时无法接收请求。")
                body = bytearray()
                for chunk in response.iter_bytes(65536):
                    if len(body) + len(chunk) > MAX_PACKAGE * 2:
                        raise ValueError("社区包过大。")
                    body.extend(chunk)
                try:
                    return json.loads(body)
                except (UnicodeDecodeError, json.JSONDecodeError) as error:
                    raise ConnectionError("社区回执格式不完整，请重试。") from error
    except httpx.HTTPError as error:
        raise ConnectionError("暂时无法连接已配置的 Bot 社区。") from error


def verify_file(package):
    if package.get("format") != PUBLISHED or package.get("issuer") != origin():
        raise ValueError("Bot 包来源与本机配置的社区不一致。")
    try:
        share_id = UUID(package["source"]["share_id"])
    except (KeyError, ValueError, AttributeError, TypeError) as error:
        raise ValueError("Bot 包缺少有效分享标识。") from error
    path = f"/s/{share_id}/"
    official = _exchange(path + "package/")
    if package != official:
        raise ValueError("Bot 包与社区发布版本不一致，请重新下载。")
    return {"url": origin() + path}


def resolve(ticket):
    data = _exchange("/api/install/resolve/", {"ticket": ticket})
    validate_recipe(data["recipe"])
    if data["source"]["sha256"] != submission_digest(data["recipe"]) or not re.fullmatch("[0-9a-f]{32}", data["local_key"]):
        raise ValueError("无法核对社区包的身份或摘要。")
    return data


def preview(ticket):
    data = resolve(ticket)
    return {"source": data["source"], "recipe": data["recipe"], "installer": data["installer"], "issuer": origin()}


def flush_receipts(registry, bot_id=None):
    now = time.time()
    with registry._db.connect() as conn:
        rows = conn.execute(
            """SELECT i.bot_id, i.source, i.pending_receipt FROM community_bot_installs i
               LEFT JOIN community_receipt_errors e ON e.bot_id=i.bot_id
               WHERE i.issuer=? AND i.pending_receipt!='' AND (? IS NULL OR i.bot_id=?)
               AND (e.bot_id IS NULL OR (e.retry_at IS NOT NULL AND (? IS NOT NULL OR e.retry_at<=?)))
               ORDER BY coalesce(e.retry_at,0),i.rowid LIMIT 20""",
            (origin(), bot_id, bot_id, bot_id, now),
        ).fetchall()
    accepted = True
    for row in rows:
        try:
            source = json.loads(row["source"])
            result = _exchange("/api/install/confirm/", {"receipt": row["pending_receipt"],
                                                         "sha256": source["sha256"]})
            if not isinstance(result, dict) or result.get("recorded") is not True or not isinstance(result.get("first_sharer"), str):
                raise ConnectionError("社区没有确认安装回执。")
        except (ConnectionError, ValueError, KeyError, TypeError) as error:
            accepted = False
            temporary = isinstance(error, ConnectionError)
            reason = "社区回执待重试" if temporary else "安装凭据无效，请从社区分享页重新确认导入"
            with registry._db.write() as conn:
                conn.execute("""INSERT INTO community_receipt_errors(bot_id,reason,retry_at)
                    SELECT bot_id,?,? FROM community_bot_installs WHERE bot_id=? AND pending_receipt=?
                    ON CONFLICT(bot_id) DO UPDATE SET reason=excluded.reason,retry_at=excluded.retry_at""",
                    (reason, now + 60 if temporary else None, row["bot_id"], row["pending_receipt"]))
            continue
        source["first_sharer"] = result["first_sharer"]
        with registry._db.write() as conn:
            updated = conn.execute("UPDATE community_bot_installs SET source=?, pending_receipt='' WHERE bot_id=? AND pending_receipt=?",
                                   (json.dumps(source, ensure_ascii=False), row["bot_id"], row["pending_receipt"]))
            if updated.rowcount:
                conn.execute("DELETE FROM community_receipt_errors WHERE bot_id=?", (row["bot_id"],))
    return accepted


def install(registry, ticket, expected_digest):
    data = resolve(ticket)
    if data["source"]["sha256"] != expected_digest:
        raise ValueError("预览与当前社区版本不一致，请重新核对。")
    key = hashlib.sha256((origin() + "/" + data["local_key"]).encode()).hexdigest()[:32]
    card = import_recipe(registry, data["recipe"], bot_id="community-" + key,
                         community_install=(origin(), data["source"], data["receipt"]))
    flush_receipts(registry, card.bot_id)
    source = source_for(registry, card.bot_id)
    with registry._db.connect() as conn:
        error = conn.execute("SELECT reason FROM community_receipt_errors WHERE bot_id=? AND retry_at IS NULL",
                             (card.bot_id,)).fetchone()
    return {"bot_id": card.bot_id, "recorded": bool(source.get("first_sharer")),
            "first_sharer": source.get("first_sharer"), "receipt_error": error["reason"] if error else None}
