"""代码审查与性能优化回归测试。"""

from __future__ import annotations

import asyncio
import json
from urllib.parse import parse_qs, urlparse

import pytest
from pydantic import ValidationError

from app import config, main as main_module
from app.models import ScrapeConfig, Tweet, normalize_tweet_url
from app.parser import parse_graphql_payload
from app.rate_limiter import RateLimiter
from app.scraper import ScrapeOutcome, Scraper
from app.tree_builder import merge_tweets


def _mk_tweet_node(
    tid: str,
    parent_id: str | None = None,
    *,
    reply_count: int = 0,
    text: str = "hello",
) -> dict:
    return {
        "entryId": f"tweet-{tid}",
        "sortIndex": tid,
        "content": {
            "entryType": "TimelineTimelineItem",
            "itemContent": {
                "itemType": "TimelineTweet",
                "tweet_results": {
                    "result": {
                        "__typename": "Tweet",
                        "rest_id": tid,
                        "conversation_id": "1",
                        "core": {
                            "user_results": {
                                "result": {
                                    "__typename": "User",
                                    "core": {"rest_id": "10", "name": "U", "screen_name": "u"},
                                }
                            }
                        },
                        "legacy": {
                            "id_str": tid,
                            "conversation_id_str": "1",
                            "in_reply_to_status_id_str": parent_id,
                            "created_at": "Wed Dec 10 08:15:30 +0000 2026",
                            "full_text": text,
                            "entities": {"urls": []},
                            "reply_count": reply_count,
                            "retweet_count": 0,
                            "favorite_count": 0,
                            "quote_count": 0,
                        },
                    }
                },
            },
        },
    }


def _mk_cursor_entry(
    cursor_type: str,
    value: str,
    *,
    action_text: str | None = None,
) -> dict:
    content: dict = {
        "entryType": "TimelineTimelineCursor",
        "cursorType": cursor_type,
        "value": value,
    }
    if action_text is not None:
        content["displayTreatment"] = {"actionText": action_text}
    return {"entryId": f"cursor-{cursor_type.lower()}", "content": content}


def _wrap_payload(entries: list[dict], *, terminate_bottom: bool = False) -> dict:
    instructions: list[dict] = [{"type": "TimelineAddEntries", "entries": entries}]
    if terminate_bottom:
        instructions.append({"type": "TimelineTerminateTimeline", "direction": "Bottom"})
    return {
        "data": {
            "threaded_conversation_with_injections_v2": {
                "conversation_id": "1",
                "instructions": instructions,
            }
        }
    }


# ---------------------------------------------------------------------------
# 1. URL 规整 & 配置校验
# ---------------------------------------------------------------------------

def test_normalize_tweet_url_handles_bare_id_and_schemeless():
    assert normalize_tweet_url("2130518743508033537", "2130518743508033537") == (
        "https://x.com/i/status/2130518743508033537"
    )
    assert normalize_tweet_url("x.com/alice/status/123", "123") == (
        "https://x.com/alice/status/123"
    )
    assert normalize_tweet_url("https://twitter.com/alice/status/123?s=20", "123") == (
        "https://twitter.com/alice/status/123?s=20"
    )


def test_scrape_config_validation():
    with pytest.raises(ValidationError):
        ScrapeConfig(url="https://x.com/u/status/1", max_depth=-1)
    with pytest.raises(ValidationError):
        ScrapeConfig(url="https://x.com/u/status/1", max_tweets=-5)
    with pytest.raises(ValidationError):
        ScrapeConfig(url="https://x.com/u/status/1", cdp_url="ftp://127.0.0.1:9222")
    cfg = ScrapeConfig(url="https://x.com/u/status/1", speed="fast", cdp_url="  http://127.0.0.1:9222  ")
    assert cfg.speed == "fast"
    assert cfg.cdp_url == "http://127.0.0.1:9222"


# ---------------------------------------------------------------------------
# 2. Parser: TimelineTerminateTimeline & 垃圾回复游标识别
# ---------------------------------------------------------------------------

def test_parser_detects_terminate_timeline_and_spam_cursors():
    payload = _wrap_payload(
        [
            _mk_cursor_entry("Bottom", "CUR_BOTTOM"),
            _mk_cursor_entry("ShowMoreThreads", "CUR_SPAM", action_text="显示可能的垃圾信息"),
            _mk_cursor_entry("ShowMoreThreadsPrompt", "CUR_PROMPT"),
        ],
        terminate_bottom=True,
    )
    batch = parse_graphql_payload(payload)
    assert batch.terminated_bottom is True
    assert "ShowMoreThreads" in batch.spam_cursor_types
    assert "ShowMoreThreadsPrompt" in batch.spam_cursor_types


def test_include_spam_setting_is_respected_in_graphql_mode():
    cursors = {
        "ShowMoreThreads": "CUR_SPAM",
        "ShowMoreThreadsPrompt": "CUR_PROMPT",
    }
    spam_types = {"ShowMoreThreads", "ShowMoreThreadsPrompt"}

    s_no_spam = Scraper(
        ScrapeConfig(url="https://x.com/i/status/1", root_id="1", include_spam=False), "t1"
    )
    assert s_no_spam._pick_cursor(cursors, spam_types) == ""
    assert s_no_spam._pick_cursor(cursors, spam_types, after_terminate=True) == ""

    s_with_spam = Scraper(
        ScrapeConfig(url="https://x.com/i/status/1", root_id="1", include_spam=True), "t2"
    )
    assert s_with_spam._pick_cursor(cursors, spam_types) == "CUR_SPAM"
    assert s_with_spam._pick_cursor(cursors, spam_types, after_terminate=True) == "CUR_SPAM"


def test_after_terminate_never_picks_bottom_or_module_showmore():
    s = Scraper(ScrapeConfig(url="https://x.com/i/status/1", root_id="1"), "t3")
    cursors = {"Bottom": "CUR_B", "ShowMore": "CUR_MOD"}
    assert s._pick_cursor(cursors, after_terminate=True) == ""


# ---------------------------------------------------------------------------
# 3. 性能优化：终止不空转 + 复用首屏 + 智能剪枝 BFS + 429 重试
# ---------------------------------------------------------------------------

def test_main_engine_stops_on_terminate_and_prunes_complete_bfs(monkeypatch, tmp_path):
    """验证：
    1) 首屏已包含 terminated_bottom=True 时不重复拉取主帖第 1 页；
    2) 直属回复已全部抓齐的 depth-1 节点跳过 API 请求，但仍向下遍历其 depth-2 子回复；
    3) BFS 子节点收到 TimelineTerminateTimeline(Bottom) 时立刻停止（不连打 4 次空页）；
    4) Relevance 已满足 reply_count 时跳过多余的 Recency 请求。
    """
    monkeypatch.setattr(config, "RAW_CAPTURES_DIR", tmp_path / "raw")

    # 根帖 1 -> 回复 2（reply_count=1，已带出其唯一子回复 3；3 有 reply_count=1 未抓到）
    #       -> 回复 4（reply_count=1，未带出子回复 -> 需要 BFS 请求 1 次）
    root_payload = _wrap_payload(
        [
            _mk_tweet_node("1", None, reply_count=2),
            _mk_tweet_node("2", "1", reply_count=1),
            _mk_tweet_node("3", "2", reply_count=1),
            _mk_tweet_node("4", "1", reply_count=1),
            _mk_cursor_entry("Bottom", "CUR_ROOT_END"),
        ],
        terminate_bottom=True,
    )
    sub_payloads = {
        "3": _wrap_payload(
            [
                _mk_tweet_node("3", "2", reply_count=1),
                _mk_tweet_node("30", "3", reply_count=0),
                _mk_cursor_entry("Bottom", "CUR_3_END"),
            ],
            terminate_bottom=True,
        ),
        "4": _wrap_payload(
            [
                _mk_tweet_node("4", "1", reply_count=1),
                _mk_tweet_node("40", "4", reply_count=0),
                _mk_cursor_entry("Bottom", "CUR_4_END"),
            ],
            terminate_bottom=True,
        ),
    }

    calls: list[tuple[str, str, str]] = []

    class SmartFakePage:
        url = "https://x.com/i/status/1"

        async def evaluate(self, _script, arg):
            qs = parse_qs(urlparse(arg["url"]).query)
            v = json.loads(qs["variables"][0])
            fid = v["focalTweetId"]
            mode = v["rankingMode"]
            cur = v.get("cursor", "")
            calls.append((fid, mode, cur))
            payload = sub_payloads.get(fid, root_payload)
            return {"ok": True, "status": 200, "headers": {}, "body": json.dumps(payload)}

    async def scenario():
        cfg = ScrapeConfig(
            url="https://x.com/i/status/1",
            root_id="1",
            max_depth=2,
            multi_ranking=True,
            speed="fast",
        )
        scraper = Scraper(cfg, "opt-task")
        scraper.rate_limiter.next_delay = lambda extra=0.0: 0.0
        scraper.graphql_endpoint = "https://x.com/i/api/graphql/Q1/TweetDetail"
        scraper.query_id = "Q1"

        # 模拟首屏拦截（Relevance 模式，已终止）
        class FakeResp:
            url = (
                "https://x.com/i/api/graphql/Q1/TweetDetail"
                "?variables=%7B%22focalTweetId%22%3A%221%22%2C%22rankingMode%22%3A%22Relevance%22%7D"
                "&features=%7B%7D"
            )
            status = 200
            request = None

            async def all_headers(self):
                return {}

            async def json(self):
                return root_payload

        await scraper._on_response(FakeResp())
        ok = await scraper._run_main_engine(SmartFakePage())
        assert ok is True
        return scraper

    scraper = asyncio.run(scenario())

    # 验证 1：主帖 Relevance 首屏已终止，不应再请求 ("1", "Relevance", ...)
    assert not any(fid == "1" and mode == "Relevance" for fid, mode, _ in calls)
    # 主帖 Recency 只打 1 次（收到 TimelineTerminateTimeline 立刻结束）
    assert sum(1 for fid, mode, _ in calls if fid == "1" and mode == "Recency") == 1
    # 验证 2：节点 2 已抓齐全部 1 条直属回复（3），被剪枝跳过，0 次请求！
    assert not any(fid == "2" for fid, _, _ in calls)
    assert scraper.skipped_bfs == 1
    # 验证 3：节点 4（depth=1）与节点 3（depth=2，通过已剪枝的节点 2 遍历下来）都只打了 1 次 Relevance，
    #        打完后已满足 reply_count，跳过 Recency！
    assert [c for c in calls if c[0] == "4"] == [("4", "Relevance", "")]
    assert [c for c in calls if c[0] == "3"] == [("3", "Relevance", "")]
    # 全部推文都抓全
    assert {"1", "2", "3", "4", "30", "40"} <= set(scraper.tweets.keys())


def test_fetch_conversation_retries_after_429_wait(monkeypatch, tmp_path):
    """命中可接受的 429 并等待完成后，应自动重试并拿到数据。"""
    monkeypatch.setattr(config, "RAW_CAPTURES_DIR", tmp_path / "raw")

    attempts = {"n": 0}
    ok_payload = _wrap_payload([_mk_tweet_node("2", "1")], terminate_bottom=True)

    class RetryPage:
        async def evaluate(self, _script, _arg):
            attempts["n"] += 1
            if attempts["n"] == 1:
                return {"ok": False, "status": 429, "headers": {"x-rate-limit-reset": "1"}, "body": ""}
            return {"ok": True, "status": 200, "headers": {}, "body": json.dumps(ok_payload)}

    async def scenario():
        scraper = Scraper(ScrapeConfig(url="https://x.com/i/status/1", root_id="1"), "retry429")
        scraper.graphql_endpoint = "https://x.com/i/api/graphql/Q1/TweetDetail"
        scraper.query_id = "Q1"

        async def fast_handle(status, headers=None):
            return True

        scraper.rate_limiter.handle_response = fast_handle
        added, _ = await scraper._fetch_conversation(RetryPage(), "1", "Relevance")
        assert added == 1
        assert attempts["n"] == 2
        assert "2" in scraper.tweets

    asyncio.run(scenario())


def test_rate_limiter_adaptive_backoff_when_quota_low():
    limiter = RateLimiter(wait_range=(0.2, 0.3))
    limiter.observe_headers({"X-Rate-Limit-Remaining": "5", "X-Rate-Limit-Limit": "150"})
    assert limiter.state.quota_remaining == 5
    assert limiter.state.quota_limit == 150
    delay = limiter.next_delay()
    assert delay >= config.RATE_LIMIT_BACKOFF_WAIT_RANGE[0]


# ---------------------------------------------------------------------------
# 4. 合并保留、API 新增接口与状态同步
# ---------------------------------------------------------------------------

def test_merge_tweets_preserves_unique_fields_and_max_metrics_both_ways():
    t_short = Tweet(
        id="1",
        text="short",
        in_reply_to_id="0",
        metrics={"reply_count": 5, "like_count": 20},
    )
    t_long = Tweet(
        id="1",
        text="much longer full text here",
        metrics={"reply_count": 1, "view_count": 999},
    )
    merged = merge_tweets([t_short, t_long])["1"]
    assert merged.text == "much longer full text here"
    assert merged.in_reply_to_id == "0"
    assert merged.metrics.reply_count == 5
    assert merged.metrics.like_count == 20
    assert merged.metrics.view_count == 999


def test_api_delete_file_and_pair_and_captures(client, tmp_path, monkeypatch):
    outputs = main_module.config.OUTPUTS_DIR
    (outputs / "111_20261213_000000.json").write_text('{"meta":{}}', encoding="utf-8")
    (outputs / "111_20261213_000000.md").write_text("# md", encoding="utf-8")

    # 拒绝路径穿越删除
    assert client.delete("/api/files/..%2Fapp%2Fmain.py").status_code in (400, 403)

    # pair=true 成对删除
    resp = client.delete("/api/files/111_20261213_000000.json?pair=true")
    assert resp.status_code == 200
    assert set(resp.json()["deleted"]) == {
        "111_20261213_000000.json",
        "111_20261213_000000.md",
    }
    assert not (outputs / "111_20261213_000000.json").exists()
    assert not (outputs / "111_20261213_000000.md").exists()

    # captures 列表
    raw_root = tmp_path / "raw_captures"
    task_dir = raw_root / "abc123"
    task_dir.mkdir(parents=True)
    (task_dir / "0001_test.json").write_text("{}", encoding="utf-8")
    (task_dir / "manifest.json").write_text(
        json.dumps({"task_id": "abc123", "root_id": "999", "source_url": "https://x.com/i/status/999"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(main_module.config, "RAW_CAPTURES_DIR", raw_root)
    cap_resp = client.get("/api/captures")
    assert cap_resp.status_code == 200
    caps = cap_resp.json()["captures"]
    assert len(caps) == 1
    assert caps[0]["task_id"] == "abc123"
    assert caps[0]["root_id"] == "999"
    assert caps[0]["capture_count"] == 1


def test_task_publish_syncs_state_and_login_expired_marks_failed(monkeypatch):
    async def scenario():
        cfg = ScrapeConfig(url="https://x.com/i/status/1", root_id="1")
        task = main_module.Task("sync-task", cfg)
        await task.publish(
            {
                "type": "progress",
                "captured_count": 42,
                "depth": 2,
                "round_index": 3,
                "queue_size": 5,
                "requests_made": 11,
                "engine_used": "graphql_bfs",
            }
        )
        assert task.state.captured_count == 42
        assert task.state.depth == 2
        assert task.state.requests_made == 11

        class ExpiredScraper:
            def __init__(self, *_a, **_kw):
                pass

            async def run(self):
                return ScrapeOutcome(
                    tweets=[],
                    engine_used="graphql_bfs",
                    stop_reason="login_expired",
                    login_expired=True,
                )

        monkeypatch.setattr(main_module, "Scraper", ExpiredScraper)
        await main_module._run_scrape(task)
        assert task.state.status == "failed"
        assert task.state.error and "登录态" in task.state.error
        assert task.output_json is None

    asyncio.run(scenario())


def test_shutdown_endpoint_respects_running_task_and_calls_callback(client, idle_scraper):
    called = {"count": 0}
    main_module.app.state.shutdown_callback = lambda: called.__setitem__("count", called["count"] + 1)
    try:
        # 有运行中任务时默认拒绝关闭（409），保护未导出数据
        client.post("/api/tasks", json={"url": "https://x.com/user/status/123"})
        r_conflict = client.post("/api/shutdown")
        assert r_conflict.status_code == 409

        # 清空运行中任务后可正常安全关闭
        main_module.manager.tasks.clear()
        main_module.manager.order.clear()
        r_ok = client.post("/api/shutdown")
        assert r_ok.status_code == 200
        assert r_ok.json()["ok"] is True

        import time
        time.sleep(0.35)
        assert called["count"] == 1
    finally:
        main_module.app.state.shutdown_callback = None
