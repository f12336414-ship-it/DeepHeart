"""Executable, schema-validated public reads shared by the web, QQ and Weixin controllers."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator


class ArticleSearch(BaseModel):
    """Search public CSDN articles by topic and return an actual title and URL."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    query: str = Field(min_length=1, max_length=256)


class PublicPage(BaseModel):
    """Read and analyze a specific public web page whose URL the user supplied. No login or posting."""
    model_config = ConfigDict(extra="forbid")
    url: str = Field(max_length=2048)

    @field_validator("url")
    @classmethod
    def supplied_url(cls, url: str, info: ValidationInfo) -> str:
        from deepheart.capabilities.browser.browser import AuthorizedOrigin
        target = AuthorizedOrigin.normalize(url, allow_loopback=False)
        supplied = re.findall(r"https?://[^\s<>【】（）。，！？、]+", info.context["request"])
        for item in supplied:
            for candidate in (item, item.rstrip(".,!?)]'\"")):
                try:
                    if target == AuthorizedOrigin.normalize(candidate, allow_loopback=False):
                        return target
                except ValueError:
                    continue
        raise ValueError("只能读取用户给出的网页地址。")


class RecommendedNote(BaseModel):
    """Open one Xiaohongshu recommended note and verify the detail page's title and URL.
    Use for an explicit request to open a note or verify its details. Does not return the full body.
    """
    model_config = ConfigDict(extra="forbid")


class RecommendedCards(BaseModel):
    """Browse the official Xiaohongshu feed and list titles and links from currently visible cards.
    Use for browsing recommendations or listing feed titles. Does not open notes, search by keyword or post.
    """
    model_config = ConfigDict(extra="forbid")
    limit: int = Field(default=3, ge=1, le=5, strict=True, description="Maximum number of visible cards to return.")


@dataclass(frozen=True)
class PublicRead:
    arguments: type[BaseModel]
    execute: Callable


def read_page(queue, lease, state_dir, stopped):
    task = lease.task
    call = task.payload["tool_call"]
    return queue.transfer(lease, "browser", checkpoint={
        "kind": "browser", "url": call["arguments"]["url"], "allow_loopback": False,
        "browser_task_id": str(uuid5(NAMESPACE_URL, "deepheart-public-page/" + task.task_id)),
    })


def read_recommendations(queue, lease, state_dir, stopped):
    task = lease.task
    call = task.payload["tool_call"]
    from deepheart.capabilities.browser.browser import (
        read_xiaohongshu_note, verified_xiaohongshu_card, verified_xiaohongshu_cards, verified_xiaohongshu_note,
    )
    from deepheart.runtime.sandbox import ToolBlockedError, ToolExecutionError

    headed = (isinstance(task.pause_detail, dict) and task.pause_detail.get("kind") == "xiaohongshu_login" and task.approval == {
        "kind": "xiaohongshu_attended", "pause_version": task.pause_version,
    })
    listing = call["tool"] == "xiaohongshu.list_feed_cards"
    limit = call["arguments"].get("limit", 3) if listing else None
    evidence_error = "小红书推荐页没有返回可核验的卡片标题和链接。" if listing else "小红书未返回可核验的笔记详情、标题和链接。"
    try:
        observed = read_xiaohongshu_note(state_dir, headed=headed, cancelled=stopped,
                                         **({"feed_limit": limit} if listing else {}))
    except ValueError:
        return queue.fail(lease, evidence_error, steer_version=0, public_summary=evidence_error)
    except (OSError, ToolBlockedError, ToolExecutionError) as exc:
        return queue.fail(lease, f"小红书读取器未能启动（{type(exc).__name__}）", steer_version=0,
                          public_summary="小红书读取器未能启动，请检查浏览器运行环境。")
    if stopped() or observed.get("status") == "cancelled":
        return queue.fail(lease, "任务已停止或当前私聊的 Bot 授权已停用。", steer_version=0)
    status = observed.get("status")
    reason = observed.get("error") or "小红书推荐页没有返回可读取的笔记。"
    if status in {"login_required", "verification_required"} or (headed and status == "expired"):
        return queue.pause(lease, {"kind": "xiaohongshu_login", "reason": status,
                                   "summary": f"{reason} 请在 DeepHeart 控制台打开登录窗口，完成后会继续读取原任务。"})
    if status == "access_restricted":
        code = observed.get("reason_code")
        if isinstance(code, str) and code.isascii() and code.isdigit() and len(code) <= 8 and code not in reason:
            reason += f"（平台代码 {code}）"
        if listing:
            return queue.fail(lease, reason, steer_version=0, public_summary=reason)
        summary = f"{reason} 未能打开并核实笔记详情。"
        card = verified_xiaohongshu_card(observed.get("observed_card"))
        if card:
            summary += f"\n推荐页已显示《{card['title']}》\n{card['url']}"
        return queue.fail(lease, summary, steer_version=0, public_summary=summary)
    if status != "completed":
        return queue.fail(lease, reason, steer_version=0, public_summary=reason)
    try:
        if listing:
            cards = verified_xiaohongshu_cards(observed, limit)
            summary = f"推荐页当前可见 {len(cards)} 条：" + "".join(
                f"\n{i}. {card['title']}\n{card['url']}" for i, card in enumerate(cards, 1))
            return queue.finish(lease, {"tool": call["tool"], "cards": cards, "summary": summary,
                                        "proof": "visible_feed_cards"}, steer_version=0)
        note = verified_xiaohongshu_note(observed)
    except ValueError:
        return queue.fail(lease, evidence_error, steer_version=0, public_summary=evidence_error)
    return queue.finish(lease, {"tool": call["tool"], "title": note["title"], "url": note["url"], "detail_status": note["detail_status"],
                                "summary": note["title"] + "\n" + note["url"], "proof": "已打开官方推荐卡片并核验笔记详情"},
                        steer_version=0)


def search_articles(queue, lease, state_dir, stopped):
    call = lease.task.payload["tool_call"]
    from deepheart.capabilities.browser.browser import search_csdn
    from deepheart.runtime.sandbox import ToolBlockedError, ToolExecutionError
    try:
        result = search_csdn(state_dir, call["arguments"]["query"], None)
    except (OSError, ValueError, ToolBlockedError, ToolExecutionError) as exc:
        return queue.fail(lease, f"CSDN 浏览器无法启动：{exc}")
    if stopped():
        return queue.fail(lease, "任务已停止或当前私聊的 Bot 授权已停用。", steer_version=0)
    if result.get("status") != "completed" or not result.get("title") or not result.get("url"):
        return queue.fail(lease, result.get("error") or "CSDN 没有返回可核验的文章标题。")
    return queue.finish(lease, {"tool": call["tool"], "title": result["title"], "url": result["url"],
                                "summary": result["title"] + "\n" + result["url"],
                                "proof": result.get("source") or "CSDN 搜索结果"}, steer_version=0)


PUBLIC_READS = {
    "csdn.search_articles": PublicRead(ArticleSearch, search_articles),
    "xiaohongshu.read_feed": PublicRead(RecommendedNote, read_recommendations),
    "xiaohongshu.list_feed_cards": PublicRead(RecommendedCards, read_recommendations),
    "browser.read_page": PublicRead(PublicPage, read_page),
}
