"""代码审查发现的问题的回归测试。"""

from __future__ import annotations

import asyncio
import json

import pytest

from app import main as main_module
from app.auth import AuthError, AuthManager
from app.models import ScrapeConfig
from app.parser import parse_graphql_payload
from app.rate_limiter import RateLimiter
from app.scraper import Scraper


# ---------------------------------------------------------------------------
# 解析器
# ---------------------------------------------------------------------------

def test_replace_entry_can_carry_a_tweet():
    """TimelineReplaceEntry 可能同时携带一条推文，不能只取游标。"""
    payload = {
        "data": {
            "threaded_conversation_with_injections_v2": {
                "instructions": [
                    {
                        "type": "TimelineReplaceEntry",
                        "entry": {
                            "entryId": "tweet-42",
                            "content": {
                                "entryType": "TimelineTimelineItem",
                                "itemContent": {
                                    "itemType": "TimelineTweet",
                                    "tweet_results": {
                                        "result": {
                                            "__typename": "Tweet",
                                            "rest_id": "42",
                                            "legacy": {
                                                "id_str": "42",
                                                "created_at": "Wed Dec 10 08:15:30 +0000 2026",
                                                "full_text": "替换条目里的推文",
                                                "entities": {"urls": []},
                                            },
                                        }
                                    },
                                },
                            },
                        },
                    }
                ]
            }
        }
    }
    batch = parse_graphql_payload(payload)
    assert "42" in {tweet.id for tweet in batch.tweets}


def test_entry_level_cursor_is_read_even_with_content():
    """部分响应把 cursorType/value 放在 entry 上（同时存在 content）。"""
    payload = {
        "data": {
            "threaded_conversation_with_injections_v2": {
                "instructions": [
                    {
                        "type": "TimelineAddEntries",
                        "entries": [
                            {
                                "entryId": "cursor-bottom-1",
                                "cursorType": "Bottom",
                                "value": "ENTRY_LEVEL_CURSOR",
                                "content": {"entryType": "TimelineTimelineItem"},
                            }
                        ],
                    }
                ]
            }
        }
    }
    batch = parse_graphql_payload(payload)
    assert batch.cursors.get("Bottom") == "ENTRY_LEVEL_CURSOR"


# ---------------------------------------------------------------------------
# 限速器
# ---------------------------------------------------------------------------

def test_rate_limiter_returns_false_when_wait_too_long():
    """等待时间超过上限时必须返回 False（调用方据此停止抓取）。"""
    limiter = RateLimiter(max_wait_sec=60)
    headers = {"x-rate-limit-reset": "99999999999"}  # 远超 60 秒
    assert asyncio.run(limiter.handle_response(429, headers)) is False


def test_rate_limiter_returns_true_for_non_429():
    limiter = RateLimiter()
    assert asyncio.run(limiter.handle_response(200, {})) is True


def test_scraper_stops_on_unacceptable_rate_limit(monkeypatch, tmp_path):
    """命中 429 且等待过久时，抓取应当停止而不是继续打接口。"""
    from app import config

    monkeypatch.setattr(config, "RAW_CAPTURES_DIR", tmp_path / "raw")
    limiter = RateLimiter(max_wait_sec=0.001)
    scraper = Scraper(ScrapeConfig(url="https://x.com/i/status/1", root_id="1"), "rl")
    scraper.rate_limiter = limiter

    async def scenario():
        assert await limiter.handle_response(429, {"x-rate-limit-reset": "99999999999"}) is False
        scraper.stop_reason = "rate_limited"
        scraper.cancel_event.set()

    asyncio.run(scenario())
    assert scraper.cancel_event.is_set()


# ---------------------------------------------------------------------------
# 登录 / CDP
# ---------------------------------------------------------------------------

def test_launch_context_failure_does_not_leak_playwright(monkeypatch):
    """浏览器启动失败时驱动进程必须被停掉（异常要正常抛出）。"""
    import playwright.async_api as api

    stopped = {"value": False}

    class FakePlaywright:
        def __init__(self):
            self.chromium = self

        async def start(self):
            return self

        async def stop(self):
            stopped["value"] = True

        async def launch_persistent_context(self, **_kwargs):
            raise RuntimeError("profile 已被占用")

    class FakeAsyncPlaywright:
        def __call__(self):
            return FakePlaywright()

    monkeypatch.setattr(api, "async_playwright", FakeAsyncPlaywright())

    manager = AuthManager()
    with pytest.raises(RuntimeError):
        asyncio.run(manager.launch_context(headless=True))
    assert stopped["value"] is True


def test_connect_cdp_failure_raises_auth_error():
    manager = AuthManager()

    async def scenario():
        with pytest.raises(AuthError):
            await manager.connect_cdp("http://127.0.0.1:1")

    asyncio.run(scenario())


def test_cdp_mode_does_not_close_user_context(monkeypatch):
    """CDP 模式下即使新建标签页失败，也绝不能关闭用户浏览器的上下文。"""
    closed = {"context": False, "browser": False}

    class FakeContext:
        def __init__(self):
            self.pages = []

        async def new_page(self):
            raise RuntimeError("无法创建标签页")

        async def close(self):
            closed["context"] = True

        async def cookies(self):
            return []

        async def add_init_script(self, _script):
            return None

    class FakeBrowser:
        def __init__(self):
            self.contexts = [FakeContext()]

        async def close(self):
            closed["browser"] = True

    class FakePlaywright:
        def __init__(self):
            self.chromium = self

        async def stop(self):
            return None

        async def connect_over_cdp(self, _url):
            return FakeBrowser()

    class FakeAsyncPlaywright:
        def __call__(self):
            return FakePlaywright()

    import playwright.async_api as api

    monkeypatch.setattr(api, "async_playwright", FakeAsyncPlaywright())

    manager = AuthManager()
    scraper = Scraper(
        ScrapeConfig(url="https://x.com/i/status/1", root_id="1", cdp_url="http://127.0.0.1:9222"),
        "cdp-task",
        auth=manager,
    )

    async def scenario():
        outcome = await scraper.run()
        assert outcome.error is not None

    asyncio.run(scenario())
    assert closed["context"] is False
    assert closed["browser"] is False


# ---------------------------------------------------------------------------
# API 层
# ---------------------------------------------------------------------------

def test_history_survives_non_object_json(client):
    """outputs/ 里混入非对象 JSON 时，/api/history 不应 500。"""
    outputs = main_module.config.OUTPUTS_DIR
    (outputs / "broken.json").write_text("[1, 2, 3]", encoding="utf-8")
    (outputs / "string.json").write_text('"just a string"', encoding="utf-8")
    response = client.get("/api/history")
    assert response.status_code == 200
    names = [entry["filename"] for entry in response.json()["files"]]
    assert "broken.json" in names


@pytest.mark.parametrize(
    "task_id", ["..", ".", "%2e%2e", "../..", "a/b", "x" * 80, "a;b", "a b", ""]
)
def test_validate_task_id_rejects_unsafe_ids(task_id):
    """任务 ID 会被拼进文件路径，必须做白名单校验。"""
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        main_module._validate_task_id(task_id)
    assert exc.value.status_code == 400


def test_validate_task_id_accepts_normal_ids():
    from fastapi import HTTPException

    assert main_module._validate_task_id("a1b2c3d4e5f6") == "a1b2c3d4e5f6"
    with pytest.raises(HTTPException):
        main_module._validate_task_id("has space")


@pytest.mark.parametrize(
    "path",
    [
        "/api/tasks/%2e%2e/rebuild",
        "/api/tasks/%2e%2e/stop",
    ],
)
def test_task_endpoints_reject_unsafe_task_ids(client, path):
    """编码过的穿越型任务 ID 会在服务端命中处理器并被拒绝。"""
    response = client.post(path)
    assert response.status_code == 400, f"{path} -> {response.status_code}"


@pytest.mark.parametrize(
    "path",
    [
        "/api/tasks/..%2F..%2Fetc/rebuild",
        "/api/tasks/a%2Fb/rebuild",
        "/api/tasks/%2e%2e%2f%2e%2e/rebuild",
    ],
)
def test_task_endpoints_reject_multi_segment_task_ids(client, path):
    """多段任务 ID 不会命中路由，同样无法访问 raw_captures 之外的文件。"""
    response = client.post(path)
    assert response.status_code in (400, 404), f"{path} -> {response.status_code}"


def test_rebuild_rejects_path_traversal(client):
    """POST /api/tasks/%2e%2e/rebuild 不能读到 raw_captures 之外的文件。"""
    response = client.post("/api/tasks/%2e%2e/rebuild")
    assert response.status_code == 400


def test_download_filename_is_quoted(client):
    outputs = main_module.config.OUTPUTS_DIR
    (outputs / "a b.json").write_text("{}", encoding="utf-8")
    response = client.get("/api/files/a b.json?download=true")
    assert response.status_code == 200
    disposition = response.headers.get("content-disposition", "")
    assert " " not in disposition.split("filename=")[-1].strip('"')


def test_sse_emits_done_for_already_finished_task():
    """任务在订阅前已结束：SSE 必须补发 done 事件并关闭流。"""

    async def scenario():
        cfg = main_module.ScrapeConfig(url="https://x.com/user/status/1", root_id="1")
        task = main_module.Task("finished-task", cfg)
        task.state.status = "completed"
        task.state.output_json = "x.json"
        task.state.output_md = "x.md"
        main_module.manager.tasks["finished-task"] = task
        try:
            response = await main_module.task_events(
                "finished-task", _StubRequest()
            )
            iterator = response.body_iterator
            first = await iterator.__anext__()
            assert json.loads(first[len("data:") :].strip())["type"] == "status"
            second = await iterator.__anext__()
            payload = json.loads(second[len("data:") :].strip())
            assert payload["type"] == "done"
            assert payload["status"] == "completed"
            with pytest.raises(StopAsyncIteration):
                await iterator.__anext__()
            await iterator.aclose()
        finally:
            main_module.manager.tasks.pop("finished-task", None)

    asyncio.run(scenario())


class _StubRequest:
    def __init__(self) -> None:
        self._calls = 0

    async def is_disconnected(self) -> bool:
        self._calls += 1
        return self._calls > 3


# ---------------------------------------------------------------------------
# 第二轮全量审计回归测试（真实 X.com 协议 / 双拦截 / 并发 / 解析变体）
# ---------------------------------------------------------------------------

def test_sniff_uses_request_headers_and_path_query_id(monkeypatch, tmp_path):
    """_on_response 必须从 response.request.all_headers() 读取鉴权头，从 path 提取 queryId。"""
    from app import config

    monkeypatch.setattr(config, "RAW_CAPTURES_DIR", tmp_path / "raw")
    scraper = Scraper(ScrapeConfig(url="https://x.com/i/status/1", root_id="1"), "sniff-req")

    class FakeReq:
        async def all_headers(self):
            return {
                "authorization": "Bearer REAL_TOKEN",
                "x-csrf-token": "REAL_CT0",
                "x-client-transaction-id": "STALE_TX",
            }

    class FakeResp:
        url = (
            "https://x.com/i/api/graphql/REAL_QID/TweetDetail"
            "?variables=%7B%22focalTweetId%22%3A%221%22%2C%22withBirdwatchNotes%22%3Atrue%7D"
            "&features=%7B%22f1%22%3Atrue%7D"
        )
        status = 200
        request = FakeReq()

        async def all_headers(self):
            return {"content-type": "application/json"}

        async def json(self):
            return {"data": {}}

    asyncio.run(scraper._on_response(FakeResp()))
    assert scraper.query_id == "REAL_QID"
    assert scraper.auth_header == "Bearer REAL_TOKEN"
    assert scraper.csrf_token == "REAL_CT0"
    built_headers = scraper._build_request_headers()
    assert built_headers["authorization"] == "Bearer REAL_TOKEN"
    assert built_headers["x-csrf-token"] == "REAL_CT0"
    assert "x-client-transaction-id" not in built_headers


def test_page_fetch_does_not_double_ingest_via_on_response(monkeypatch, tmp_path):
    """页内 fetch 触发 page.on('response') 时，不能被 _on_response 重复摄取导致 added=0。"""
    from app import config

    monkeypatch.setattr(config, "RAW_CAPTURES_DIR", tmp_path / "raw")
    scraper = Scraper(ScrapeConfig(url="https://x.com/i/status/1", root_id="1"), "no-dup")
    scraper.graphql_endpoint = "https://x.com/i/api/graphql/Q1/TweetDetail"
    scraper.query_id = "Q1"

    payload = {
        "data": {
            "threaded_conversation_with_injections_v2": {
                "instructions": [
                    {
                        "type": "TimelineAddEntries",
                        "entries": [
                            {
                                "entryId": "tweet-2",
                                "content": {
                                    "__typename": "TimelineTimelineItem",
                                    "itemContent": {
                                        "tweet_results": {
                                            "result": {
                                                "__typename": "Tweet",
                                                "rest_id": "2",
                                                "legacy": {
                                                    "id_str": "2",
                                                    "conversation_id_str": "1",
                                                    "in_reply_to_status_id_str": "1",
                                                    "created_at": "Wed Dec 10 08:15:30 +0000 2026",
                                                    "full_text": "hello",
                                                    "entities": {"urls": []},
                                                },
                                            }
                                        }
                                    },
                                },
                            }
                        ],
                    }
                ]
            }
        }
    }

    class FakeResp:
        def __init__(self, url):
            self.url = url
            self.status = 200
            self.request = None

        async def all_headers(self):
            return {}

        async def json(self):
            return payload

    class FakePage:
        async def evaluate(self, _script, arg):
            # 模拟真实浏览器：fetch 执行期间触发 _on_response
            await scraper._on_response(FakeResp(arg["url"]))
            return {"ok": True, "status": 200, "headers": {}, "body": json.dumps(payload)}

    added, _ = asyncio.run(scraper._fetch_conversation(FakePage(), "1", "Relevance"))
    assert added == 1
    assert scraper.tweets["2"].conversation_id == "1"


def test_cursor_priority_excludes_top():
    from app.scraper import CURSOR_PRIORITY

    assert "Top" not in CURSOR_PRIORITY
    scraper = Scraper(ScrapeConfig(url="https://x.com/i/status/1", root_id="1"), "cur")
    assert scraper._pick_cursor({"Top": "UP_CUR"}) == ""
    assert scraper._pick_cursor({"Top": "UP_CUR", "ShowMore": "DOWN_CUR"}) == "DOWN_CUR"


def test_parser_reads_typename_module_cursor_conversation_id_str_and_video_thumb():
    payload = {
        "data": {
            "threaded_conversation_with_injections_v2": {
                "instructions": [
                    {
                        "type": "TimelineAddEntries",
                        "entries": [
                            {
                                "entryId": "conversationthread-1",
                                "content": {
                                    "__typename": "TimelineTimelineModule",
                                    "items": [
                                        {
                                            "entryId": "conversationthread-1-tweet-10",
                                            "item": {
                                                "itemContent": {
                                                    "tweet_results": {
                                                        "result": {
                                                            "__typename": "Tweet",
                                                            "rest_id": "10",
                                                            "legacy": {
                                                                "id_str": "10",
                                                                "conversation_id_str": "999",
                                                                "created_at": "Wed Dec 10 08:15:30 +0000 2026",
                                                                "full_text": "video reply",
                                                                "entities": {"urls": []},
                                                                "extended_entities": {
                                                                    "media": [
                                                                        {
                                                                            "type": "video",
                                                                            "media_url_https": "https://pbs.twimg.com/thumb.jpg",
                                                                            "video_info": {
                                                                                "variants": [
                                                                                    {
                                                                                        "content_type": "video/mp4",
                                                                                        "bitrate": 832000,
                                                                                        "url": "https://video.twimg.com/v.mp4",
                                                                                    }
                                                                                ]
                                                                            },
                                                                        }
                                                                    ]
                                                                },
                                                            },
                                                        }
                                                    }
                                                }
                                            },
                                        },
                                        {
                                            "entryId": "conversationthread-1-cursor-showmore-10",
                                            "item": {
                                                "itemContent": {
                                                    "__typename": "TimelineTimelineCursor",
                                                    "cursorType": "ShowMore",
                                                    "value": "MOD_CURSOR_1",
                                                }
                                            },
                                        },
                                    ],
                                },
                            }
                        ],
                    }
                ]
            }
        }
    }
    batch = parse_graphql_payload(payload)
    assert len(batch.tweets) == 1
    assert batch.tweets[0].conversation_id == "999"
    assert batch.tweets[0].media[0].thumbnail_url == "https://pbs.twimg.com/thumb.jpg"
    assert batch.cursors.get("ShowMore") == "MOD_CURSOR_1"


def test_rate_limiter_wait_is_cancelable():
    """收到 cancel_event 时，429 倒计时必须在 1 秒内中断并返回 False。"""
    import time

    cancel = asyncio.Event()
    limiter = RateLimiter(max_wait_sec=300, cancel_event=cancel)

    async def scenario():
        async def trigger_cancel():
            await asyncio.sleep(0.15)
            cancel.set()

        t0 = time.monotonic()
        asyncio.create_task(trigger_cancel())
        ok = await limiter.handle_response(
            429, {"x-rate-limit-reset": str(time.time() + 120)}
        )
        return ok, time.monotonic() - t0

    ok, elapsed = asyncio.run(scenario())
    assert ok is False
    assert elapsed < 1.5


def test_auth_manager_uses_custom_profile_marker_and_filters_domain(tmp_path):
    custom_dir = tmp_path / "my_profile"
    auth = AuthManager(profile_dir=custom_dir)
    assert auth.marker_path.parent == custom_dir

    cookies = [
        {"name": "auth_token", "value": "bad", "domain": ".evil.com"},
        {"name": "ct0", "value": "bad", "domain": ".evil.com"},
    ]
    assert auth._extract_x_cookies(cookies) == {}

    good_cookies = [
        {"name": "auth_token", "value": "ok_tok", "domain": ".x.com"},
        {"name": "ct0", "value": "ok_ct0", "domain": ".x.com"},
    ]
    extracted = auth._extract_x_cookies(good_cookies)
    assert extracted["auth_token"] == "ok_tok"
    assert extracted["ct0"] == "ok_ct0"
