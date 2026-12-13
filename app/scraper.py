"""双引擎抓取器。

* **主引擎**：页内同源 ``fetch`` 直接调用 GraphQL ``TweetDetail``，按游标翻页、
  可选多 ``rankingMode`` 合并、并对子楼层做 BFS 下钻。
* **回退引擎**：真人节流滚动 + 点击「显示更多回复」+ 被动拦截响应。

两者共享同一套原始响应落盘、限速、取消与登录失效检测逻辑。
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, quote, urlparse

from . import config
from .auth import AuthManager
from .models import ScrapeConfig, Tweet, normalize_tweet_url, parse_tweet_url
from .parser import parse_graphql_payload
from .pw_runtime import run_in_playwright_loop
from .rate_limiter import RateLimiter

__all__ = ["Scraper", "ScrapeOutcome", "rebuild_from_raw", "rebuild_from_raw_with_meta"]

EventCallback = Callable[[dict], Awaitable[None]]

#: 页内 fetch 脚本（在页面上下文执行，自动带上 Cookie 与浏览器指纹，带 AbortController 超时防挂死）
FETCH_SCRIPT = """
async (arg) => {
    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    const timeoutMs = (arg && arg.timeoutMs) ? arg.timeoutMs : 20000;
    let timer = null;
    if (controller) {
        timer = setTimeout(() => controller.abort(), timeoutMs);
    }
    try {
        const opts = {
            method: 'GET',
            headers: arg.headers,
            credentials: 'include',
            referrer: 'https://x.com/',
        };
        if (controller) {
            opts.signal = controller.signal;
        }
        const response = await fetch(arg.url, opts);
        const body = await response.text();
        const headers = {};
        try {
            response.headers.forEach((value, key) => { headers[key] = value; });
        } catch (e) { /* ignore */ }
        return { ok: response.ok, status: response.status, headers: headers, body: body };
    } catch (error) {
        return { ok: false, status: 0, headers: {}, body: '', error: String(error) };
    } finally {
        if (timer !== null) {
            clearTimeout(timer);
        }
    }
}
"""

#: 向下翻页游标优先级（不包含向上翻页的 Top）
CURSOR_PRIORITY = ("Bottom", "ShowMoreThreads", "ShowMore", "ShowMoreThreadsPrompt")

#: X.com Web 客户端公开 Bearer Token（嗅探不到请求头时兜底）
PUBLIC_WEB_BEARER_TOKEN = (
    "Bearer AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs"
    "%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
)

#: 匹配 /i/api/graphql/<queryId>/TweetDetail
_TWEET_DETAIL_PATH_RE = re.compile(r"/i/api/graphql/([^/]+)/TweetDetail", re.IGNORECASE)


@dataclass
class ScrapeOutcome:
    """一次抓取的结果摘要。"""

    tweets: list[Tweet] = field(default_factory=list)
    engine_used: str = ""
    stop_reason: str = ""
    truncated: bool = False
    unavailable_count: int = 0
    ranking_modes: list[str] = field(default_factory=list)
    error: str | None = None
    login_expired: bool = False
    max_depth_reached: int = 0

    @property
    def captured_count(self) -> int:
        return len({tweet.id for tweet in self.tweets if tweet.id})


def _merge_tweet(base: Tweet, other: Tweet) -> Tweet:
    """合并同一条推文的两个副本。

    以 ``base`` 为主：正文取更长的一份，其余字段用另一份里独有的非空值补齐，
    避免「更完整但字段更少」的副本把已有信息覆盖掉。
    """
    merged = base.model_copy(deep=True)
    if len(other.text or "") > len(merged.text or ""):
        merged.text = other.text
    if not merged.in_reply_to_id and other.in_reply_to_id:
        merged.in_reply_to_id = other.in_reply_to_id
    if not merged.in_reply_to_screen_name and other.in_reply_to_screen_name:
        merged.in_reply_to_screen_name = other.in_reply_to_screen_name
    if not merged.conversation_id and other.conversation_id:
        merged.conversation_id = other.conversation_id
    if not merged.created_at_iso and other.created_at_iso:
        merged.created_at_iso = other.created_at_iso
        merged.created_at_raw = merged.created_at_raw or other.created_at_raw
    if not merged.author.screen_name and other.author.screen_name:
        merged.author.screen_name = other.author.screen_name
    if not merged.author.name and other.author.name:
        merged.author.name = other.author.name
    if not merged.author.avatar_url and other.author.avatar_url:
        merged.author.avatar_url = other.author.avatar_url
    if not merged.author.id and other.author.id:
        merged.author.id = other.author.id
    if not merged.media and other.media:
        merged.media = other.media
    if merged.quoted_tweet is None and other.quoted_tweet is not None:
        merged.quoted_tweet = other.quoted_tweet
    merged.metrics.reply_count = max(merged.metrics.reply_count, other.metrics.reply_count)
    merged.metrics.retweet_count = max(merged.metrics.retweet_count, other.metrics.retweet_count)
    merged.metrics.like_count = max(merged.metrics.like_count, other.metrics.like_count)
    merged.metrics.quote_count = max(merged.metrics.quote_count, other.metrics.quote_count)
    merged.metrics.view_count = max(merged.metrics.view_count, other.metrics.view_count)
    return merged


class Scraper:
    """执行一次抓取任务。"""

    def __init__(
        self,
        cfg: ScrapeConfig,
        task_id: str,
        *,
        on_event: EventCallback | None = None,
        cancel_event: threading.Event | None = None,
        auth: AuthManager | None = None,
    ) -> None:
        self.cfg = cfg
        self.task_id = task_id
        self.on_event = on_event
        # 使用线程安全的 Event：抓取可能运行在独立的 Playwright 线程里
        self.cancel_event = cancel_event or threading.Event()
        self.auth = auth or AuthManager()

        self.tweets: dict[str, Tweet] = {}
        #: O(1) 父子索引：parent_id -> set(child_tweet_id)
        self._children_by_parent: dict[str, set[str]] = {}
        self.unavailable_count = 0
        self.max_depth_reached = 0
        self.truncated = False
        self.engine_used = "graphql_bfs" if cfg.strategy == "smart" else "scroll"
        self.stop_reason = ""
        self.error: str | None = None
        self.login_expired = False
        self.requests_made = 0
        self.skipped_bfs = 0
        self._last_fetch_mono = 0.0

        self.ranking_modes = cfg.ranking_modes()

        # 运行时嗅探结果
        self.graphql_endpoint = ""
        self.query_id = ""
        self.variables_template: dict[str, Any] = {}
        self.features_raw = ""
        self.field_toggles = ""
        self.auth_header = ""
        self.csrf_token = ""
        self.request_headers: dict[str, str] = {}

        # 首屏由浏览器自动发出的根帖 TweetDetail 状态（供主引擎跳过重复的第 1 页）
        self._initial_root_mode = ""
        self._initial_root_cursors: dict[str, str] = {}
        self._initial_root_spam_cursors: set[str] = set()
        self._initial_root_terminated = False

        # 最近一次 _ingest_payload 的元状态
        self._last_batch_terminated_bottom = False
        self._last_batch_spam_cursors: set[str] = set()
        self._last_batch_tweet_count = 0

        # 正在由 _page_fetch 主动发起的 URL（防止 _on_response 重复摄取）
        self._active_page_fetches: dict[str, int] = {}
        self._inflight_ingests: int = 0

        # 每个排序模式独立的游标集合 + 最近一次收到的游标
        self.cursors: dict[str, dict[str, str]] = {mode: {} for mode in self.ranking_modes}
        self.latest_cursors: dict[str, str] = {}

        self.raw_dir = config.RAW_CAPTURES_DIR / task_id
        self._raw_index = 0
        self._raw_manifest: list[dict] = []
        #: 后台日志推送任务的强引用（fire-and-forget 需要保活）
        self._pending: set[asyncio.Task] = set()

        wait_range = (
            config.GRAPHQL_WAIT_RANGES.get(cfg.speed, config.GRAPHQL_WAIT_RANGES["balanced"])
            if cfg.strategy == "smart"
            else config.SCROLL_WAIT_RANGE
        )
        self.rate_limiter = RateLimiter(
            on_wait=self._on_rate_limit_wait,
            on_log=self._log_sync,
            wait_range=wait_range,
            cancel_event=self.cancel_event,
        )

    # ------------------------------------------------------------------
    # 事件
    # ------------------------------------------------------------------
    async def _emit(self, event: dict) -> None:
        if self.on_event is None:
            return
        try:
            await self.on_event(event)
        except Exception:  # noqa: BLE001 - 事件推送失败不影响抓取
            pass

    def _log_sync(self, message: str) -> None:
        """供非 async 回调（限速器）使用的日志入口。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(
            self._emit({"type": "log", "level": "info", "message": message})
        )
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _log(self, message: str, level: str = "info") -> None:
        await self._emit({"type": "log", "level": level, "message": message})

    async def _on_rate_limit_wait(self, remaining: float, reset_at: float) -> None:
        await self._emit(
            {
                "type": "rate_limit",
                "remaining": round(remaining, 1),
                "reset_at": reset_at,
            }
        )

    async def _progress(self, **extra: Any) -> None:
        payload: dict[str, Any] = {
            "type": "progress",
            "captured_count": len(self.tweets),
            "queue_size": 0,
            "depth": 0,
            "round_index": 0,
            "requests_made": self.requests_made,
            "rate_limit_remaining": self.rate_limiter.state.quota_remaining,
            "engine_used": self.engine_used,
        }
        payload.update(extra)
        await self._emit(payload)

    # ------------------------------------------------------------------
    # 原始响应落盘
    # ------------------------------------------------------------------
    def _save_raw(self, payload: Any, source_url: str, label: str) -> Path:
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self._raw_index += 1
        stamp = datetime.now(timezone.utc).strftime("%H%M%S")
        path = self.raw_dir / f"{self._raw_index:04d}_{stamp}_{label}.json"
        try:
            # 紧凑 JSON：减少约 50% 磁盘占用与 3~4x 序列化写入耗时，同时保持合法可读
            path.write_text(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
        except OSError:
            return path
        self._raw_manifest.append(
            {
                "file": path.name,
                "source_url": source_url,
                "label": label,
                "saved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        )
        self._write_manifest()
        return path

    def _write_manifest(self) -> None:
        try:
            self.raw_dir.mkdir(parents=True, exist_ok=True)
            (self.raw_dir / "manifest.json").write_text(
                json.dumps(
                    {
                        "task_id": self.task_id,
                        "source_url": self.cfg.url,
                        "root_id": self.cfg.root_id,
                        "captures": self._raw_manifest,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                encoding="utf-8",
            )
        except OSError:
            pass

    # ------------------------------------------------------------------
    # 解析与去重
    # ------------------------------------------------------------------
    async def _ingest_payload(
        self, payload: Any, source_url: str = "", label: str = "graphql"
    ) -> tuple[int, dict[str, str]]:
        """解析并合并一个 GraphQL 响应。

        返回 ``(新增推文数量, 游标字典)``。
        """
        if payload is None:
            self._last_batch_terminated_bottom = False
            self._last_batch_spam_cursors = set()
            self._last_batch_tweet_count = 0
            return 0, {}
        # 落盘可能写入数百 KB 的 JSON，放到线程池避免阻塞事件循环
        await asyncio.to_thread(self._save_raw, payload, source_url, label)

        batch = parse_graphql_payload(payload)
        self.unavailable_count += batch.unavailable_count
        self._last_batch_terminated_bottom = batch.terminated_bottom
        self._last_batch_spam_cursors = set(batch.spam_cursor_types)
        self._last_batch_tweet_count = len(batch.tweets)

        added = 0
        for tweet in batch.tweets:
            if not tweet.id:
                continue
            existing = self.tweets.get(tweet.id)
            if existing is None:
                self.tweets[tweet.id] = tweet
                added += 1
                stored = tweet
            else:
                # 合并而不是整条替换：更新更长的正文，同时保留另一份里独有的字段
                merged = _merge_tweet(existing, tweet)
                self.tweets[tweet.id] = merged
                stored = merged

            if stored.in_reply_to_id:
                self._children_by_parent.setdefault(stored.in_reply_to_id, set()).add(
                    stored.id
                )

        self.latest_cursors.update(batch.cursors)

        if batch.conversation_id and not self.cfg.root_id:
            self.cfg.root_id = batch.conversation_id

        return added, dict(batch.cursors)

    # ------------------------------------------------------------------
    # 运行时嗅探
    # ------------------------------------------------------------------
    def _sniff(self, url: str, headers: dict[str, str] | None) -> None:
        """从真实 TweetDetail 请求中提取 queryId / variables / features / fieldToggles / 请求头。"""
        try:
            parsed = urlparse(url)
        except ValueError:
            return
        query = parse_qs(parsed.query)

        # 仅在 TweetDetail 路径下记录主端点与 queryId，避免被 ModeratedTimeline 覆盖
        path_match = _TWEET_DETAIL_PATH_RE.search(parsed.path or "")
        if path_match:
            if not self.query_id:
                self.query_id = path_match.group(1)
            if not self.graphql_endpoint:
                self.graphql_endpoint = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        elif query.get("queryId") and not self.query_id:
            self.query_id = query["queryId"][0]
            if not self.graphql_endpoint and parsed.path:
                self.graphql_endpoint = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

        if path_match or "TweetDetail" in (parsed.path or ""):
            if query.get("variables") and not self.variables_template:
                try:
                    loaded_vars = json.loads(query["variables"][0])
                    if isinstance(loaded_vars, dict):
                        loaded_vars.pop("cursor", None)
                        self.variables_template = loaded_vars
                except (TypeError, ValueError):
                    pass
            if query.get("features") and not self.features_raw:
                self.features_raw = query["features"][0]
            if query.get("fieldToggles") and not self.field_toggles:
                self.field_toggles = query["fieldToggles"][0]

        lowered = {k.lower(): v for k, v in (headers or {}).items()}
        if lowered.get("authorization") and not self.auth_header:
            self.auth_header = lowered["authorization"]
        if lowered.get("x-csrf-token") and not self.csrf_token:
            self.csrf_token = lowered["x-csrf-token"]
        if lowered:
            self.request_headers = lowered

    def _build_request_headers(self) -> dict[str, str]:
        headers = {
            "accept": "application/json",
            "authorization": self.auth_header or PUBLIC_WEB_BEARER_TOKEN,
            "x-twitter-active-user": "yes",
            "x-twitter-client-language": "zh-cn",
        }
        if self.csrf_token:
            headers["x-csrf-token"] = self.csrf_token
            headers["x-twitter-auth-type"] = "OAuth2Session"
        return headers

    def _build_graphql_url(
        self,
        focal_tweet_id: str,
        ranking_mode: str,
        cursor: str = "",
    ) -> str:
        """构造符合 X.com 真实协议的 TweetDetail GraphQL 请求地址。"""
        if not self.graphql_endpoint or not self.query_id:
            return ""

        if self.variables_template:
            variables: dict[str, Any] = dict(self.variables_template)
        else:
            variables = {
                "with_rux_injections": False,
                "includePromotedContent": True,
                "withCommunity": True,
                "withQuickPromoteEligibilityTweetFields": True,
                "withBirdwatchNotes": True,
                "withVoice": True,
            }
        variables["focalTweetId"] = focal_tweet_id
        variables["rankingMode"] = ranking_mode
        if cursor:
            variables["cursor"] = cursor
        else:
            variables.pop("cursor", None)

        features_str = self.features_raw or json.dumps(
            {
                "responsive_web_graphql_timeline_navigation_enabled": True,
                "longform_notetweets_consumption_enabled": True,
                "view_counts_everywhere_api_enabled": True,
                "responsive_web_edit_tweet_api_enabled": True,
            },
            separators=(",", ":"),
        )

        params = [
            ("variables", json.dumps(variables, separators=(",", ":"))),
            ("features", features_str),
        ]
        if self.field_toggles:
            params.append(("fieldToggles", self.field_toggles))

        query_string = "&".join(
            f"{key}={quote(str(value), safe='')}" for key, value in params
        )
        return f"{self.graphql_endpoint}?{query_string}"

    # ------------------------------------------------------------------
    # 页内 fetch
    # ------------------------------------------------------------------
    async def _page_fetch(self, page, url: str) -> dict[str, Any] | None:
        """在页面上下文中发起同源 fetch（带超时防挂死，自动标记避免 _on_response 重复摄取）。"""
        headers = self._build_request_headers()
        self._active_page_fetches[url] = self._active_page_fetches.get(url, 0) + 1
        self.requests_made += 1
        self._last_fetch_mono = time.monotonic()
        timeout_sec = (config.GRAPHQL_FETCH_TIMEOUT_MS / 1000.0) + 5.0
        try:
            result = await asyncio.wait_for(
                page.evaluate(
                    FETCH_SCRIPT,
                    {
                        "url": url,
                        "headers": headers,
                        "timeoutMs": config.GRAPHQL_FETCH_TIMEOUT_MS,
                    },
                ),
                timeout=timeout_sec,
            )
        except asyncio.TimeoutError:
            await self._log(
                f"页内 fetch 超时（>{config.GRAPHQL_FETCH_TIMEOUT_MS // 1000}s），已中止本次请求。",
                "warn",
            )
            return None
        except Exception as exc:  # noqa: BLE001
            await self._log(f"页内 fetch 执行异常: {exc}", "warn")
            return None
        finally:
            self._last_fetch_mono = time.monotonic()
            remaining = self._active_page_fetches.get(url, 1) - 1
            if remaining <= 0:
                self._active_page_fetches.pop(url, None)
            else:
                self._active_page_fetches[url] = remaining
        return result if isinstance(result, dict) else None

    # ------------------------------------------------------------------
    # 响应拦截
    # ------------------------------------------------------------------
    async def _on_response(self, response) -> None:
        """拦截页面自身发出的 TweetDetail / ModeratedTimeline 响应。"""
        try:
            url = response.url
        except Exception:  # noqa: BLE001
            return

        if "TweetDetail" not in url and "ModeratedTimeline" not in url:
            return

        # 主动由 _page_fetch 发起的请求由 _fetch_conversation 自己处理，避免双重落盘和 added=0
        if self._active_page_fetches.get(url, 0) > 0:
            return

        try:
            resp_headers = await response.all_headers()
        except Exception:  # noqa: BLE001
            resp_headers = {}

        req_headers: dict[str, str] = {}
        request_obj = getattr(response, "request", None)
        if request_obj is not None:
            try:
                req_headers = await request_obj.all_headers()
            except Exception:  # noqa: BLE001
                req_headers = {}

        status = getattr(response, "status", 0) or 0
        self.rate_limiter.observe_headers(resp_headers)
        if status == 429:
            if not await self.rate_limiter.handle_response(429, resp_headers):
                if not self.cancel_event.is_set():
                    self.stop_reason = "rate_limited"
                self.cancel_event.set()
            return
        if status in (401, 403):
            await self._log(f"接口返回 {status}（{url.split('?')[0]}）", "warn")

        try:
            payload = await response.json()
        except Exception:  # noqa: BLE001
            return

        self._sniff(url, req_headers)

        label = "tweetdetail" if "TweetDetail" in url else "moderatedtimeline"
        self._inflight_ingests += 1
        try:
            added, cursors = await self._ingest_payload(payload, url, label)
            # 记录首屏由页面自动发出的根帖 TweetDetail 游标与终止状态，供主引擎免重复拉取第 1 页
            if label == "tweetdetail" and not self._initial_root_mode:
                try:
                    qs = parse_qs(urlparse(url).query)
                    raw_vars = qs.get("variables", ["{}"])[0]
                    parsed_vars = json.loads(raw_vars)
                    if (
                        isinstance(parsed_vars, dict)
                        and str(parsed_vars.get("focalTweetId") or "") == self.cfg.root_id
                        and not parsed_vars.get("cursor")
                    ):
                        self._initial_root_mode = str(
                            parsed_vars.get("rankingMode") or "Relevance"
                        )
                        self._initial_root_cursors = dict(cursors)
                        self._initial_root_spam_cursors = set(self._last_batch_spam_cursors)
                        self._initial_root_terminated = self._last_batch_terminated_bottom
                        if self._last_fetch_mono == 0.0:
                            self._last_fetch_mono = time.monotonic()
                except (ValueError, TypeError):
                    pass
        finally:
            self._inflight_ingests = max(0, self._inflight_ingests - 1)
        if added:
            await self._log(
                f"拦截到 {label} 响应，新增 {added} 条（累计 {len(self.tweets)}）"
            )
        await self._progress()

    # ------------------------------------------------------------------
    # 登录失效检测
    # ------------------------------------------------------------------
    async def _check_login_state(self, page) -> bool:
        """检测是否被重定向到登录页。返回 ``True`` 表示登录已失效。"""
        try:
            current = page.url or ""
        except Exception:  # noqa: BLE001
            return False
        if "/i/flow/login" in current:
            self.login_expired = True
            await self._log("检测到登录态失效（跳转至登录页），请重新登录。", "error")
            return True
        return False

    # ------------------------------------------------------------------
    # 主引擎
    # ------------------------------------------------------------------
    def _pick_cursor(
        self,
        cursors: dict[str, str],
        spam_cursor_types: set[str] | None = None,
        *,
        after_terminate: bool = False,
    ) -> str:
        """按优先级选取下一个向下翻页游标，并严格遵循 ``include_spam`` 开关。

        当 ``after_terminate=True``（已收到 ``TimelineTerminateTimeline(Bottom)``）时，
        仅允许继续拉取时间线级的 ``ShowMoreThreads`` / ``ShowMoreThreadsPrompt``
        （且受 ``include_spam`` 约束），绝不再续拉 ``Bottom`` 或模块内的 ``ShowMore``。
        """
        spam_types = spam_cursor_types or set()
        candidates = (
            ("ShowMoreThreads", "ShowMoreThreadsPrompt")
            if after_terminate
            else CURSOR_PRIORITY
        )
        for key in candidates:
            if not self.cfg.include_spam and (
                key == "ShowMoreThreadsPrompt" or key in spam_types
            ):
                continue
            value = cursors.get(key)
            if value:
                return value
        return ""

    async def _pace_before_fetch(self) -> bool:
        """在发起下一次 GraphQL 请求前执行自适应节流，扣除上次请求的自然耗时。"""
        if self.cancel_event.is_set():
            return False
        if self._last_fetch_mono > 0.0:
            target = self.rate_limiter.next_delay()
            elapsed = time.monotonic() - self._last_fetch_mono
            wait = target - elapsed
            if wait > 0:
                return await self._sleep_cancelable(wait)
        return not self.cancel_event.is_set()

    def _captured_direct_children(self, tweet_id: str) -> set[str]:
        return self._children_by_parent.get(tweet_id, set())

    def _needs_reply_fetch(self, tweet_id: str) -> bool:
        """判断该推文是否还有未抓全的直属子回复需要发起 GraphQL 请求。"""
        tweet = self.tweets.get(tweet_id)
        if tweet is None:
            return False
        reply_count = tweet.metrics.reply_count
        captured = len(self._captured_direct_children(tweet_id))
        if reply_count > 0:
            return captured < reply_count
        return False

    async def _fetch_conversation(
        self,
        page,
        focal_tweet_id: str,
        ranking_mode: str,
        cursor: str = "",
    ) -> tuple[int, dict[str, str]]:
        """页内 fetch 一次 GraphQL 请求（命中可接受的 429 等待后自动重试）。

        返回 ``(新增条数, 游标)``；新增条数为 ``-1`` 表示请求被拒绝或限流中止。
        """
        url = self._build_graphql_url(focal_tweet_id, ranking_mode, cursor)
        if not url:
            return 0, {}

        max_attempts = 3
        for attempt in range(max_attempts):
            if self.cancel_event.is_set():
                return 0, {}
            response = await self._page_fetch(page, url)
            if response is None:
                return 0, {}

            status = response.get("status") or 0
            headers = response.get("headers") or {}
            self.rate_limiter.observe_headers(headers)

            if status == 429:
                if not await self.rate_limiter.handle_response(429, headers):
                    self.stop_reason = "rate_limited"
                    self.cancel_event.set()
                    return -1, {}
                if attempt + 1 < max_attempts and not self.cancel_event.is_set():
                    await self._log("限流倒计时结束，正在重试本次 GraphQL 请求……")
                    continue
                return 0, {}
            if status in (403, 404):
                await self._log(
                    f"GraphQL 请求被拒绝（HTTP {status}），可能需要事务签名校验。", "warn"
                )
                return -1, {}
            if status >= 400 or not response.get("body"):
                await self._log(f"GraphQL 请求失败（HTTP {status}）", "warn")
                return 0, {}

            try:
                payload = json.loads(response["body"])
            except (TypeError, ValueError):
                await self._log("GraphQL 响应不是合法 JSON", "warn")
                return 0, {}

            added, cursors = await self._ingest_payload(payload, url, "page_fetch")
            # 仅作诊断用途；分页只使用本次响应返回的游标
            self.cursors.setdefault(ranking_mode, {}).update(cursors)
            return added, cursors

        return 0, {}

    async def _run_main_engine(self, page) -> bool:
        """主引擎：页内 GraphQL 翻页 + 多排序合并 + 智能剪枝 BFS 下钻。

        返回 ``True`` 表示抓取已完成，``False`` 表示需要切换到回退引擎。
        """
        if self._reached_max_tweets() or self.cancel_event.is_set():
            return True

        if not self.graphql_endpoint or not self.query_id:
            await self._log("未能嗅探到 GraphQL queryId，转用回退引擎。", "warn")
            return False

        root_id = self.cfg.root_id
        if not root_id:
            await self._log("未能确定根推文 ID，转用回退引擎。", "warn")
            return False

        # --- 主帖翻页（各 rankingMode 分别翻页并按 id 合并） -------------
        for mode in self.ranking_modes:
            if self.cancel_event.is_set() or self._reached_max_tweets():
                break

            cursor = ""
            seen_cursors: set[str] = set()
            stuck = 0
            round_index = 0

            # 复用首屏已拦截的根帖第 1 页，避免重复拉取相同数据
            if mode == self._initial_root_mode and self._initial_root_mode:
                if self._initial_root_terminated:
                    extra_cur = self._pick_cursor(
                        self._initial_root_cursors,
                        self._initial_root_spam_cursors,
                        after_terminate=True,
                    )
                    if not extra_cur:
                        await self._log(
                            f"rankingMode={mode} 首屏已包含全部回复，跳过重复拉取。"
                        )
                        continue
                    cursor = extra_cur
                    seen_cursors.add(extra_cur)
                else:
                    first_next = self._pick_cursor(
                        self._initial_root_cursors,
                        self._initial_root_spam_cursors,
                    )
                    if not first_next:
                        await self._log(
                            f"rankingMode={mode} 首屏已无更多翻页游标，跳过重复拉取。"
                        )
                        continue
                    cursor = first_next
                    seen_cursors.add(first_next)
                    await self._log(
                        f"开始以 rankingMode={mode} 续接翻页（已复用首屏数据）……"
                    )
            else:
                await self._log(f"开始以 rankingMode={mode} 抓取主帖回复流……")

            while True:
                if self.cancel_event.is_set() or self._reached_max_tweets():
                    break
                if not await self._pace_before_fetch():
                    break
                round_index += 1

                added, cursors = await self._fetch_conversation(page, root_id, mode, cursor)
                if added < 0:
                    if self.stop_reason == "rate_limited":
                        await self._log("限流等待超时，停止抓取并导出已抓数据。", "warn")
                        return True
                    await self._log("主引擎请求被拒绝，切换到回退引擎。", "warn")
                    return False
                await self._progress(round_index=round_index, depth=0, queue_size=0)

                terminated = self._last_batch_terminated_bottom
                spam_types = self._last_batch_spam_cursors

                if terminated:
                    # Bottom 方向已明确终止；仅当存在允许抓取的非 Bottom 游标（如 ShowMoreThreads）时继续
                    next_cursor = self._pick_cursor(
                        cursors, spam_types, after_terminate=True
                    )
                    if not next_cursor or next_cursor in seen_cursors:
                        await self._log(f"rankingMode={mode} 已到达回复流底部。")
                        break
                else:
                    next_cursor = self._pick_cursor(cursors, spam_types)
                    if not next_cursor or next_cursor in seen_cursors:
                        await self._log(f"rankingMode={mode} 无更多新游标，翻页结束。")
                        break

                seen_cursors.add(next_cursor)
                cursor = next_cursor
                stuck = 0 if added else stuck + 1

                if stuck >= config.MAX_STUCK_ROUNDS:
                    await self._log(
                        f"rankingMode={mode} 翻页收敛（连续 {stuck} 轮无新增）"
                    )
                    break

        # --- BFS 子楼层下钻 ------------------------------------------------
        if (
            self.cfg.max_depth > 0
            and not self.cancel_event.is_set()
            and not self._reached_max_tweets()
        ):
            queue: list[tuple[str, int]] = []
            queued: set[str] = set()
            root_children = [
                self.tweets[cid]
                for cid in self._captured_direct_children(root_id)
                if cid in self.tweets
            ]
            root_children.sort(key=lambda t: t.sort_key())
            for tweet in root_children:
                if tweet.metrics.reply_count > 0 or bool(
                    self._captured_direct_children(tweet.id)
                ):
                    if tweet.id not in queued:
                        queue.append((tweet.id, 1))
                        queued.add(tweet.id)
            need_count = sum(1 for tid, _ in queue if self._needs_reply_fetch(tid))
            await self._log(
                f"子楼层下钻队列：{len(queue)} 个楼层（其中 {need_count} 个待补抓，"
                f"{len(queue) - need_count} 个直属回复已完整）"
            )

            aborted = False
            while queue:
                if self.cancel_event.is_set() or self._reached_max_tweets():
                    break
                tweet_id, depth = queue.pop(0)
                if depth > self.cfg.max_depth:
                    continue
                self.max_depth_reached = max(self.max_depth_reached, depth)

                # 智能剪枝：直属回复数已全部抓齐时，跳过对该楼层的 API 请求，直接向下遍历子回复
                if not self._needs_reply_fetch(tweet_id):
                    self.skipped_bfs += 1
                else:
                    for mode_idx, mode in enumerate(self.ranking_modes):
                        if self.cancel_event.is_set() or self._reached_max_tweets():
                            break
                        # 首轮排序已补齐该楼层全部直属回复，跳过其余排序模式避免重复请求
                        if mode_idx > 0 and not self._needs_reply_fetch(tweet_id):
                            break

                        sub_cursor = ""
                        sub_seen: set[str] = set()
                        sub_stuck = 0
                        for sub_round in range(1, 15):
                            if self.cancel_event.is_set() or self._reached_max_tweets():
                                break
                            if not await self._pace_before_fetch():
                                break
                            added, sub_cursors = await self._fetch_conversation(
                                page, tweet_id, mode, sub_cursor
                            )
                            if added < 0:
                                if self.stop_reason == "rate_limited":
                                    await self._log("限流等待超时，停止下钻。", "warn")
                                else:
                                    await self._log("BFS 下钻请求被拒绝，停止下钻。", "warn")
                                aborted = True
                                break
                            await self._progress(
                                depth=depth, round_index=sub_round, queue_size=len(queue)
                            )

                            terminated = self._last_batch_terminated_bottom
                            spam_types = self._last_batch_spam_cursors
                            if terminated:
                                next_sub = self._pick_cursor(
                                    sub_cursors, spam_types, after_terminate=True
                                )
                            else:
                                next_sub = self._pick_cursor(sub_cursors, spam_types)

                            if next_sub and next_sub not in sub_seen:
                                sub_seen.add(next_sub)
                                sub_cursor = next_sub
                                sub_stuck = 0 if added else sub_stuck + 1
                            else:
                                break
                            if sub_stuck >= config.MAX_STUCK_ROUNDS:
                                break
                        if aborted:
                            break

                if aborted:
                    break

                # 收集下一层候选（即使本层已剪枝跳过，也要把其已捕获的子回复推入下一层检查）
                if depth < self.cfg.max_depth:
                    child_tweets = [
                        self.tweets[cid]
                        for cid in self._captured_direct_children(tweet_id)
                        if cid in self.tweets
                    ]
                    child_tweets.sort(key=lambda t: t.sort_key())
                    for child in child_tweets:
                        if child.metrics.reply_count <= 0 and not self._captured_direct_children(
                            child.id
                        ):
                            continue
                        if child.id not in queued:
                            queued.add(child.id)
                            queue.append((child.id, depth + 1))

            await self._log(
                f"子楼层下钻完成（智能跳过 {self.skipped_bfs} 个已完整楼层，共发起 {self.requests_made} 次请求）"
            )

        return True

    # ------------------------------------------------------------------
    # 回退引擎
    # ------------------------------------------------------------------
    async def _click_show_more(self, page) -> bool:
        """点击可视区内的「显示更多回复」按钮（以及可选的垃圾回复按钮）。"""
        labels = [
            "Show more replies",
            "Show replies",
            "显示更多回复",
            "显示更多的回复",
            "显示回复",
        ]
        if self.cfg.include_spam:
            labels += [
                "Show probable spam",
                "Show additional replies",
                "显示可能包含垃圾内容的回复",
                "显示可能的垃圾内容",
                "显示更多回复，包括可能包含冒犯性内容",
            ]

        for label in labels:
            try:
                locator = page.get_by_text(label, exact=False).first
                if await locator.count() == 0:
                    continue
                if not await locator.is_visible():
                    continue
                await locator.click(timeout=5000)
                await self._log(f"点击按钮：{label}")
                await page.wait_for_timeout(1500)
                return True
            except Exception:  # noqa: BLE001
                continue
        return False

    async def _run_scroll_engine(self, page, *, is_fallback: bool = True) -> None:
        """回退 / 纯滚动引擎：节流滚动 + 点击按钮 + 被动拦截。"""
        stuck = 0
        low, high = config.SCROLL_VIEWPORT_RANGE
        # 确保滚动引擎使用适合页面渲染的节流区间
        self.rate_limiter.wait_range = config.SCROLL_WAIT_RANGE
        if is_fallback:
            await self._log("切换到回退引擎：滚动 + 被动拦截模式。")
        else:
            await self._log("启动纯滚动拦截模式。")

        for round_index in range(1, 500):
            if self.cancel_event.is_set() or self._reached_max_tweets():
                break
            if await self._check_login_state(page):
                break

            before = len(self.tweets)
            viewport = page.viewport_size or {"width": 1280, "height": 800}
            step = viewport["height"] * random.uniform(low, high)
            try:
                await page.mouse.wheel(0, step)
            except Exception:  # noqa: BLE001
                pass
            if not await self._sleep_cancelable(self.rate_limiter.next_delay()):
                break

            await self._click_show_more(page)

            # 等待正在落盘的异步 _on_response 回调完成，避免误判无新增
            wait_end = time.monotonic() + 1.5
            while self._inflight_ingests > 0 and time.monotonic() < wait_end:
                await asyncio.sleep(0.05)

            added = len(self.tweets) - before
            stuck = 0 if added else stuck + 1
            await self._progress(round_index=round_index, queue_size=0)

            if stuck >= config.MAX_STUCK_ROUNDS:
                await self._log(f"滚动引擎收敛（连续 {stuck} 轮无新增）")
                break

            try:
                at_bottom = await page.evaluate(
                    "() => (window.innerHeight + window.scrollY) >= "
                    "(document.body.scrollHeight - 200)"
                )
            except Exception:  # noqa: BLE001
                at_bottom = False
            if at_bottom and stuck >= 2:
                await self._log("已滚动到页面底部。")
                break

    # ------------------------------------------------------------------
    # 上限与取消
    # ------------------------------------------------------------------
    def _reached_max_tweets(self) -> bool:
        if self.cfg.max_tweets and self.cfg.max_tweets > 0:
            return len(self.tweets) >= self.cfg.max_tweets
        return False

    async def _sleep_cancelable(self, seconds: float) -> bool:
        """可被取消信号打断的等待。

        返回 ``False`` 表示收到取消信号（应尽快收尾）。
        """
        deadline = time.monotonic() + seconds
        while True:
            if self.cancel_event.is_set():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            await asyncio.sleep(min(0.25, remaining))

    # ------------------------------------------------------------------
    # 主流程
    # ------------------------------------------------------------------
    async def run(self) -> ScrapeOutcome:
        """执行抓取。

        Playwright 需要 asyncio 子进程支持（Windows 上仅 ProactorEventLoop），
        这里统一交给 :func:`app.pw_runtime.run_in_playwright_loop` 调度，
        因此无论服务端用 ``uvicorn --reload`` 还是普通模式都能正常拉起浏览器。
        """
        return await run_in_playwright_loop(self._run_impl)

    async def _run_impl(self) -> ScrapeOutcome:
        """抓取主流程（由 :meth:`run` 调度到合适的执行循环）。"""
        playwright = None
        context = None
        browser = None
        page = None
        owned_page = False
        use_cdp = bool(self.cfg.cdp_url)

        if not self.cfg.root_id:
            try:
                self.cfg.root_id = parse_tweet_url(self.cfg.url)
            except ValueError as exc:
                return ScrapeOutcome(error=str(exc), stop_reason="invalid_url")

        self.raw_dir.mkdir(parents=True, exist_ok=True)

        try:
            if use_cdp:
                playwright, browser, context = await self.auth.connect_cdp(self.cfg.cdp_url)
                page = await context.new_page()
                owned_page = True
                await self._log(f"已通过 CDP 接管浏览器：{self.cfg.cdp_url}")
            else:
                playwright, context = await self.auth.launch_context(self.cfg.headless)
                page = context.pages[0] if context.pages else await context.new_page()
                await self._log("已启动本地持久化 Profile 浏览器。")

            page.on("response", self._on_response)

            target_url = normalize_tweet_url(self.cfg.url, self.cfg.root_id)

            await self._log(f"正在打开帖子页面：{target_url}")
            try:
                await page.goto(
                    target_url,
                    wait_until="domcontentloaded",
                    timeout=config.NAVIGATION_TIMEOUT_MS,
                )
            except Exception as exc:  # noqa: BLE001
                hint = ""
                message = str(exc)
                if "ERR_HTTP_RESPONSE_CODE_FAILURE" in message:
                    hint = "（x.com 返回了错误状态码，可能被网络/代理拦截）"
                elif "ERR_NAME_NOT_RESOLVED" in message:
                    hint = "（无法解析 x.com 域名，请检查 DNS 或代理设置）"
                elif "ERR_CONNECTION" in message or "ERR_TIMED_OUT" in message:
                    hint = "（无法连接 x.com，请检查网络连通性）"
                elif "Timeout" in message:
                    hint = "（页面加载超时）"
                await self._log(f"页面打开失败{hint}: {message[:200]}", "error")
                self.error = f"页面打开失败{hint}"
                self.stop_reason = "navigation_failed"
                return ScrapeOutcome(
                    tweets=list(self.tweets.values()),
                    engine_used=self.engine_used,
                    stop_reason=self.stop_reason,
                    truncated=self.truncated,
                    unavailable_count=self.unavailable_count,
                    ranking_modes=list(self.ranking_modes),
                    error=self.error,
                    login_expired=self.login_expired,
                    max_depth_reached=self.max_depth_reached,
                )

            await self._wait_for_first_batch(page)

            if not await self.auth.check_login(context):
                await self._log("未检测到登录 Cookie，抓取结果可能不完整。", "warn")
            elif not self.csrf_token and hasattr(self.auth, "get_ct0"):
                self.csrf_token = await self.auth.get_ct0(context)

            if not self.cancel_event.is_set() and not self._reached_max_tweets():
                if self.cfg.strategy == "smart":
                    main_ok = await self._run_main_engine(page)
                    if not main_ok and not self.cancel_event.is_set() and not self._reached_max_tweets():
                        self.engine_used = "scroll_fallback"
                        await self._run_scroll_engine(page, is_fallback=True)
                else:
                    self.engine_used = "scroll"
                    await self._run_scroll_engine(page, is_fallback=False)

            if await self._check_login_state(page):
                self.login_expired = True

            # 收尾判定（已有明确原因时优先保留）
            if self.stop_reason in ("rate_limited", "login_expired", "navigation_failed"):
                pass
            elif self.cancel_event.is_set():
                self.stop_reason = "cancelled"
            elif self.login_expired:
                self.stop_reason = "login_expired"
            elif self._reached_max_tweets():
                self.stop_reason = "max_tweets"
                self.truncated = True
            else:
                self.stop_reason = "exhausted"

        except Exception as exc:  # noqa: BLE001
            self.error = f"{type(exc).__name__}: {exc}"
            self.stop_reason = "error"
            await self._log(f"抓取异常：{self.error}", "error")
        finally:
            # CDP 模式：只关闭自己新建的 Page，绝不关闭用户的浏览器
            if use_cdp:
                if owned_page and page is not None:
                    try:
                        await page.close()
                    except Exception:  # noqa: BLE001
                        pass
            else:
                if context is not None:
                    try:
                        await context.close()
                    except Exception:  # noqa: BLE001
                        pass
                if browser is not None:
                    try:
                        await browser.close()
                    except Exception:  # noqa: BLE001
                        pass
            if playwright is not None:
                try:
                    await playwright.stop()
                except Exception:  # noqa: BLE001
                    pass

        return ScrapeOutcome(
            tweets=list(self.tweets.values()),
            engine_used=self.engine_used,
            stop_reason=self.stop_reason or "unknown",
            truncated=self.truncated,
            unavailable_count=self.unavailable_count,
            ranking_modes=list(self.ranking_modes),
            error=self.error,
            login_expired=self.login_expired,
            max_depth_reached=self.max_depth_reached,
        )

    async def _wait_for_first_batch(self, page, timeout_sec: float = 25.0) -> None:
        """等待首屏 GraphQL 响应到达并完成摄取。"""
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            if self.cancel_event.is_set():
                return
            if self.tweets and self._inflight_ingests == 0:
                return
            try:
                await page.wait_for_timeout(150)
            except Exception:  # noqa: BLE001
                return


# ---------------------------------------------------------------------------
# 离线重建（供 /api/tasks/{task_id}/rebuild 使用）
# ---------------------------------------------------------------------------

def rebuild_from_raw_with_meta(
    task_id: str, raw_dir: Path | str | None = None
) -> tuple[list[Tweet], int]:
    """读取任务目录中的原始响应并离线重新解析，返回 ``(推文列表, 不可用推文数)``。"""
    directory = Path(raw_dir or (config.RAW_CAPTURES_DIR / task_id))
    tweets: dict[str, Tweet] = {}
    unavailable_count = 0
    if not directory.exists():
        return [], 0

    for path in sorted(directory.glob("*.json")):
        if path.name == "manifest.json":
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        batch = parse_graphql_payload(payload)
        unavailable_count += batch.unavailable_count
        for tweet in batch.tweets:
            if not tweet.id:
                continue
            existing = tweets.get(tweet.id)
            if existing is None:
                tweets[tweet.id] = tweet
            else:
                tweets[tweet.id] = _merge_tweet(existing, tweet)

    return list(tweets.values()), unavailable_count


def rebuild_from_raw(task_id: str, raw_dir: Path | str | None = None) -> list[Tweet]:
    """读取任务目录中的原始响应并离线重新解析。"""
    tweets, _ = rebuild_from_raw_with_meta(task_id, raw_dir)
    return tweets
