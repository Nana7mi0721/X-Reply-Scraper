"""Web API 层单测：互斥保护、路径穿越、历史与 SSE。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi import HTTPException

from app import main as main_module


# ---------------------------------------------------------------------------
# 基础接口
# ---------------------------------------------------------------------------

def test_health(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["ok"] is True


def test_index_page_served(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "X Reply Scraper" in response.text


def test_auth_status(client):
    response = client.get("/api/auth/status")
    assert response.status_code == 200
    data = response.json()
    assert "profile_exists" in data
    assert "logged_in" in data


# ---------------------------------------------------------------------------
# 任务互斥（验收标准 2）
# ---------------------------------------------------------------------------

def test_only_one_task_at_a_time(client, idle_scraper):
    payload = {"url": "https://x.com/user/status/1234567890", "max_depth": 1}
    first = client.post("/api/tasks", json=payload)
    assert first.status_code == 200
    assert first.json()["task_id"]

    second = client.post("/api/tasks", json=payload)
    assert second.status_code == 409
    assert "detail" in second.json()


def test_task_with_invalid_url_returns_400(client, idle_scraper):
    response = client.post("/api/tasks", json={"url": "https://x.com/user"})
    assert response.status_code == 400


def test_task_with_empty_url_returns_400(client, idle_scraper):
    response = client.post("/api/tasks", json={"url": ""})
    assert response.status_code == 400


def test_stop_unknown_task_returns_404(client):
    assert client.post("/api/tasks/nope/stop").status_code == 404


def test_stop_marks_task_stopping(client, idle_scraper):
    task_id = client.post(
        "/api/tasks", json={"url": "https://x.com/user/status/1"}
    ).json()["task_id"]
    response = client.post(f"/api/tasks/{task_id}/stop")
    assert response.status_code == 200
    assert response.json()["status"] == "stopping"


# ---------------------------------------------------------------------------
# SSE（验收标准 4）
# ---------------------------------------------------------------------------

class _StubRequest:
    """最小化的 Request 替身：几次调用后报告断开。"""

    def __init__(self) -> None:
        self._calls = 0

    async def is_disconnected(self) -> bool:
        self._calls += 1
        return self._calls > 3


def test_sse_stream_emits_status():
    """SSE 首个事件应是任务状态快照。

    TestClient 无法真正流式读取，因此直接驱动路由返回的 StreamingResponse。
    """

    async def scenario():
        cfg = main_module.ScrapeConfig(
            url="https://x.com/user/status/1", root_id="1"
        )
        task = main_module.Task("sse-task", cfg)
        main_module.manager.tasks["sse-task"] = task
        try:
            response = await main_module.task_events("sse-task", _StubRequest())
            iterator = response.body_iterator
            chunk = await iterator.__anext__()
            assert chunk.startswith("data:")
            payload = json.loads(chunk[len("data:") :].strip())
            assert payload["type"] == "status"
            assert payload["task_id"] == "sse-task"
            await iterator.aclose()
        finally:
            main_module.manager.tasks.pop("sse-task", None)

    asyncio.run(scenario())


def test_sse_publishes_progress_and_done_events():
    """任务发布的事件应当依次出现在 SSE 流中。"""

    async def scenario():
        cfg = main_module.ScrapeConfig(
            url="https://x.com/user/status/1", root_id="1"
        )
        task = main_module.Task("sse-task-2", cfg)
        main_module.manager.tasks["sse-task-2"] = task
        try:
            response = await main_module.task_events("sse-task-2", _StubRequest())
            iterator = response.body_iterator
            await iterator.__anext__()  # 状态快照

            await task.publish({"type": "progress", "captured_count": 7})
            chunk = await iterator.__anext__()
            payload = json.loads(chunk[len("data:") :].strip())
            assert payload["type"] == "progress"
            assert payload["captured_count"] == 7

            await task.publish({"type": "done", "status": "completed"})
            chunk = await iterator.__anext__()
            payload = json.loads(chunk[len("data:") :].strip())
            assert payload["type"] == "done"
            assert payload["status"] == "completed"

            # done 之后流应当结束
            with pytest.raises(StopAsyncIteration):
                await iterator.__anext__()
            await iterator.aclose()
        finally:
            main_module.manager.tasks.pop("sse-task-2", None)

    asyncio.run(scenario())


def test_sse_unknown_task_returns_404(client):
    assert client.get("/api/tasks/nope/events").status_code == 404


# ---------------------------------------------------------------------------
# 路径穿越（验收标准 5）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "path",
    [
        "/api/files/..%2Fapp%2Fmain.py",
        "/api/files/..%2F..%2Frequirements.txt",
        "/api/files/%2e%2e%2fapp%2fmain.py",
        "/api/preview/..%2Fapp%2Fmain.py",
        "/api/files/..%5Capp%5Cmain.py",
    ],
)
def test_path_traversal_is_rejected(client, path):
    """编码过的穿越路径必须命中处理器并被拒绝（400/403）。"""
    response = client.get(path)
    assert response.status_code in (400, 403), f"{path} -> {response.status_code}"
    assert "app/main.py" not in response.text


@pytest.mark.parametrize(
    "filename",
    [
        "../app/main.py",
        "..\\app\\main.py",
        "..%2Fapp%2Fmain.py",
        "sub/dir/file.json",
        "",
        ".",
        "..",
        ".hidden.json",
        "file.json\x00.txt",
    ],
)
def test_safe_output_path_rejects_unsafe_names(filename):
    """未编码的穿越文件名在服务端同样被拒绝。

    注意：多数 HTTP 客户端会在发出请求前把路径中的 ``..`` 规范化掉，
    因此这里直接校验服务端的路径校验函数。
    """
    with pytest.raises(HTTPException) as exc:
        main_module._safe_output_path(filename)
    assert exc.value.status_code in (400, 403)


def test_safe_output_path_accepts_plain_filename(client):
    outputs = main_module.config.OUTPUTS_DIR
    (outputs / "plain.json").write_text("{}", encoding="utf-8")
    path = main_module._safe_output_path("plain.json")
    assert path.name == "plain.json"


def test_valid_file_is_served(client):
    outputs = main_module.config.OUTPUTS_DIR
    (outputs / "123_test.json").write_text('{"ok": true}', encoding="utf-8")
    response = client.get("/api/files/123_test.json")
    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_missing_file_returns_404(client):
    assert client.get("/api/files/nope.json").status_code == 404


def test_download_sets_attachment_header(client):
    outputs = main_module.config.OUTPUTS_DIR
    (outputs / "123_test.md").write_text("# hi", encoding="utf-8")
    response = client.get("/api/files/123_test.md?download=true")
    assert response.status_code == 200
    assert "attachment" in response.headers.get("content-disposition", "")


# ---------------------------------------------------------------------------
# 历史
# ---------------------------------------------------------------------------

def test_history_lists_outputs(client):
    outputs = main_module.config.OUTPUTS_DIR
    (outputs / "999_h.json").write_text(
        json.dumps({"meta": {"root_id": "999", "total_tweets": 3}}), encoding="utf-8"
    )
    response = client.get("/api/history")
    assert response.status_code == 200
    files = response.json()["files"]
    assert any(entry["filename"] == "999_h.json" for entry in files)
    entry = next(e for e in files if e["filename"] == "999_h.json")
    assert entry["meta"]["total_tweets"] == 3


def test_preview_returns_tree_json(client):
    outputs = main_module.config.OUTPUTS_DIR
    (outputs / "1_h.json").write_text(
        json.dumps({"meta": {"root_id": "1"}, "root": {"id": "1"}, "ancestors": [],
                    "orphan_replies": []}),
        encoding="utf-8",
    )
    response = client.get("/api/preview/1_h.json")
    assert response.status_code == 200
    assert response.json()["root"]["id"] == "1"


# ---------------------------------------------------------------------------
# 离线重建
# ---------------------------------------------------------------------------

def test_rebuild_without_raw_captures_returns_404(client):
    assert client.post("/api/tasks/unknown-task/rebuild").status_code == 404


def test_rebuild_from_raw_captures(client, tmp_path, monkeypatch):
    fixture = Path(__file__).parent / "fixtures" / "sample_tweet_detail.json"
    raw_dir = tmp_path / "raw_captures" / "task-abc"
    raw_dir.mkdir(parents=True)
    (raw_dir / "0001_tweetdetail.json").write_text(
        fixture.read_text(encoding="utf-8"), encoding="utf-8"
    )
    monkeypatch.setattr(main_module.config, "RAW_CAPTURES_DIR", tmp_path / "raw_captures")

    response = client.post("/api/tasks/task-abc/rebuild")
    assert response.status_code == 200
    data = response.json()
    assert data["total_tweets"] == 9

    outputs = main_module.config.OUTPUTS_DIR
    assert (outputs / data["output_json"]).exists()
    assert (outputs / data["output_md"]).exists()


# ---------------------------------------------------------------------------
# 同源校验（防跨站 CSRF）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "origin",
    [
        "https://evil.example",
        "http://evil.example:8000",
        "http://localhost.evil.example",
        "http://127.0.0.1.evil.example:8000",
        "https://127.0.0.1:8000",
        "null",
        "",
    ],
)
def test_cross_origin_write_requests_rejected_with_403(client, idle_scraper, origin):
    """携带非本机 Origin 的写操作必须被拒绝，防止网页跨站 CSRF。"""
    resp_shutdown = client.post("/api/shutdown", headers={"Origin": origin})
    assert resp_shutdown.status_code == 403

    resp_task = client.post(
        "/api/tasks",
        json={"url": "https://x.com/user/status/1234567890"},
        headers={"Origin": origin},
    )
    assert resp_task.status_code == 403

    resp_delete = client.delete(
        "/api/files/nonexistent.json",
        headers={"Origin": origin},
    )
    assert resp_delete.status_code == 403


@pytest.mark.parametrize(
    "origin",
    [
        "http://127.0.0.1:8000",
        "http://127.0.0.1",
        "http://localhost:8001",
        "http://localhost",
    ],
)
def test_local_origin_write_requests_allowed(client, origin):
    """本机 127.0.0.1 / localhost 来源及无 Origin 的本地脚本请求应正常放行。"""
    # 传入空 URL 验证请求穿过中间件并抵达业务参数校验（400 而非 403）
    resp = client.post("/api/tasks", json={"url": ""}, headers={"Origin": origin})
    assert resp.status_code == 400


def test_cross_origin_get_request_is_not_blocked(client):
    """仅限制写请求，GET 健康检查不受 Origin 影响。"""
    resp = client.get("/api/health", headers={"Origin": "https://evil.example"})
    assert resp.status_code == 200

