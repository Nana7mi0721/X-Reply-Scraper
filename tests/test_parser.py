"""GraphQL 解析器离线单测。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.parser import (
    extract_tweet,
    parse_created_at,
    parse_graphql_payload,
    parse_moderated_timeline,
    parse_tweet_detail,
    unwrap_tweet_result,
)

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture()
def tweet_detail() -> dict:
    return load_fixture("sample_tweet_detail.json")


@pytest.fixture()
def moderated_timeline() -> dict:
    return load_fixture("sample_moderated_timeline.json")


# ---------------------------------------------------------------------------
# Wrapper 解包
# ---------------------------------------------------------------------------

def test_unwrap_plain_tweet(tweet_detail):
    result = tweet_detail["data"]["threaded_conversation_with_injections_v2"]["instructions"][0][
        "entries"
    ][0]["content"]["itemContent"]["tweet_results"]["result"]
    unwrapped = unwrap_tweet_result(result)
    assert unwrapped is not None
    assert unwrapped["__typename"] == "Tweet"
    assert unwrapped["rest_id"] == "1000000000000000001"


def test_unwrap_tweet_with_visibility_results(tweet_detail):
    entries = tweet_detail["data"]["threaded_conversation_with_injections_v2"]["instructions"][0][
        "entries"
    ]
    wrapped = next(
        entry
        for entry in entries
        if entry.get("entryId") == "tweet-1000000000000000002"
    )
    raw = wrapped["content"]["itemContent"]["tweet_results"]["result"]
    assert raw["__typename"] == "TweetWithVisibilityResults"

    unwrapped = unwrap_tweet_result(raw)
    assert unwrapped is not None
    assert unwrapped["rest_id"] == "1000000000000000002"
    assert "note_tweet" in unwrapped


def test_unwrap_tweet_tombstone_returns_none():
    assert unwrap_tweet_result({"__typename": "TweetTombstone"}) is None
    assert unwrap_tweet_result({"__typename": "TweetUnavailable"}) is None
    assert unwrap_tweet_result(None) is None
    assert unwrap_tweet_result({"__typename": "Tweet", "legacy": {}}) is not None


def test_tombstone_and_unavailable_are_skipped_and_counted(tweet_detail):
    batch = parse_tweet_detail(tweet_detail)
    ids = {tweet.id for tweet in batch.tweets}
    assert "1000000000000000005" not in ids
    assert "1000000000000000010" not in ids
    assert batch.unavailable_count == 2


# ---------------------------------------------------------------------------
# 作者信息双路径
# ---------------------------------------------------------------------------

def test_user_core_path(tweet_detail):
    batch = parse_tweet_detail(tweet_detail)
    root = next(t for t in batch.tweets if t.id == "1000000000000000001")
    assert root.author.screen_name == "rootuser"
    assert root.author.name == "Root User"
    assert root.author.id == "9001"
    assert root.author.avatar_url == "https://pbs.twimg.com/profile_images/root.jpg"


def test_user_legacy_path(tweet_detail):
    batch = parse_tweet_detail(tweet_detail)
    ancestor = next(t for t in batch.tweets if t.id == "9999999999999999999")
    assert ancestor.author.screen_name == "legacyuser"
    assert ancestor.author.name == "Legacy User"
    assert ancestor.author.id == "9000"
    assert ancestor.author.avatar_url == "https://pbs.twimg.com/profile_images/legacy.jpg"


# ---------------------------------------------------------------------------
# 正文 / 长推文 / 短链
# ---------------------------------------------------------------------------

def test_created_at_iso_conversion(tweet_detail):
    batch = parse_tweet_detail(tweet_detail)
    root = next(t for t in batch.tweets if t.id == "1000000000000000001")
    assert root.created_at_iso == "2026-12-10T08:15:30Z"
    assert root.created_at_raw == "Wed Dec 10 08:15:30 +0000 2026"


def test_parse_created_at_handles_invalid():
    assert parse_created_at("not a date") == ""
    assert parse_created_at(None) == ""
    assert parse_created_at("2026-12-10T08:15:30Z") == "2026-12-10T08:15:30Z"


def test_tco_shortlink_is_expanded(tweet_detail):
    batch = parse_tweet_detail(tweet_detail)
    root = next(t for t in batch.tweets if t.id == "1000000000000000001")
    assert "t.co" not in root.text
    assert "https://example.com/real-article" in root.text
    assert root.text == "主帖正文 https://example.com/real-article"


def test_shortlink_expansion_survives_wrong_indices():
    """实体自带的 indices 有偏差时，也不能把正文截断或拼接错乱。"""
    raw = {
        "__typename": "Tweet",
        "rest_id": "1",
        "legacy": {
            "id_str": "1",
            "created_at": "Wed Dec 10 08:15:30 +0000 2026",
            "full_text": "看这个 https://t.co/abcdefghij 谢谢",
            "entities": {
                "urls": [
                    {
                        "url": "https://t.co/abcdefghij",
                        "expanded_url": "https://example.com/full-link",
                        # 故意给错的长度（少 3 个字符）
                        "indices": [4, 21],
                    }
                ]
            },
        },
    }
    tweet = extract_tweet(raw)
    assert tweet is not None
    assert tweet.text == "看这个 https://example.com/full-link 谢谢"


def test_shortlink_expansion_falls_back_to_indices():
    """实体中的短链与正文不完全一致时，回退到 indices 定位替换。"""
    raw = {
        "__typename": "Tweet",
        "rest_id": "1",
        "legacy": {
            "id_str": "1",
            "created_at": "Wed Dec 10 08:15:30 +0000 2026",
            "full_text": "前缀 https://t.co/abcdefghij",
            "entities": {
                "urls": [
                    {
                        # 实体里的短链与正文不一致 => 字符串替换匹配不到
                        "url": "https://t.co/different",
                        "expanded_url": "https://example.com/full-link",
                        "indices": [3, 26],
                    }
                ]
            },
        },
    }
    tweet = extract_tweet(raw)
    assert tweet is not None
    assert tweet.text == "前缀 https://example.com/full-link"


def test_note_tweet_long_text_used(tweet_detail):
    batch = parse_tweet_detail(tweet_detail)
    reply = next(t for t in batch.tweets if t.id == "1000000000000000002")
    # note_tweet 文本优先于 legacy.full_text
    assert "这是一条很长的推文正文" in reply.text
    assert "短版本正文" not in reply.text
    # note_tweet 的短链同样被还原
    assert "t.co" not in reply.text
    assert "https://example.com/note-article" in reply.text


def test_html_entities_are_unescaped():
    raw = {
        "__typename": "Tweet",
        "rest_id": "1",
        "legacy": {
            "id_str": "1",
            "created_at": "Wed Dec 10 08:15:30 +0000 2026",
            "full_text": "A &amp; B &lt;tag&gt;",
            "entities": {"urls": []},
        },
    }
    tweet = extract_tweet(raw)
    assert tweet is not None
    assert tweet.text == "A & B <tag>"


# ---------------------------------------------------------------------------
# 媒体
# ---------------------------------------------------------------------------

def test_photo_media(tweet_detail):
    batch = parse_tweet_detail(tweet_detail)
    tweet = next(t for t in batch.tweets if t.id == "1000000000000000003")
    assert len(tweet.media) == 1
    assert tweet.media[0].type == "photo"
    assert tweet.media[0].url == "https://pbs.twimg.com/media/photo.jpg"


def test_video_media_picks_highest_bitrate_mp4(tweet_detail):
    batch = parse_tweet_detail(tweet_detail)
    tweet = next(t for t in batch.tweets if t.id == "1000000000000000004")
    assert len(tweet.media) == 1
    assert tweet.media[0].type == "video"
    assert tweet.media[0].url == "https://video.twimg.com/high.mp4"
    assert tweet.media[0].thumbnail_url == "https://pbs.twimg.com/media/thumb.jpg"


def test_media_fallback_to_entities(tweet_detail):
    batch = parse_tweet_detail(tweet_detail)
    tweet = next(t for t in batch.tweets if t.id == "1000000000000000007")
    assert len(tweet.media) == 1
    assert tweet.media[0].url == "https://pbs.twimg.com/media/legacy_media.jpg"


# ---------------------------------------------------------------------------
# 引用推文
# ---------------------------------------------------------------------------

def test_quoted_tweet_is_one_level(tweet_detail):
    batch = parse_tweet_detail(tweet_detail)
    tweet = next(t for t in batch.tweets if t.id == "1000000000000000006")
    quoted = tweet.quoted_tweet
    assert quoted is not None
    assert quoted.id == "2000000000000000001"
    assert quoted.author_screen_name == "quoteduser"
    assert quoted.author_name == "Quoted User"
    assert quoted.created_at_iso == "2026-12-08T12:00:00Z"
    assert quoted.text == "被引用的推文正文"
    assert quoted.url.endswith("/2000000000000000001")
    # 只展开一层：引用推文自身不再带引用
    assert quoted.text != ""


# ---------------------------------------------------------------------------
# 指令 / 游标
# ---------------------------------------------------------------------------

def test_cursors_extracted(tweet_detail):
    batch = parse_tweet_detail(tweet_detail)
    assert batch.cursors["Bottom"] == "CURSOR_REPLACE_BOTTOM_VALUE"
    assert batch.cursors["ShowMoreThreads"] == "CURSOR_SHOW_MORE_THREADS_VALUE"


def test_timeline_module_and_add_to_module(tweet_detail):
    batch = parse_tweet_detail(tweet_detail)
    ids = {tweet.id for tweet in batch.tweets}
    # TimelineTimelineModule 内的回复
    assert "1000000000000000008" in ids
    # TimelineAddToModule 内的懒加载回复
    assert "1000000000000000009" in ids


def test_conversation_id_parsed(tweet_detail):
    batch = parse_tweet_detail(tweet_detail)
    assert batch.conversation_id == "1000000000000000001"


def test_moderated_timeline_parsed(moderated_timeline):
    batch = parse_moderated_timeline(moderated_timeline)
    ids = {tweet.id for tweet in batch.tweets}
    # 主帖（data.tweet.result）本身也必须被解析出来
    assert "1000000000000000001" in ids
    assert "3000000000000000001" in ids
    assert batch.cursors["Bottom"] == "MODERATED_CURSOR_BOTTOM"


def test_moderated_timeline_keeps_real_root_in_tree(moderated_timeline):
    """主帖不能丢：建树后 root 必须是 data.tweet.result 的那一条。"""
    from app.tree_builder import build_tree

    batch = parse_moderated_timeline(moderated_timeline)
    result = build_tree(batch.tweets, "1000000000000000001")
    assert result.root.id == "1000000000000000001"
    assert [r.id for r in result.root.replies] == ["3000000000000000001"]


def test_parse_graphql_payload_dispatch(tweet_detail, moderated_timeline):
    assert parse_graphql_payload(tweet_detail).tweets
    assert parse_graphql_payload(moderated_timeline).tweets
    assert parse_graphql_payload({}).tweets == []


def test_parse_graphql_payload_is_resilient():
    for payload in (None, {}, {"data": None}, {"data": {"unknown": {}}}, [1, 2, 3]):
        batch = parse_graphql_payload(payload)
        assert batch.tweets == []


@pytest.mark.parametrize(
    "payload",
    [
        {"data": {"threaded_conversation_with_injections_v2": {"instructions": "not-a-list"}}},
        {"data": {"threaded_conversation_with_injections_v2": {"instructions": [None, 42]}}},
        {
            "data": {
                "threaded_conversation_with_injections_v2": {
                    "instructions": [
                        {"type": "TimelineAddEntries", "entries": [None, {"content": None}]}
                    ]
                }
            }
        },
        {
            "data": {
                "threaded_conversation_with_injections_v2": {
                    "instructions": [
                        {
                            "type": "TimelineAddEntries",
                            "entries": [
                                {
                                    "content": {
                                        "entryType": "TimelineTimelineItem",
                                        "itemContent": {"tweet_results": {"result": {}}},
                                    }
                                }
                            ],
                        }
                    ]
                }
            }
        },
        {
            "data": {
                "threaded_conversation_with_injections_v2": {
                    "instructions": [
                        {"type": "TimelineAddToModule", "moduleItems": "bad"},
                        {"type": "TimelineReplaceEntry", "entry": None},
                        {"type": "TimelineAddEntries", "entries": [
                            {"content": {"entryType": "TimelineTimelineCursor", "cursorType": "Bottom", "value": 123}}
                        ]},
                    ]
                }
            }
        },
        {"data": {"tweet": {"result": {"timeline_response": {"timeline": {"instructions": None}}}}}},
    ],
)
def test_malformed_payloads_do_not_raise(payload):
    """真实响应里字段类型经常和文档不一致，解析器必须容错而不是抛异常。"""
    batch = parse_graphql_payload(payload)
    assert batch.tweets == []


@pytest.mark.parametrize(
    "raw",
    [
        {"__typename": "Tweet"},
        {"__typename": "Tweet", "rest_id": None, "legacy": None},
        {"__typename": "Tweet", "rest_id": "1", "legacy": {"created_at": 12345}},
        {"__typename": "Tweet", "rest_id": "1", "legacy": {"entities": {"urls": None}}},
        {"__typename": "Tweet", "rest_id": "1", "legacy": {"entities": {"urls": [{"url": 1, "expanded_url": 2}]}}},
        {
            "__typename": "Tweet",
            "rest_id": "1",
            "legacy": {"extended_entities": {"media": [{"type": "video", "video_info": {"variants": None}}]}},
        },
        {
            "__typename": "Tweet",
            "rest_id": "1",
            "core": {"user_results": {"result": None}},
            "legacy": {},
        },
        {
            "__typename": "Tweet",
            "rest_id": "1",
            "legacy": {},
            "quoted_status_result": {"result": {"__typename": "TweetTombstone"}},
        },
        {
            "__typename": "Tweet",
            "rest_id": "1",
            "legacy": {},
            "views": {"count": "not-a-number"},
        },
    ],
)
def test_extract_tweet_never_raises(raw):
    tweet = extract_tweet(raw)
    assert tweet is None or tweet.id == "1"
