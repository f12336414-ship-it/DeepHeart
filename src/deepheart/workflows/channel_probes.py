"""Zero-token pluggable channel probes (HTTP/RSS/API, Webhook, Sandbox Script) for DeepHeart."""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from deepheart.entrypoints.triggers import ExternalEvent, record_idle_trigger, submit_bot_event
from deepheart.runtime.storage.store import _json
from deepheart.scheduling.muse_store import MuseStore
from deepheart.scheduling.scheduler import TaskConflict
from deepheart.workflows.runtime_stores import RuntimeStoreProvider

_MAX_FEED_BYTES = 512 * 1024
_MAX_EMIT_PER_POLL = 3
_MAX_BATCH_DIGEST_ITEMS = 6
_TAG_RE = re.compile(r"<[^>]+>")


@dataclass(frozen=True, slots=True)
class ProbeEvent:
    event_id: str
    title: str
    summary: str
    url: str = ""
    event_kind: str = "signal"
    data: dict[str, Any] = field(default_factory=dict)


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _clean_snippet(raw: Any, limit: int = 800) -> str:
    if raw is None:
        return ""
    text = html.unescape(str(raw))
    text = _TAG_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _normalize_event_id(raw_id: Any, *, fallback_parts: tuple[str, ...]) -> str:
    raw = str(raw_id or "").strip()
    if not raw:
        raw = "|".join(part for part in fallback_parts if part)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _parse_keywords(raw: Any) -> list[str]:
    if isinstance(raw, list):
        items = [str(k).strip().lower() for k in raw if str(k).strip()]
    elif isinstance(raw, str):
        items = [part.strip().lower() for part in raw.split(",") if part.strip()]
    else:
        items = []
    return items[:20]


def _filter_probe_events(events: list[ProbeEvent], config: dict[str, Any]) -> list[ProbeEvent]:
    """Apply zero-token include/exclude keyword and score threshold filters before emitting LLM wakes."""
    keywords = _parse_keywords(config.get("keywords"))
    exclude_keywords = _parse_keywords(config.get("exclude_keywords"))
    try:
        min_score = max(0, int(config.get("min_score") or 0))
    except (TypeError, ValueError):
        min_score = 0
    require_score = bool(config.get("require_score", False))

    filtered: list[ProbeEvent] = []
    for ev in events:
        haystack = f"{ev.title} {ev.summary}".lower()
        if keywords and not any(kw in haystack for kw in keywords):
            continue
        if exclude_keywords and any(kw in haystack for kw in exclude_keywords):
            continue
        if min_score > 0 and isinstance(ev.data, dict):
            raw_score = ev.data.get("score") if ev.data.get("score") is not None else ev.data.get("points")
            if raw_score is not None:
                try:
                    if float(raw_score) < min_score:
                        continue
                except (TypeError, ValueError):
                    pass
            elif require_score:
                continue
        filtered.append(ev)
    return filtered


def _extract_dotted(obj: Any, path: str) -> Any:
    current = obj
    for segment in [p.strip() for p in path.split(".") if p.strip()]:
        if isinstance(current, dict):
            current = current.get(segment)
        else:
            return None
    return current


def _parse_json_feed(raw_text: str, config: dict[str, Any]) -> list[ProbeEvent]:
    parsed = json.loads(raw_text)
    items_path = str(config.get("items_path") or "").strip()
    target = _extract_dotted(parsed, items_path) if items_path else parsed
    if isinstance(target, dict):
        for candidate in ("items", "hits", "data", "results", "entries", "stories"):
            if isinstance(target.get(candidate), list):
                target = target[candidate]
                break
    if not isinstance(target, list):
        raise ValueError("JSON 源响应未返回条目列表。")

    id_field = str(config.get("id_field") or "id").strip()
    title_field = str(config.get("title_field") or "title").strip()
    link_field = str(config.get("link_field") or "url").strip()
    summary_field = str(config.get("summary_field") or "summary").strip()
    event_kind = str(config.get("event_kind") or "signal").strip() or "signal"

    events: list[ProbeEvent] = []
    for item in target:
        if not isinstance(item, dict):
            continue
        title = _clean_snippet(
            item.get(title_field) or item.get("title") or item.get("name") or item.get("story_title"),
            limit=200,
        )
        link = str(
            item.get(link_field)
            or item.get("url")
            or item.get("html_url")
            or item.get("link")
            or item.get("story_url")
            or ""
        ).strip()[:2048]
        summary = _clean_snippet(
            item.get(summary_field)
            or item.get("summary")
            or item.get("body")
            or item.get("description")
            or item.get("story_text")
            or item.get("comment_text")
            or title,
            limit=800,
        )
        raw_id = (
            item.get(id_field)
            or item.get("id")
            or item.get("objectID")
            or item.get("guid")
            or link
            or title
        )
        if not (title or summary or raw_id):
            continue
        events.append(
            ProbeEvent(
                event_id=_normalize_event_id(raw_id, fallback_parts=(title, link)),
                title=title or summary[:120],
                summary=summary or title,
                url=link,
                event_kind=event_kind,
                data={k: item[k] for k in ("id", "objectID", "author", "score", "comments_count") if k in item},
            )
        )
    return events


def _child_text(node: ET.Element, *names: str) -> str:
    wanted = {n.lower() for n in names}
    for child in node:
        if _local_tag(child.tag) in wanted:
            text = "".join(child.itertext()).strip()
            if text:
                return text
    return ""


def _atom_link(node: ET.Element) -> str:
    for child in node:
        if _local_tag(child.tag) == "link":
            href = (child.attrib.get("href") or "").strip()
            if href:
                return href
            text = "".join(child.itertext()).strip()
            if text:
                return text
    return ""


def _parse_xml_feed(raw_text: str, config: dict[str, Any]) -> list[ProbeEvent]:
    root = ET.fromstring(raw_text)
    event_kind = str(config.get("event_kind") or "signal").strip() or "signal"
    nodes = [el for el in root.iter() if _local_tag(el.tag) in {"item", "entry"}]
    events: list[ProbeEvent] = []
    for node in nodes:
        title = _clean_snippet(_child_text(node, "title"), limit=200)
        link = _atom_link(node)[:2048]
        raw_id = _child_text(node, "id", "guid") or link or title
        summary = _clean_snippet(
            _child_text(node, "summary", "description", "content", "subtitle") or title,
            limit=800,
        )
        if not (title or summary or raw_id):
            continue
        events.append(
            ProbeEvent(
                event_id=_normalize_event_id(raw_id, fallback_parts=(title, link)),
                title=title or summary[:120],
                summary=summary or title,
                url=link,
                event_kind=event_kind,
            )
        )
    return events


def _poll_http_feed(
    probe: dict[str, Any],
    *,
    http_client: httpx.Client | None = None,
) -> list[ProbeEvent]:
    from deepheart.workflows.muse import _validate_public_url

    config = probe.get("config") or {}
    raw_url = str(config.get("url") or "").strip()
    if not raw_url:
        raise ValueError("HTTP/RSS 探针缺少 url 配置。")
    url = _validate_public_url(raw_url)
    fmt = str(config.get("format") or "auto").strip().lower()
    headers = {"User-Agent": "DeepHeart-Probe/1.0", "Accept": "application/json, application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.5"}

    if http_client is not None:
        resp = http_client.get(url, headers=headers)
    else:
        with httpx.Client(timeout=12.0, follow_redirects=True, headers=headers) as client:
            resp = client.get(url)
    resp.raise_for_status()
    raw_bytes = resp.content[:_MAX_FEED_BYTES]
    text = raw_bytes.decode(resp.encoding or "utf-8", errors="replace").lstrip()
    content_type = (resp.headers.get("content-type") or "").lower()

    if fmt == "json" or (fmt == "auto" and ("json" in content_type or text.startswith(("{", "[")))):
        events = _parse_json_feed(text, config)
    else:
        events = _parse_xml_feed(text, config)

    events = _filter_probe_events(events, config)

    max_items = max(1, min(15, int(config.get("max_items", 5) or 5)))
    return events[:max_items]


def _coerce_script_events(stdout_text: str, config: dict[str, Any]) -> list[ProbeEvent]:
    text = (stdout_text or "").strip()
    if not text:
        return []
    parsed: Any = None
    try:
        parsed = json.loads(text)
    except ValueError:
        for line in reversed(text.splitlines()):
            candidate = line.strip()
            if not candidate or candidate[0] not in "{[":
                continue
            try:
                parsed = json.loads(candidate)
                break
            except ValueError:
                continue
    if parsed is None:
        return []
    if isinstance(parsed, dict):
        items = parsed.get("events")
        if items is None and parsed.get("has_event") and parsed.get("event"):
            items = [parsed["event"]]
    elif isinstance(parsed, list):
        items = parsed
    else:
        items = None
    if not isinstance(items, list):
        return []

    default_kind = str(config.get("event_kind") or "signal").strip() or "signal"
    events: list[ProbeEvent] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = _clean_snippet(item.get("title") or "", limit=200)
        summary = _clean_snippet(item.get("summary") or item.get("text") or title, limit=800)
        url = str(item.get("url") or "").strip()[:2048]
        raw_id = item.get("event_id") or item.get("id") or url or title or summary
        if not (title or summary or raw_id):
            continue
        extra_data = item.get("data") if isinstance(item.get("data"), dict) else {}
        events.append(
            ProbeEvent(
                event_id=_normalize_event_id(raw_id, fallback_parts=(title, summary, url)),
                title=title or summary[:120],
                summary=summary or title,
                url=url,
                event_kind=str(item.get("event_kind") or default_kind)[:48],
                data=extra_data,
            )
        )
    events = _filter_probe_events(events, config)
    max_items = max(1, min(15, int(config.get("max_items", 5) or 5)))
    return events[:max_items]


def _poll_script_probe(state_dir: Path, probe: dict[str, Any]) -> list[ProbeEvent]:
    from deepheart.workflows.muse import (
        _normalize_command,
        _run_sandbox_command,
        _safe_project_dir,
        _validate_autonomous_script_command,
    )

    config = probe.get("config") or {}
    project = str(config.get("project") or "").strip()
    if not project:
        raise ValueError("脚本探针缺少 project 配置。")
    project_dir = _safe_project_dir(state_dir, project)
    raw_cmd = config.get("command")
    cmd = _normalize_command(raw_cmd, max_items=24)
    ok, err = _validate_autonomous_script_command(cmd, project_dir)
    if not ok:
        raise ValueError(err)
    timeout = max(5.0, min(45.0, float(config.get("timeout_seconds") or 25.0)))
    rc, output = _run_sandbox_command(cmd, project_dir, state_dir=state_dir, timeout=timeout)
    if rc != 0:
        raise RuntimeError(f"探针脚本退出码 {rc}: {output[-300:]}")
    return _coerce_script_events(output, config)


def run_probe_once(
    state_dir: Path,
    probe: dict[str, Any],
    *,
    stores: RuntimeStoreProvider | None = None,
    now: float | None = None,
    http_client: httpx.Client | None = None,
    force_emit_first: bool = False,
) -> dict[str, Any]:
    """Execute one 0-token probe poll and emit bounded deduplicated bot_event tasks only on real signals."""
    from deepheart.workflows.muse import _redact_egress_text

    ts = time.time() if now is None else float(now)
    probe_id = str(probe["probe_id"])
    kind = str(probe["kind"])
    muse_store = MuseStore(state_dir)

    if kind == "webhook":
        return {"probe_id": probe_id, "status": "webhook_ready", "emitted": 0, "summary": "Webhook 等待外部推送。"}

    try:
        if kind == "http_feed":
            events = _poll_http_feed(probe, http_client=http_client)
        elif kind == "script":
            events = _poll_script_probe(state_dir, probe)
        else:
            raise ValueError(f"不支持的探针类型: {kind}")

        config = probe.get("config") or {}
        seed_on_first = bool(config.get("seed_on_first_run", True))
        first_run = muse_store.count_probe_seen(probe_id) == 0

        if first_run and seed_on_first and not force_emit_first and events:
            for ev in events:
                muse_store.mark_probe_seen(probe_id, ev.event_id, emitted=False, now=ts)
            try:
                record_idle_trigger(
                    state_dir,
                    f"probe:{probe_id}",
                    ExternalEvent(f"seed-{int(ts)}"),
                    stores=stores,
                )
            except TaskConflict:
                pass
            summary = f"首次基线同步 {len(events)} 条历史内容（0 token）"
            muse_store.record_probe_check(probe_id, status="idle", summary=summary, had_event=False, now=ts)
            return {"probe_id": probe_id, "status": "idle", "seeded": len(events), "emitted": 0, "summary": summary}

        unseen = [ev for ev in events if not muse_store.is_probe_seen(probe_id, ev.event_id)]
        if not unseen:
            try:
                record_idle_trigger(
                    state_dir,
                    f"probe:{probe_id}",
                    ExternalEvent(f"idle-{int(ts)}-{hash(time.monotonic()) & 0xFFFF}"),
                    stores=stores,
                )
            except TaskConflict:
                pass
            summary = "无新变化（0 token）"
            muse_store.record_probe_check(probe_id, status="idle", summary=summary, had_event=False, now=ts)
            return {"probe_id": probe_id, "status": "idle", "emitted": 0, "summary": summary}

        max_wakes = max(1, int(probe.get("max_wakes_per_hour") or 6))
        used_1h = muse_store.count_probe_wakes_since(probe_id, ts - 3600.0)
        remaining = max(0, max_wakes - used_1h)
        if remaining <= 0:
            summary = f"检测到 {len(unseen)} 条新信号，但已达本小时唤醒上限（{max_wakes}/h），已节流保护。"
            muse_store.record_probe_check(probe_id, status="throttled", summary=summary, had_event=False, now=ts)
            return {"probe_id": probe_id, "status": "throttled", "emitted": 0, "pending_signals": len(unseen), "summary": summary}

        batch_digest = bool(config.get("batch_digest", False))
        if batch_digest and len(unseen) > 1:
            batch = unseen[:_MAX_BATCH_DIGEST_ITEMS]
            digest_title = f"[{probe.get('name', probe_id)}] {len(batch)} 条新信号汇总"
            digest_lines: list[str] = []
            for idx, ev in enumerate(batch, start=1):
                line = f"{idx}. {ev.title[:120]}"
                if ev.url:
                    line += f" ({ev.url})"
                if ev.summary and ev.summary != ev.title:
                    line += f" — {ev.summary[:140]}"
                digest_lines.append(line)
            digest_summary = "\n".join(digest_lines)[:1800]
            digest_id = _normalize_event_id("", fallback_parts=("digest", probe_id, *(ev.event_id for ev in batch)))
            receipt = submit_bot_event(
                state_dir,
                f"probe:{probe_id}",
                digest_id,
                bot_id=str(probe["target_bot_id"]),
                channel=str(probe["channel"]),
                event_kind="signal_digest",
                title=digest_title,
                summary=digest_summary,
                url=batch[0].url,
                data={
                    "probe_name": probe.get("name", probe_id),
                    "digest_count": len(batch),
                    "items": [{"title": ev.title, "url": ev.url, "summary": ev.summary[:200]} for ev in batch],
                },
                probe_id=probe_id,
                coordinator_bot_id=probe.get("coordinator_bot_id"),
                overlap="queue_one",
                priority=2,
                stores=stores,
            )
            muse_store.mark_probe_seen(probe_id, batch[0].event_id, emitted=True, now=ts)
            for ev in unseen[1:]:
                muse_store.mark_probe_seen(probe_id, ev.event_id, emitted=False, now=ts)
            emitted_tasks = [receipt.task_id] if receipt.task_id else []
            summary = f"合并 {len(batch)} 条新信号为 1 次摘要唤醒 @{probe['target_bot_id']}：{batch[0].title[:60]}"
            muse_store.record_probe_check(probe_id, status="event_queued", summary=summary, had_event=True, now=ts)
            return {
                "probe_id": probe_id,
                "status": "event_queued",
                "emitted": 1,
                "bundled": len(batch),
                "task_ids": emitted_tasks,
                "summary": summary,
            }

        to_emit = unseen[: min(remaining, _MAX_EMIT_PER_POLL)]
        emitted_tasks: list[str] = []
        for ev in to_emit:
            receipt = submit_bot_event(
                state_dir,
                f"probe:{probe_id}",
                ev.event_id,
                bot_id=str(probe["target_bot_id"]),
                channel=str(probe["channel"]),
                event_kind=ev.event_kind,
                title=ev.title,
                summary=ev.summary,
                url=ev.url,
                data={**ev.data, "probe_name": probe.get("name", probe_id)},
                probe_id=probe_id,
                coordinator_bot_id=probe.get("coordinator_bot_id"),
                overlap="queue_one",
                priority=2,
                stores=stores,
            )
            muse_store.mark_probe_seen(probe_id, ev.event_id, emitted=True, now=ts)
            if receipt.task_id:
                emitted_tasks.append(receipt.task_id)

        # Mark remaining overflow items as seen-but-not-emitted so a single spike doesn't stall behind stale items.
        for overflow in unseen[len(to_emit) :]:
            muse_store.mark_probe_seen(probe_id, overflow.event_id, emitted=False, now=ts)

        first_title = to_emit[0].title[:80]
        summary = f"捕获 {len(to_emit)} 条新信号并已唤醒 @{probe['target_bot_id']}：{first_title}"
        muse_store.record_probe_check(probe_id, status="event_queued", summary=summary, had_event=True, now=ts)
        return {
            "probe_id": probe_id,
            "status": "event_queued",
            "emitted": len(to_emit),
            "task_ids": emitted_tasks,
            "summary": summary,
        }
    except Exception as exc:  # noqa: BLE001
        err_msg = _redact_egress_text(f"{type(exc).__name__}: {exc}")[:240]
        muse_store.record_probe_check(probe_id, status="error", summary=err_msg, had_event=False, now=ts)
        return {"probe_id": probe_id, "status": "error", "emitted": 0, "summary": err_msg}


def ingest_webhook_event(
    state_dir: Path,
    probe_id: str,
    payload: dict[str, Any],
    *,
    token: str | None = None,
    stores: RuntimeStoreProvider | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Verify, deduplicate, rate-limit, and enqueue a push webhook event for a registered probe."""
    ts = time.time() if now is None else float(now)
    muse_store = MuseStore(state_dir)
    probe = muse_store.get_probe(probe_id)
    if probe is None:
        raise KeyError(f"找不到探针 {probe_id!r}")
    if probe["kind"] != "webhook":
        raise ValueError(f"探针 {probe_id!r} 不是 Webhook 类型。")
    if not probe["enabled"]:
        raise ValueError(f"探针 {probe_id!r} 当前已停用。")

    expected_sha = str((probe.get("config") or {}).get("token_sha256") or "").strip()
    if expected_sha:
        provided_sha = hashlib.sha256((token or "").encode("utf-8")).hexdigest()
        if not token or not hmac.compare_digest(expected_sha, provided_sha):
            raise PermissionError("Webhook 校验令牌不匹配。")

    title = _clean_snippet(payload.get("title") or "", limit=200)
    summary = _clean_snippet(payload.get("summary") or title, limit=1200)
    url = str(payload.get("url") or "").strip()[:2048]
    if not (title or summary):
        raise ValueError("Webhook 事件至少需要 title 或 summary。")
    event_kind = str(payload.get("event_kind") or "webhook").strip() or "webhook"
    raw_event_id = str(payload.get("event_id") or "").strip()
    if not raw_event_id:
        raw_event_id = hashlib.sha256(_json({"title": title, "summary": summary, "url": url, "slot": int(ts)}).encode("utf-8")).hexdigest()[:24]
    else:
        raw_event_id = _normalize_event_id(raw_event_id, fallback_parts=(title, url))

    if muse_store.is_probe_seen(probe_id, raw_event_id):
        return {"probe_id": probe_id, "status": "duplicate", "emitted": 0, "summary": "重复 Webhook 事件已忽略。"}

    max_wakes = max(1, int(probe.get("max_wakes_per_hour") or 6))
    used_1h = muse_store.count_probe_wakes_since(probe_id, ts - 3600.0)
    if used_1h >= max_wakes:
        note = f"Webhook 触发频繁，已达本小时唤醒上限（{max_wakes}/h）。"
        muse_store.record_probe_check(probe_id, status="throttled", summary=note, had_event=False, now=ts)
        return {"probe_id": probe_id, "status": "throttled", "emitted": 0, "summary": note}

    data = dict(payload.get("data") or {})
    data["probe_name"] = probe.get("name", probe_id)
    receipt = submit_bot_event(
        state_dir,
        f"probe:{probe_id}",
        raw_event_id,
        bot_id=str(probe["target_bot_id"]),
        channel=str(probe["channel"]),
        event_kind=event_kind,
        title=title or summary[:120],
        summary=summary or title,
        url=url,
        data=data,
        probe_id=probe_id,
        coordinator_bot_id=probe.get("coordinator_bot_id"),
        overlap="queue_one",
        priority=2,
        stores=stores,
    )
    muse_store.mark_probe_seen(probe_id, raw_event_id, emitted=True, now=ts)
    note = f"收到 Webhook 并已唤醒 @{probe['target_bot_id']}：{(title or summary)[:80]}"
    muse_store.record_probe_check(probe_id, status="event_queued", summary=note, had_event=True, now=ts)
    return {
        "probe_id": probe_id,
        "status": "event_queued",
        "emitted": 1,
        "task_id": receipt.task_id,
        "outcome": receipt.outcome,
        "summary": note,
    }


def sweep_due_probes(
    state_dir: Path,
    *,
    stores: RuntimeStoreProvider | None = None,
    limit: int = 2,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Claim and run up to `limit` due channel probes using zero LLM tokens."""
    if not (Path(state_dir) / "muse.sqlite").is_file():
        return []
    claimed = MuseStore(state_dir).claim_due_probes(now=now, limit=limit)
    results: list[dict[str, Any]] = []
    for probe in claimed:
        results.append(run_probe_once(state_dir, probe, stores=stores, now=now))
    return results
