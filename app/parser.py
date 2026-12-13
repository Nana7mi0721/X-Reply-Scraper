"""TweetDetail / ModeratedTimeline GraphQL 通用解析器。

覆盖 X.com 真实响应中的多种结构变体：

* 指令类型：``TimelineAddEntries`` / ``TimelineAddToModule`` / ``TimelineReplaceEntry``
* Wrapper：``Tweet`` / ``TweetWithVisibilityResults`` / ``TweetTombstone`` / ``TweetUnavailable``
* 作者双路径：``user.core`` 与 ``user.legacy``
* ``note_tweet`` 长推文、``t.co`` 短链还原、图片与最高码率 MP4 视频、1 层引用推文
"""

from __future__ import annotations

import html
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator

from .models import Author, Media, Metrics, QuotedTweet, Tweet, coerce_int

__all__ = [
    "ParsedBatch",
    "parse_graphql_payload",
    "parse_tweet_detail",
    "parse_moderated_timeline",
    "unwrap_tweet_result",
    "extract_tweet",
    "parse_created_at",
]


# ---------------------------------------------------------------------------
# 解析结果容器
# ---------------------------------------------------------------------------

@dataclass
class ParsedBatch:
    """单次（或合并多次）GraphQL 响应解析结果。"""

    tweets: list[Tweet] = field(default_factory=list)
    cursors: dict[str, str] = field(default_factory=dict)
    unavailable_count: int = 0
    conversation_id: str = ""
    terminated_bottom: bool = False
    terminated_top: bool = False
    spam_cursor_types: set[str] = field(default_factory=set)

    def merge(self, other: "ParsedBatch") -> None:
        """合并另一批次（仅追加游标，计数累加）。"""
        self.tweets.extend(other.tweets)
        self.cursors.update(other.cursors)
        self.unavailable_count += other.unavailable_count
        if not self.conversation_id:
            self.conversation_id = other.conversation_id
        self.terminated_bottom = self.terminated_bottom or other.terminated_bottom
        self.terminated_top = self.terminated_top or other.terminated_top
        self.spam_cursor_types.update(other.spam_cursor_types)


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def parse_created_at(raw: str | None) -> str:
    """把 ``created_at`` 原始字符串转成 UTC ISO-8601（形如 ``2026-12-10T08:15:30Z``）。

    无法解析时返回空字符串。
    """
    if not raw:
        return ""
    text = raw.strip()

    # 已经是 ISO 格式
    if "T" in text and ("-" in text):
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            dt = None
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # X 经典格式: "Wed Oct 10 20:19:24 +0000 2018"
    try:
        dt = datetime.strptime(text, "%a %b %d %H:%M:%S %z %Y")
    except ValueError:
        return ""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get(container: Any, *keys: str, default: Any = None) -> Any:
    """安全的多层取值。"""
    current = container
    for key in keys:
        if not isinstance(current, dict):
            return default
        if key not in current:
            return default
        current = current[key]
    return current if current is not None else default


def _first_str(*values: Any) -> str:
    """返回第一个非空字符串。"""
    for value in values:
        if isinstance(value, str) and value.strip():
            return value
    return ""


# ---------------------------------------------------------------------------
# Wrapper 解包
# ---------------------------------------------------------------------------

def unwrap_tweet_result(result: Any) -> dict | None:
    """拆包 ``tweet_results.result``。

    * ``__typename == "Tweet"``：直接返回。
    * ``__typename == "TweetWithVisibilityResults"``：递归取 ``result["tweet"]``。
    * ``TweetTombstone`` / ``TweetUnavailable`` / 缺少 ``legacy``：返回 ``None``。

    该函数永远不会抛异常。
    """
    seen = 0
    current = result
    while isinstance(current, dict) and seen < 10:
        seen += 1
        typename = current.get("__typename")
        if typename == "TweetWithVisibilityResults":
            current = current.get("tweet")
            continue
        if typename in ("TweetTombstone", "TweetUnavailable"):
            return None
        if typename == "Tweet":
            return current
        # 未知 typename，但结构上像推文则继续尝试
        if "legacy" in current or "core" in current or "rest_id" in current:
            return current
        return None
    return None


# ---------------------------------------------------------------------------
# 字段提取
# ---------------------------------------------------------------------------

def _extract_author(result: dict) -> Author:
    """提取作者信息，兼容 ``user.core`` 与 ``user.legacy`` 双路径。"""
    user_res = _get(result, "core", "user_results", "result", default={}) or {}
    if not isinstance(user_res, dict):
        user_res = {}

    core = user_res.get("core") if isinstance(user_res.get("core"), dict) else {}
    legacy = user_res.get("legacy") if isinstance(user_res.get("legacy"), dict) else {}

    name = _first_str(core.get("name"), legacy.get("name"), user_res.get("name"))
    screen_name = _first_str(
        core.get("screen_name"), legacy.get("screen_name"), user_res.get("screen_name")
    )
    avatar_url = _first_str(
        _get(user_res, "avatar", "image_url"),
        legacy.get("profile_image_url_https"),
        user_res.get("profile_image_url_https"),
    )
    user_id = _first_str(
        _get(user_res, "core", "rest_id"),
        legacy.get("id_str"),
        user_res.get("rest_id"),
    )
    return Author(id=user_id, name=name, screen_name=screen_name, avatar_url=avatar_url)


def _collect_url_entities(*groups: Any) -> list[dict]:
    """合并多组 urls 实体并按 url 去重。"""
    merged: list[dict] = []
    seen: set[str] = set()
    for group in groups:
        if not isinstance(group, list):
            continue
        for entity in group:
            if not isinstance(entity, dict):
                continue
            key = entity.get("url") or ""
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            merged.append(entity)
    return merged


def _apply_url_entities(text: str, entities: Iterable[dict]) -> str:
    """把 ``t.co`` 短链替换为展开链接。

    优先使用**精确字符串替换**（短链在正文中原样出现时最可靠），
    只有在字符串匹配不到时才回退到实体自带的 ``indices`` 定位替换，
    避免索引偏差导致正文被截断或拼接错乱。
    """
    entity_list = [e for e in entities if isinstance(e, dict)]
    if not entity_list or not text:
        return text

    index_replacements: list[tuple[int, int, str]] = []
    for entity in entity_list:
        url = entity.get("url")
        expanded = entity.get("expanded_url")
        if not isinstance(url, str) or not isinstance(expanded, str):
            continue
        if not url or url == expanded:
            continue

        if url in text:
            text = text.replace(url, expanded)
            continue

        indices = entity.get("indices")
        if isinstance(indices, (list, tuple)) and len(indices) == 2:
            try:
                start, end = int(indices[0]), int(indices[1])
            except (TypeError, ValueError):
                continue
            if 0 <= start <= end <= len(text):
                index_replacements.append((start, end, expanded))

    # 倒序应用索引替换，避免前面的替换影响后面的偏移
    for start, end, expanded in sorted(index_replacements, key=lambda item: item[0], reverse=True):
        text = text[:start] + expanded + text[end:]

    return text


def _extract_text(result: dict, legacy: dict) -> str:
    """提取完整正文（含长推文与短链还原）。"""
    note_result = _get(result, "note_tweet", "note_tweet_results", "result", default={}) or {}
    if not isinstance(note_result, dict):
        note_result = {}

    legacy_urls = _get(legacy, "entities", "urls", default=[]) or []
    note_urls = _get(note_result, "entity_set", "urls", default=[]) or []

    if note_result.get("text"):
        base_text = str(note_result["text"])
        entities = _collect_url_entities(note_urls, legacy_urls)
    else:
        base_text = str(legacy.get("full_text") or legacy.get("text") or "")
        entities = _collect_url_entities(legacy_urls, note_urls)

    text = _apply_url_entities(base_text, entities)
    return html.unescape(text)


def _extract_media(legacy: dict) -> list[Media]:
    """提取图片 / 视频 / 动图链接。"""
    media_list = _get(legacy, "extended_entities", "media", default=None)
    if not isinstance(media_list, list) or not media_list:
        media_list = _get(legacy, "entities", "media", default=[]) or []

    medias: list[Media] = []
    for item in media_list:
        if not isinstance(item, dict):
            continue
        media_type = item.get("type") or "photo"
        if media_type == "photo":
            url = _first_str(item.get("media_url_https"), item.get("media_url"), item.get("url"))
            if url:
                medias.append(Media(type="photo", url=url, thumbnail_url=None))
            continue

        if media_type in ("video", "animated_gif"):
            thumbnail = _first_str(item.get("thumbnail_url"), item.get("media_url_https"), item.get("media_url"))
            variants = _get(item, "video_info", "variants", default=[]) or []
            best_url = ""
            best_bitrate = -1
            for variant in variants:
                if not isinstance(variant, dict):
                    continue
                if variant.get("content_type") != "video/mp4":
                    continue
                bitrate = coerce_int(variant.get("bitrate"), 0)
                url = variant.get("url")
                if isinstance(url, str) and url and bitrate > best_bitrate:
                    best_bitrate = bitrate
                    best_url = url
            if not best_url:
                # 退而求其次：任意 mp4 变体
                for variant in variants:
                    if isinstance(variant, dict) and variant.get("content_type") == "video/mp4":
                        best_url = variant.get("url") or ""
                        break
            if best_url:
                medias.append(
                    Media(
                        type="animated_gif" if media_type == "animated_gif" else "video",
                        url=best_url,
                        thumbnail_url=thumbnail or None,
                    )
                )
    return medias


def _extract_quoted(result: dict) -> QuotedTweet | None:
    """提取 1 层引用推文精简信息。"""
    quoted_result = _get(result, "quoted_status_result", "result")
    if not quoted_result:
        return None
    inner = unwrap_tweet_result(quoted_result)
    if not inner:
        return None

    legacy = inner.get("legacy") if isinstance(inner.get("legacy"), dict) else {}
    author = _extract_author(inner)
    tweet_id = str(inner.get("rest_id") or legacy.get("id_str") or "")
    if not tweet_id:
        return None

    text = _extract_text(inner, legacy)
    created_raw = legacy.get("created_at")
    screen_name = author.screen_name
    return QuotedTweet(
        id=tweet_id,
        author_name=author.name,
        author_screen_name=screen_name,
        created_at_iso=parse_created_at(created_raw),
        text=text,
        url=f"https://x.com/{screen_name}/status/{tweet_id}" if screen_name
        else f"https://x.com/i/status/{tweet_id}",
    )


def _extract_metrics(result: dict, legacy: dict) -> Metrics:
    views = result.get("views") if isinstance(result.get("views"), dict) else {}
    view_count = views.get("count")
    if view_count is None:
        view_count = legacy.get("view_count")
    return Metrics(
        reply_count=coerce_int(legacy.get("reply_count"), 0),
        retweet_count=coerce_int(legacy.get("retweet_count"), 0),
        like_count=coerce_int(legacy.get("favorite_count"), 0),
        quote_count=coerce_int(legacy.get("quote_count"), 0),
        view_count=coerce_int(view_count, 0),
    )


def extract_tweet(result: Any) -> Tweet | None:
    """把解包后的推文对象转换成 :class:`Tweet` 模型。

    无法解析时返回 ``None``（不抛异常）。
    """
    inner = unwrap_tweet_result(result)
    if not inner:
        return None

    legacy = inner.get("legacy") if isinstance(inner.get("legacy"), dict) else {}
    if not legacy and "legacy" not in inner:
        # 缺少 legacy 的结构视为不可用
        if not inner.get("rest_id"):
            return None

    tweet_id = str(inner.get("rest_id") or legacy.get("id_str") or "")
    if not tweet_id:
        return None

    author = _extract_author(inner)
    created_raw = legacy.get("created_at")
    created_iso = parse_created_at(created_raw) if isinstance(created_raw, str) else ""

    in_reply_to = legacy.get("in_reply_to_status_id_str")
    in_reply_to = str(in_reply_to) if in_reply_to else None
    in_reply_to_screen = legacy.get("in_reply_to_screen_name")
    in_reply_to_screen = str(in_reply_to_screen) if in_reply_to_screen else None

    conversation_id = str(inner.get("conversation_id") or legacy.get("conversation_id_str") or legacy.get("conversation_id") or tweet_id)
    screen_name = author.screen_name
    url = (
        f"https://x.com/{screen_name}/status/{tweet_id}"
        if screen_name
        else f"https://x.com/i/status/{tweet_id}"
    )

    return Tweet(
        id=tweet_id,
        conversation_id=conversation_id,
        in_reply_to_id=in_reply_to,
        in_reply_to_screen_name=in_reply_to_screen,
        depth=0,
        created_at_iso=created_iso,
        created_at_raw=created_raw if isinstance(created_raw, str) else "",
        url=url,
        author=author,
        text=_extract_text(inner, legacy),
        media=_extract_media(legacy),
        quoted_tweet=_extract_quoted(inner),
        metrics=_extract_metrics(inner, legacy),
    )


# ---------------------------------------------------------------------------
# 指令遍历
# ---------------------------------------------------------------------------

def _tweet_from_item_content(item_content: Any) -> tuple[Tweet | None, int]:
    """从 ``itemContent`` 中提取推文，返回 ``(tweet, unavailable_delta)``。"""
    if not isinstance(item_content, dict):
        return None, 0

    item_type = item_content.get("itemType")
    tweet_results = item_content.get("tweet_results")
    if not isinstance(tweet_results, dict):
        return None, 0

    raw_result = tweet_results.get("result")
    if not isinstance(raw_result, dict):
        return None, 1

    typename = raw_result.get("__typename")
    if typename in ("TweetTombstone", "TweetUnavailable"):
        return None, 1

    # 处理嵌套在 TweetWithVisibilityResults 内的 Tombstone / Unavailable
    inner = raw_result
    if typename == "TweetWithVisibilityResults" and isinstance(raw_result.get("tweet"), dict):
        inner = raw_result["tweet"]
        if inner.get("__typename") in ("TweetTombstone", "TweetUnavailable"):
            return None, 1

    tweet = extract_tweet(raw_result)
    if tweet is None:
        return None, 0
    return tweet, 0


def _tweet_from_entry(entry: Any) -> tuple[Tweet | None, int]:
    """从 ``TimelineTimelineItem`` 条目提取推文。"""
    if not isinstance(entry, dict):
        return None, 0
    content = entry.get("content")
    if not isinstance(content, dict):
        return None, 0
    return _tweet_from_item_content(content.get("itemContent"))


def _sort_entries(entries: list) -> list:
    """按 ``int(sortIndex)`` 降序预处理，容错缺失字段。"""

    def key(item: Any) -> tuple[int, int]:
        if not isinstance(item, dict):
            return (0, 0)
        raw = item.get("sortIndex")
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = 0
        # 原始顺序作为次级键，保证稳定
        return (value, 0)

    indexed = list(enumerate(entries))
    indexed.sort(key=lambda pair: (key(pair[1])[0], -pair[0]), reverse=True)
    return [item for _, item in indexed]


#: 识别「折叠 / 疑似垃圾 / 低质量回复」游标的文案关键词
_SPAM_CURSOR_KEYWORDS = (
    "spam",
    "probable",
    "offensive",
    "additional replies",
    "low quality",
    "垃圾",
    "冒犯",
    "低质量",
    "隐藏的回复",
)


def _is_spam_cursor_obj(cursor_type: str, obj: Any) -> bool:
    """判断某个游标是否属于折叠 / 疑似垃圾回复入口。"""
    if cursor_type == "ShowMoreThreadsPrompt":
        return True
    if cursor_type != "ShowMoreThreads" or not isinstance(obj, dict):
        return False
    treatment = obj.get("displayTreatment")
    if isinstance(treatment, dict):
        action_text = str(treatment.get("actionText") or "").lower()
        label_text = str(treatment.get("labelText") or "").lower()
        combined = f"{action_text} {label_text}"
        if any(keyword in combined for keyword in _SPAM_CURSOR_KEYWORDS):
            return True
    return False


def _record_cursor(batch: ParsedBatch, cursor: tuple[str, str], obj: Any) -> None:
    cursor_type, value = cursor
    batch.cursors[cursor_type] = value
    if _is_spam_cursor_obj(cursor_type, obj):
        batch.spam_cursor_types.add(cursor_type)


def _cursor_from_content(content: Any) -> tuple[str, str] | None:
    """从游标内容中提取 ``(cursorType, value)``。"""
    if not isinstance(content, dict):
        return None
    kind = content.get("entryType") or content.get("itemType") or content.get("__typename")
    if kind != "TimelineTimelineCursor":
        return None
    cursor_type = content.get("cursorType")
    value = content.get("value")
    if not isinstance(cursor_type, str) or not isinstance(value, str) or not value:
        return None
    return cursor_type, value


def _cursor_from_entry(entry: Any) -> tuple[str, str] | None:
    if not isinstance(entry, dict):
        return None
    content = entry.get("content")
    cursor = _cursor_from_content(content)
    if cursor:
        return cursor
    # 某些响应把 cursorType/value 直接放在 entry 上
    cursor_type = entry.get("cursorType")
    value = entry.get("value")
    if isinstance(cursor_type, str) and isinstance(value, str) and value:
        return cursor_type, value
    return None


def _iter_module_items(module_items: Any) -> Iterator[Any]:
    """迭代模块内的条目。"""
    if not isinstance(module_items, list):
        return
    for module_item in module_items:
        if not isinstance(module_item, dict):
            continue
        item = module_item.get("item")
        if not isinstance(item, dict):
            continue
        item_content = item.get("itemContent")
        if isinstance(item_content, dict):
            yield item_content


def _handle_add_entries(instruction: dict, batch: ParsedBatch) -> None:
    entries = instruction.get("entries")
    if not isinstance(entries, list):
        return

    for entry in _sort_entries(entries):
        if not isinstance(entry, dict):
            continue

        entry_id = str(entry.get("entryId") or "")
        content = entry.get("content") if isinstance(entry.get("content"), dict) else {}

        entry_type = content.get("entryType") or content.get("__typename")
        cursor_found = False

        if entry_type == "TimelineTimelineItem":
            item_content = content.get("itemContent")
            inner_cursor = _cursor_from_content(item_content)
            if inner_cursor:
                _record_cursor(batch, inner_cursor, item_content)
                cursor_found = True
            else:
                tweet, unavailable = _tweet_from_item_content(item_content)
                if tweet is not None:
                    batch.tweets.append(tweet)
                batch.unavailable_count += unavailable

        elif entry_type == "TimelineTimelineModule":
            items = content.get("items")
            if isinstance(items, list):
                for module_item in items:
                    if not isinstance(module_item, dict):
                        continue
                    item = module_item.get("item")
                    if not isinstance(item, dict):
                        continue
                    item_content = item.get("itemContent")
                    inner_cursor = _cursor_from_content(item_content)
                    if inner_cursor:
                        _record_cursor(batch, inner_cursor, item_content)
                        continue
                    tweet, unavailable = _tweet_from_item_content(item_content)
                    if tweet is not None:
                        batch.tweets.append(tweet)
                    batch.unavailable_count += unavailable

        elif entry_type == "TimelineTimelineCursor":
            cursor = _cursor_from_content(content)
            if cursor:
                _record_cursor(batch, cursor, content)
                cursor_found = True

        # 部分响应把 cursorType/value 直接放在 entry 上（即使 entry 同时有 content）
        if not cursor_found:
            cursor = _cursor_from_entry(entry)
            if cursor:
                _record_cursor(batch, cursor, content or entry)

        # TimelinePinEntry 等其它类型：忽略
        _ = entry_id


def _handle_add_to_module(instruction: dict, batch: ParsedBatch) -> None:
    """懒加载模块（子回复）。"""
    for item_content in _iter_module_items(instruction.get("moduleItems")):
        inner_cursor = _cursor_from_content(item_content)
        if inner_cursor:
            _record_cursor(batch, inner_cursor, item_content)
            continue
        tweet, unavailable = _tweet_from_item_content(item_content)
        if tweet is not None:
            batch.tweets.append(tweet)
        batch.unavailable_count += unavailable


def _handle_replace_entry(instruction: dict, batch: ParsedBatch) -> None:
    """替换条目：既可能携带游标，也可能携带一条推文。"""
    entry = instruction.get("entry")
    cursor = _cursor_from_entry(entry)
    if cursor:
        content = entry.get("content") if isinstance(entry, dict) else None
        _record_cursor(batch, cursor, content or entry)

    tweet, unavailable = _tweet_from_entry(entry)
    if tweet is not None:
        batch.tweets.append(tweet)
    batch.unavailable_count += unavailable


def _handle_terminate_timeline(instruction: dict, batch: ParsedBatch) -> None:
    """时间线终止指令：表示该方向已无更多可翻页数据。"""
    direction = str(instruction.get("direction") or "")
    if direction in ("Bottom", "TopAndBottom"):
        batch.terminated_bottom = True
    if direction in ("Top", "TopAndBottom"):
        batch.terminated_top = True


def _process_instructions(instructions: Any, batch: ParsedBatch) -> None:
    """按顺序处理指令列表。"""
    if not isinstance(instructions, list):
        return
    for instruction in instructions:
        if not isinstance(instruction, dict):
            continue
        instruction_type = instruction.get("type")
        if instruction_type == "TimelineAddEntries":
            _handle_add_entries(instruction, batch)
        elif instruction_type == "TimelineAddToModule":
            _handle_add_to_module(instruction, batch)
        elif instruction_type == "TimelineReplaceEntry":
            _handle_replace_entry(instruction, batch)
        elif instruction_type == "TimelineTerminateTimeline":
            _handle_terminate_timeline(instruction, batch)


# ---------------------------------------------------------------------------
# 顶层入口
# ---------------------------------------------------------------------------

def parse_tweet_detail(payload: Any) -> ParsedBatch:
    """解析 ``TweetDetail`` 响应。"""
    batch = ParsedBatch()
    if not isinstance(payload, dict):
        return batch

    data = payload.get("data")
    if not isinstance(data, dict):
        return batch

    node = data.get("threaded_conversation_with_injections_v2")
    if not isinstance(node, dict):
        return batch

    conversation_id = node.get("conversation_id")
    batch.conversation_id = str(conversation_id) if conversation_id else ""

    _process_instructions(node.get("instructions"), batch)
    return batch


def parse_moderated_timeline(payload: Any) -> ParsedBatch:
    """解析 ``ModeratedTimeline`` 响应。"""
    batch = ParsedBatch()
    if not isinstance(payload, dict):
        return batch

    data = payload.get("data")
    if not isinstance(data, dict):
        return batch

    focal = _get(data, "tweet", "result")

    # 主帖本身位于 data.tweet.result，必须一并解析，
    # 否则建树时会把「回复」误当成主帖，真实主帖丢失。
    if focal is not None:
        root = extract_tweet(focal)
        if root is not None:
            batch.tweets.append(root)

    conversation_id = _get(data, "tweet", "result", "core", "conversation_id")
    if conversation_id:
        batch.conversation_id = str(conversation_id)

    timeline = _get(focal, "timeline_response", "timeline") if focal is not None else None
    if not isinstance(timeline, dict):
        return batch

    _process_instructions(timeline.get("instructions"), batch)
    return batch


def parse_graphql_payload(payload: Any) -> ParsedBatch:
    """自动识别并解析 GraphQL 响应类型。

    依次尝试 ``TweetDetail`` 与 ``ModeratedTimeline``；两者都无内容时返回空批次。
    """
    batch = parse_tweet_detail(payload)
    if batch.tweets or batch.cursors:
        return batch

    moderated = parse_moderated_timeline(payload)
    if moderated.tweets or moderated.cursors:
        return moderated

    return batch
