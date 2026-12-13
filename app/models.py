"""Pydantic v2 数据模型与抓取配置契约。"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from . import config

# ---------------------------------------------------------------------------
# URL 解析
# ---------------------------------------------------------------------------

_STATUS_PATH_RE = re.compile(
    r"^/(?P<user>[A-Za-z0-9_]{1,20})/status(?:es)?/(?P<id>\d{1,25})",
    re.IGNORECASE,
)

_ID_ONLY_RE = re.compile(r"^\d{1,25}$")


def parse_tweet_url(url: str) -> str:
    """从帖子 URL 中提取根推文 ID（字符串）。

    兼容 ``x.com`` / ``twitter.com`` / ``mobile.twitter.com`` / ``www.*`` 以及
    带任意 query 参数、末尾斜杠、fragment 的形式；也接受裸 ID。
    """
    if not url or not url.strip():
        raise ValueError("帖子 URL 不能为空")

    raw = url.strip()

    # 裸 ID 输入
    if _ID_ONLY_RE.match(raw):
        return raw

    # 补全协议，便于 urlsplit 处理
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", raw):
        raw = "https://" + raw.lstrip("/")

    # 去掉 query 与 fragment 后再匹配路径
    path = raw.split("?", 1)[0].split("#", 1)[0]

    # 去掉 scheme://host
    if "://" in path:
        path = path.split("://", 1)[1]
        if "/" in path:
            path = "/" + path.split("/", 1)[1]
        else:
            path = "/"

    match = _STATUS_PATH_RE.match(path)
    if match:
        return match.group("id")

    # 最后兜底：在整串里找 /status/<digits>
    loose = re.search(r"/status(?:es)?/(\d{1,25})", path, re.IGNORECASE)
    if loose:
        return loose.group(1)

    raise ValueError(f"无法从 URL 中解析出推文 ID: {url!r}")


def canonical_status_url(root_id: str, screen_name: str = "") -> str:
    """生成规范化的 ``https://x.com/{user}/status/{id}`` 链接。"""
    if screen_name:
        return f"https://x.com/{screen_name}/status/{root_id}"
    return f"https://x.com/i/status/{root_id}"


def normalize_tweet_url(url: str, root_id: str = "") -> str:
    """把用户输入（完整 URL / 无协议 URL / 裸推文 ID）规整为可打开的 ``https://`` 链接。"""
    raw = (url or "").strip()
    if not raw:
        return canonical_status_url(root_id) if root_id else ""
    if _ID_ONLY_RE.match(raw):
        return canonical_status_url(root_id or raw)

    candidate = raw
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", candidate):
        candidate = "https://" + candidate.lstrip("/")

    from urllib.parse import urlparse

    parsed = urlparse(candidate)
    host = (parsed.hostname or "").lower()
    if host in config.X_HOSTS or host.endswith(".x.com") or host.endswith(".twitter.com"):
        if "/status" in (parsed.path or "").lower():
            return candidate
    if root_id:
        return canonical_status_url(root_id)
    return candidate


def utc_now_iso() -> str:
    """当前 UTC 时间的 ISO-8601 字符串（以 Z 结尾）。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# 推文数据模型
# ---------------------------------------------------------------------------

class Author(BaseModel):
    """推文作者。"""

    id: str = ""
    name: str = ""
    screen_name: str = ""
    avatar_url: str = ""


class Media(BaseModel):
    """推文附带的图片 / 视频 / 动图。"""

    type: Literal["photo", "video", "animated_gif"] = "photo"
    url: str = ""
    thumbnail_url: str | None = None


class QuotedTweet(BaseModel):
    """引用推文的精简信息（仅展开 1 层）。"""

    id: str = ""
    author_name: str = ""
    author_screen_name: str = ""
    created_at_iso: str = ""
    text: str = ""
    url: str = ""


class Metrics(BaseModel):
    """互动统计。"""

    reply_count: int = 0
    retweet_count: int = 0
    like_count: int = 0
    quote_count: int = 0
    view_count: int = 0


class Tweet(BaseModel):
    """一条推文（树节点）。"""

    id: str
    conversation_id: str = ""
    in_reply_to_id: str | None = None
    in_reply_to_screen_name: str | None = None
    depth: int = 0
    created_at_iso: str = ""
    created_at_raw: str = ""
    url: str = ""
    author: Author = Field(default_factory=Author)
    text: str = ""
    media: list[Media] = Field(default_factory=list)
    quoted_tweet: QuotedTweet | None = None
    metrics: Metrics = Field(default_factory=Metrics)
    replies: list["Tweet"] = Field(default_factory=list)

    def sort_key(self) -> tuple[str, int]:
        """稳定排序键：``(created_at_iso, int(id))``。"""
        try:
            numeric_id = int(self.id)
        except (TypeError, ValueError):
            numeric_id = 0
        return (self.created_at_iso, numeric_id)


Tweet.model_rebuild()


# ---------------------------------------------------------------------------
# 抓取结果契约
# ---------------------------------------------------------------------------

class ScrapeMeta(BaseModel):
    """任务元信息。"""

    source_url: str = ""
    root_id: str = ""
    scraped_at: str = ""
    engine_used: str = ""
    ranking_modes: list[str] = Field(default_factory=list)
    max_depth: int = config.DEFAULT_MAX_DEPTH
    total_tweets: int = 0
    reply_count_captured: int = 0
    ancestor_count: int = 0
    orphan_count: int = 0
    unavailable_count: int = 0
    truncated: bool = False
    stop_reason: str = ""


class ScrapeResult(BaseModel):
    """树状导出的完整结构。"""

    meta: ScrapeMeta = Field(default_factory=ScrapeMeta)
    ancestors: list[Tweet] = Field(default_factory=list)
    root: Tweet
    orphan_replies: list[Tweet] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 抓取配置与任务状态
# ---------------------------------------------------------------------------

class ScrapeConfig(BaseModel):
    """一次抓取任务的参数。"""

    url: str = ""
    root_id: str = ""
    strategy: Literal["smart", "scroll"] = "smart"
    max_depth: int = Field(default=config.DEFAULT_MAX_DEPTH, ge=0, le=50)
    max_tweets: int = Field(default=config.DEFAULT_MAX_TWEETS, ge=0)
    multi_ranking: bool = True
    include_spam: bool = False
    headless: bool = False
    speed: Literal["safe", "balanced", "fast"] = "balanced"
    cdp_url: str = ""

    @field_validator("cdp_url")
    @classmethod
    def _validate_cdp_url(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if cleaned and not cleaned.lower().startswith(("http://", "https://", "ws://", "wss://")):
            raise ValueError("CDP 地址必须以 http://、https://、ws:// 或 wss:// 开头")
        return cleaned

    def ranking_modes(self) -> list[str]:
        """根据开关返回实际使用的 rankingMode 列表。"""
        if self.multi_ranking:
            return list(config.DEFAULT_RANKING_MODES)
        return [config.ALL_RANKING_MODES[0]]


class TaskState(BaseModel):
    """SSE 推送的任务状态快照。"""

    task_id: str
    status: Literal["pending", "running", "stopping", "completed", "failed", "stopped"] = "pending"
    message: str = ""
    captured_count: int = 0
    total_count: int = 0
    queue_size: int = 0
    depth: int = 0
    round_index: int = 0
    requests_made: int = 0
    engine_used: str = ""
    rate_limit_wait_sec: float | None = None
    rate_limit_remaining: int | None = None
    output_json: str | None = None
    output_md: str | None = None
    stop_reason: str = ""
    error: str | None = None
    updated_at: str = ""


class HistoryEntry(BaseModel):
    """历史输出文件摘要。"""

    filename: str = ""
    kind: Literal["json", "md"] = "json"
    size: int = 0
    modified_at: str = ""
    meta: ScrapeMeta | None = None


def coerce_int(value: Any, default: int = 0) -> int:
    """把任意 GraphQL 数值字段安全转成 int。"""
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
