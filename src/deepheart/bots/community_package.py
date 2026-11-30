"""Portable public Bot packages shared by the catalog and the local console."""

import os
from urllib.parse import urlsplit
from uuid import UUID

from deepheart.bots.recipes import validate_recipe
from deepheart.runtime.storage.store import submission_digest


DRAFT = "deepheart.bot/1"
PUBLISHED = "deepheart.community.bot/1"
MAX_PACKAGE = 1024 * 1024


def origin() -> str:
    value = os.environ.get("DEEPHEART_COMMUNITY_URL", "http://localhost:8766").rstrip("/")
    parsed = urlsplit(value)
    local_http = parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    if (not parsed.hostname or (parsed.scheme != "https" and not local_http) or parsed.username is not None
            or parsed.password is not None or parsed.path or parsed.query or parsed.fragment):
        raise ValueError("社区地址须为 HTTPS 源地址，本机测试可使用 HTTP。")
    return value


def draft_parts(package):
    if not isinstance(package, dict) or set(package) != {"format", "source_id", "recipe"} or package["format"] != DRAFT:
        raise ValueError("请选择从助手配置导出的社区 Bot 包。")
    source = UUID(str(package["source_id"]))
    recipe = package["recipe"]
    if not isinstance(recipe, dict):
        raise ValueError("Bot 包缺少配方。")
    validate_recipe(recipe)
    if not recipe["blueprint"]["prompt"] or not recipe["blueprint"]["prompt"]["text"].strip():
        raise ValueError("公开使用说明不能为空。")
    return source, recipe, submission_digest(recipe)
