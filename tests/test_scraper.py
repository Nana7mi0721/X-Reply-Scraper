"""抓取器离线单测：使用假浏览器验证嗅探、翻页、BFS 与停止条件。"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from app import config
from app.auth import AuthManager
from app.models import ScrapeConfig
from app.scraper import Scraper, rebuild_from_raw


# ---------------------------------------------------------------------------
# 假浏览器
# ---------------------------------------------------------------------------

def _tweet_result(tweet_id: str, parent_id: str | None, text: str = "正文"):
    legacy = {
        "id_str": tweet_id,
        "created_at": "Wed Dec 10 08:15:30 +0000 2026",
        "full_text": text,
        "entities": {"urls": []},
        "reply_count": 0,
        "retweet_count": 0,
        "favorite_count": 0,
        "quote_count": 0,
        "conversation_id": tweet_id,
        "in_reply_to_status_id_str": parent_id,
    }
    return {
        "__typename": "Tweet",
        "rest_id": tweet_id,
        "conversation_id": tweet_id,
        "core": {
            "user_results": {
                "result": {
                    "__typename": "User",
                    "core": {"rest_id": "1", "name": "U", "screen_name": "u"},
                    "avatar": {"image_url": "https://example.com/a.jpg"},
                }
            }
        },
        "legacy": legacy,
    }


def _payload(focal_id: str, reply_id: str) -> dict:
    def entry(tweet_id: str, parent_id: str | None):
        return {
            "entryId": f"tweet-{tweet_id}",
            "sortIndex": tweet_id,
            "content": {
                "entryType": "TimelineTimelineItem",
                "itemContent": {
                    "itemType": "TimelineTweet",
                    "tweet_results": {"result": _tweet_result(tweet_id, parent_id)},
                },
            },
        }

    return {
        "data": {
            "threaded_conversation_with_injections_v2": {
                "conversation_id": focal_id,
                "instructions": [
                    {
                        "type": "TimelineAddEntries",
                        "entries": [
                            entry(focal_id, None),
                            entry(reply_id, focal_id),
                            {
                                "entryId": "cursor-bottom-1",
                                "content": {
                                    "entryType": "TimelineTimelineCursor",
                                    "cursorType": "Bottom",
                                    "value": "CURSOR-1",
                                },
                            },
                        ],
                    }
                ],
            }
        }
    }


class FakeResponse:
    def __init__(self, url: str, payload: dict, status: int = 200):
        self.url = url
        self.status = status
        self._payload = payload

    async def json(self):
        return self._payload

    async def all_headers(self):
        return {"content-type": "application/json", "x-rate-limit-reset": "0"}


class FakePage:
    """模拟 Playwright Page。"""

    def __init__(self):
        self.url = "https://x.com/i/status/1"
        self.viewport_size = {"width": 1280, "height": 800}
        self.handlers: dict[str, object] = {}
        self.fetch_calls: list[str] = []
        self.responses: dict[str, dict] = {}  # focalTweetId -> payload
        self.first_response_url = (
            "https://x.com/i/api/graphql/QQQ/TweetDetail"
            "?variables=%7B%22focalTweetId%22%3A%221%22%2C%22withBirdwatchNotes%22%3Atrue%7D"
            "&features=%7B%7D&fieldToggles=TT"
        )

    def on(self, event, handler):
        self.handlers[event] = handler

    async def goto(self, url, **_kwargs):
        self.url = url
        # 模拟首屏 GraphQL 响应
        handler = self.handlers.get("response")
        if handler is not None:
            await handler(
                FakeResponse(
                    self.first_response_url,
                    self.responses.get("1", _payload("1", "2")),
                )
            )

    async def evaluate(self, script, arg=None):
        if isinstance(arg, dict) and "url" in arg:
            self.fetch_calls.append(arg["url"])
            parsed = urlparse(arg["url"])
            query = parse_qs(parsed.query)
            variables = json.loads(query.get("variables", ["{}"])[0])
            focal = variables.get("focalTweetId", "1")
            cursor = variables.get("cursor", "")
            payload = self.responses.get(focal)
            if payload is None:
                return {"ok": True, "status": 200, "headers": {}, "body": "{}"}
            body = json.dumps(payload)
            if cursor:
                # 第二页没有新内容
                body = json.dumps({"data": {}})
            return {"ok": True, "status": 200, "headers": {}, "body": body}
        return None

    async def wait_for_timeout(self, _ms):
        return None

    async def close(self):
        return None


class FakeContext:
    def __init__(self, page: FakePage):
        self.pages = [page]
        self.page = page

    async def cookies(self):
        return [
            {"name": "auth_token", "value": "token"},
            {"name": "ct0", "value": "csrf"},
        ]

    async def add_init_script(self, _script):
        return None

    async def close(self):
        return None


class FakePlaywright:
    async def stop(self):
        return None


@pytest.fixture()
def fake_browser(monkeypatch, tmp_path):
    """把浏览器替换为假实现，并把原始响应目录指向临时目录。"""
    page = FakePage()

    async def fake_launch(self, headless=False):
        return FakePlaywright(), FakeContext(page)

    monkeypatch.setattr(AuthManager, "launch_context", fake_launch)
    monkeypatch.setattr(config, "RAW_CAPTURES_DIR", tmp_path / "raw_captures")
    return page


def make_config(**kwargs) -> ScrapeConfig:
    base = {
        "url": "https://x.com/i/status/1",
        "root_id": "1",
        "strategy": "smart",
        "max_depth": 1,
        "max_tweets": 50,
        "multi_ranking": False,
    }
    base.update(kwargs)
    return ScrapeConfig(**base)


# ---------------------------------------------------------------------------
# 嗅探与 URL 构造
# ---------------------------------------------------------------------------

def test_sniff_extracts_query_id_and_headers():
    scraper = Scraper(make_config(), "task")
    scraper._sniff(
        "https://x.com/i/api/graphql/QQQ/TweetDetail"
        "?variables=%7B%22withBirdwatchNotes%22%3Atrue%7D&features=%7B%22a%22%3A1%7D&fieldToggles=TT",
        {"Authorization": "Bearer TOKEN", "X-Csrf-Token": "CT0"},
    )
    assert scraper.query_id == "QQQ"
    assert scraper.graphql_endpoint.endswith("/i/api/graphql/QQQ/TweetDetail")
    assert scraper.variables_template.get("withBirdwatchNotes") is True
    assert scraper.features_raw == '{"a":1}'
    assert scraper.field_toggles == "TT"
    assert scraper.auth_header == "Bearer TOKEN"
    assert scraper.csrf_token == "CT0"


def test_build_graphql_url_contains_cursor_and_ranking_mode():
    scraper = Scraper(make_config(), "task")
    scraper.graphql_endpoint = "https://x.com/i/api/graphql/QQQ/TweetDetail"
    scraper.query_id = "QQQ"
    scraper.field_toggles = "TT"
    url = scraper._build_graphql_url("123", "Recency", "CURSOR-1")
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    variables = json.loads(query["variables"][0])
    features = json.loads(query["features"][0])
    assert parsed.path == "/i/api/graphql/QQQ/TweetDetail"
    assert "queryId" not in query
    assert query["fieldToggles"] == ["TT"]
    assert variables["focalTweetId"] == "123"
    assert variables["cursor"] == "CURSOR-1"
    assert variables["rankingMode"] == "Recency"
    assert "rankingMode" not in features


def test_build_graphql_url_without_sniff_returns_empty():
    scraper = Scraper(make_config(), "task")
    assert scraper._build_graphql_url("1", "Relevance") == ""


# ---------------------------------------------------------------------------
# 摄入与去重
# ---------------------------------------------------------------------------

def test_ingest_dedups_and_counts(monkeypatch, tmp_path):
    import asyncio

    monkeypatch.setattr(config, "RAW_CAPTURES_DIR", tmp_path / "raw")

    async def scenario():
        scraper = Scraper(make_config(), "task")
        added, cursors = await scraper._ingest_payload(_payload("1", "2"), "u", "test")
        assert added == 2
        assert cursors["Bottom"] == "CURSOR-1"

        added2, _ = await scraper._ingest_payload(_payload("1", "2"), "u", "test")
        assert added2 == 0
        assert len(scraper.tweets) == 2

    asyncio.run(scenario())


def test_raw_captures_are_written(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setattr(config, "RAW_CAPTURES_DIR", tmp_path / "raw")

    async def scenario():
        scraper = Scraper(make_config(), "my-task")
        await scraper._ingest_payload(_payload("1", "2"), "u", "test")

    asyncio.run(scenario())
    raw_dir = tmp_path / "raw" / "my-task"
    files = list(raw_dir.glob("*.json"))
    assert any(f.name.endswith("_test.json") for f in files)
    assert (raw_dir / "manifest.json").exists()


# ---------------------------------------------------------------------------
# 端到端（假浏览器）
# ---------------------------------------------------------------------------

def test_run_uses_main_engine(fake_browser):
    """主引擎应当通过页内 fetch 抓到主帖与回复。"""
    import asyncio

    async def scenario():
        fake_browser.responses["1"] = _payload("1", "2")
        fake_browser.responses["2"] = _payload("2", "3")
        scraper = Scraper(make_config(), "task-e2e")
        # 关闭节流等待，让单测快速完成
        scraper.rate_limiter.next_delay = lambda extra=0.0: 0.0
        outcome = await scraper.run()

        assert outcome.error is None
        assert outcome.engine_used == "graphql_bfs"
        assert outcome.stop_reason == "exhausted"
        ids = {tweet.id for tweet in outcome.tweets}
        assert {"1", "2"} <= ids
        assert fake_browser.fetch_calls, "应当通过页内 fetch 发起 GraphQL 请求"

    asyncio.run(scenario())


def test_run_reports_cancelled(fake_browser):
    import asyncio

    async def scenario():
        fake_browser.responses["1"] = _payload("1", "2")
        scraper = Scraper(make_config(), "task-cancel")
        scraper.cancel_event.set()
        outcome = await scraper.run()
        assert outcome.stop_reason == "cancelled"
        assert outcome.error is None

    asyncio.run(scenario())


def test_stop_is_prompt(fake_browser):
    """验收标准 4：抓取中点击「停止」应在 3 秒内结束。"""
    import asyncio
    import time

    async def scenario():
        # 每次翻页都返回同一个游标 => 引擎持续循环
        fake_browser.responses["1"] = _payload("1", "2")
        scraper = Scraper(make_config(), "task-stop")
        scraper.rate_limiter.next_delay = lambda extra=0.0: 2.0  # 模拟 2 秒节流等待

        task = asyncio.ensure_future(scraper.run())
        await asyncio.sleep(0.4)
        started = time.monotonic()
        scraper.cancel_event.set()
        outcome = await asyncio.wait_for(task, timeout=5)
        elapsed = time.monotonic() - started

        assert elapsed < 3.0, f"停止耗时 {elapsed:.2f}s，超过 3 秒"
        assert outcome.stop_reason == "cancelled"

    asyncio.run(scenario())


def test_navigation_failure_reports_clear_error(fake_browser):
    """网络不通时给出明确原因，而不是抛出原始异常。"""
    import asyncio

    async def scenario():
        async def failing_goto(_self, url, **_kwargs):
            raise RuntimeError("Page.goto: net::ERR_HTTP_RESPONSE_CODE_FAILURE at " + url)

        fake_browser.goto = failing_goto.__get__(fake_browser)
        scraper = Scraper(make_config(), "task-nav")
        outcome = await scraper.run()
        assert outcome.stop_reason == "navigation_failed"
        assert "页面打开失败" in outcome.error
        assert "网络/代理拦截" in outcome.error

    asyncio.run(scenario())


def test_run_handles_browser_failure(monkeypatch):
    import asyncio

    async def failing_launch(self, headless=False):
        raise RuntimeError("浏览器启动失败")

    monkeypatch.setattr(AuthManager, "launch_context", failing_launch)
    monkeypatch.setattr(config, "RAW_CAPTURES_DIR", Path("data/raw_captures"))

    async def scenario():
        scraper = Scraper(make_config(), "task-fail")
        outcome = await scraper.run()
        assert outcome.error is not None
        assert "浏览器启动失败" in outcome.error
        assert outcome.stop_reason == "error"

    asyncio.run(scenario())


def test_run_rejects_invalid_url():
    import asyncio

    async def scenario():
        cfg = make_config(url="not a url", root_id="")
        scraper = Scraper(cfg, "task-bad-url")
        outcome = await scraper.run()
        assert outcome.stop_reason == "invalid_url"
        assert outcome.error

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 离线重建
# ---------------------------------------------------------------------------

def test_rebuild_from_raw(tmp_path):
    raw_dir = tmp_path / "raw" / "task-x"
    raw_dir.mkdir(parents=True)
    (raw_dir / "0001_x.json").write_text(json.dumps(_payload("1", "2")), encoding="utf-8")
    (raw_dir / "manifest.json").write_text("{}", encoding="utf-8")

    tweets = rebuild_from_raw("task-x", raw_dir)
    ids = {tweet.id for tweet in tweets}
    assert ids == {"1", "2"}


def test_rebuild_from_missing_dir(tmp_path):
    assert rebuild_from_raw("nope", tmp_path / "missing") == []
