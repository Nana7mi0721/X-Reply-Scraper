"""FastAPI 入口：任务调度、SSE 事件流、安全文件下载。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import config
from .auth import AuthManager
from .exporter import save_result
from .models import (
    HistoryEntry,
    ScrapeConfig,
    ScrapeMeta,
    ScrapeResult,
    TaskState,
    parse_tweet_url,
)
from .pw_runtime import call_in_loop
from .scraper import Scraper, rebuild_from_raw, rebuild_from_raw_with_meta
from .tree_builder import build_tree

app = FastAPI(title="X Reply Scraper", version="0.1.0")

_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_ALLOWED_LOCAL_ORIGIN_RE = re.compile(
    r"^http://(?:127\.0\.0\.1|localhost)(?::\d{1,5})?$",
    re.IGNORECASE,
)


@app.middleware("http")
async def verify_local_origin(request: Request, call_next):
    """写操作同源校验：拦截携带跨站 Origin 头的浏览器 CSRF 请求。"""
    if request.method in _WRITE_METHODS:
        origin = request.headers.get("origin")
        if origin is not None and not _ALLOWED_LOCAL_ORIGIN_RE.match(origin.strip()):
            return JSONResponse(
                status_code=403,
                content={"detail": f"拒绝跨站写请求（不允许的 Origin：{origin}）"},
            )
    return await call_next(request)


auth_manager = AuthManager()


# ---------------------------------------------------------------------------
# 任务管理
# ---------------------------------------------------------------------------

class Task:
    """一次抓取任务的运行时状态。"""

    def __init__(self, task_id: str, cfg: ScrapeConfig) -> None:
        self.task_id = task_id
        self.cfg = cfg
        self.state = TaskState(task_id=task_id, status="pending", updated_at=_now())
        # 线程安全：抓取可能在独立的 Playwright 线程里被取消
        self.cancel_event = threading.Event()
        self.subscribers: list[asyncio.Queue] = []
        self.result: ScrapeResult | None = None
        self.output_json: str | None = None
        self.output_md: str | None = None
        self.created_at = time.time()
        #: 最近 200 条日志，供刷新页面后恢复实时日志流
        self.logs: deque[dict[str, Any]] = deque(maxlen=200)
        #: 持有后台任务的强引用，避免被 GC 提前回收
        self.runner: asyncio.Task | None = None

    # -- 事件 ------------------------------------------------------------
    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue()
        self.subscribers.append(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        if queue in self.subscribers:
            self.subscribers.remove(queue)

    async def publish(self, event: dict[str, Any]) -> None:
        self.state.updated_at = _now()
        etype = event.get("type")
        if etype == "progress":
            if "captured_count" in event and event["captured_count"] is not None:
                self.state.captured_count = int(event["captured_count"])
            if "depth" in event and event["depth"] is not None:
                self.state.depth = int(event["depth"])
            if "round_index" in event and event["round_index"] is not None:
                self.state.round_index = int(event["round_index"])
            if "queue_size" in event and event["queue_size"] is not None:
                self.state.queue_size = int(event["queue_size"])
            if "requests_made" in event and event["requests_made"] is not None:
                self.state.requests_made = int(event["requests_made"])
            if "rate_limit_remaining" in event:
                self.state.rate_limit_remaining = event["rate_limit_remaining"]
            if event.get("engine_used"):
                self.state.engine_used = str(event["engine_used"])
            self.state.rate_limit_wait_sec = None
        elif etype == "rate_limit":
            remaining = event.get("remaining")
            self.state.rate_limit_wait_sec = float(remaining) if remaining is not None else None
        elif etype == "log":
            self.logs.append(
                {
                    "level": event.get("level", "info"),
                    "message": str(event.get("message", "")),
                    "at": self.state.updated_at,
                }
            )
        elif etype == "status":
            if event.get("message"):
                self.state.message = str(event["message"])
                self.logs.append(
                    {"level": "sys", "message": self.state.message, "at": self.state.updated_at}
                )
        for queue in list(self.subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:  # pragma: no cover - 队列无界，不会满
                pass

    # -- 状态 ------------------------------------------------------------
    def is_running(self) -> bool:
        return self.state.status in {"pending", "running", "stopping"}

    def to_dict(self) -> dict[str, Any]:
        return self.state.model_dump()


class TaskManager:
    """任务集合，保证同一时间只有一个抓取任务在运行。"""

    def __init__(self) -> None:
        self.tasks: dict[str, Task] = {}
        self.order: list[str] = []
        self.lock = asyncio.Lock()

    def get(self, task_id: str) -> Task | None:
        return self.tasks.get(task_id)

    def running_task(self) -> Task | None:
        for task_id in reversed(self.order):
            task = self.tasks.get(task_id)
            if task and task.is_running():
                return task
        return None

    async def create(self, cfg: ScrapeConfig) -> Task:
        async with self.lock:
            running = self.running_task()
            if running is not None:
                raise HTTPException(
                    status_code=409,
                    detail=f"已有抓取任务在运行（{running.task_id}），请先停止后再提交。",
                )
            task_id = uuid.uuid4().hex[:12]
            task = Task(task_id, cfg)
            self.tasks[task_id] = task
            self.order.append(task_id)
            return task

    def list_tasks(self) -> list[dict[str, Any]]:
        return [self.tasks[tid].to_dict() for tid in reversed(self.order)]


manager = TaskManager()
login_task: asyncio.Task | None = None


TASK_ID_RE = re.compile(r"^[0-9a-zA-Z_-]{1,64}$")


def _validate_task_id(task_id: str) -> str:
    """校验任务 ID，防止路径穿越（如 ``..``）。"""
    if not TASK_ID_RE.match(task_id or ""):
        raise HTTPException(status_code=400, detail="非法任务 ID")
    return task_id


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# 抓取执行
# ---------------------------------------------------------------------------

async def _run_scrape(task: Task) -> None:
    """后台执行抓取任务并落盘导出。"""
    cfg = task.cfg
    server_loop = asyncio.get_running_loop()
    task.state.status = "running"
    task.state.message = "正在启动浏览器……"
    await task.publish({"type": "status", "status": "running", "message": task.state.message})

    async def publish(event: dict[str, Any]) -> None:
        """把事件转发回服务主循环（SSE 订阅队列属于主循环）。"""

        async def _do() -> None:
            await task.publish(event)

        await call_in_loop(server_loop, _do)

    def make_meta(outcome) -> ScrapeMeta:
        return ScrapeMeta(
            source_url=cfg.url,
            root_id=cfg.root_id,
            scraped_at=_now(),
            engine_used=outcome.engine_used,
            ranking_modes=list(outcome.ranking_modes),
            max_depth=cfg.max_depth,
            unavailable_count=outcome.unavailable_count,
            truncated=outcome.truncated,
            stop_reason=outcome.stop_reason,
        )

    scraper = Scraper(
        cfg,
        task.task_id,
        on_event=publish,
        cancel_event=task.cancel_event,
        auth=auth_manager,
    )

    try:
        outcome = await scraper.run()
        meta = make_meta(outcome)
        result = build_tree(outcome.tweets, cfg.root_id, meta=meta)
        task.result = result

        failed = bool(outcome.error)
        login_expired = bool(outcome.login_expired or outcome.stop_reason == "login_expired")
        if outcome.tweets or (not failed and not login_expired):
            json_path, md_path = await asyncio.to_thread(
                save_result, result, config.OUTPUTS_DIR
            )
            task.output_json = json_path.name
            task.output_md = md_path.name
        else:
            task.output_json = None
            task.output_md = None
        cancelled = outcome.stop_reason == "cancelled"
        error_msg = outcome.error
        if cancelled:
            status = "stopped"
            message = "已停止，已导出已抓数据"
        elif login_expired:
            if outcome.tweets:
                status = "stopped"
                message = "登录态已失效，已导出已抓数据，请重新登录"
            else:
                status = "failed"
                message = "登录态已失效，请重新登录后重试"
                error_msg = error_msg or "检测到登录态失效（跳转至登录页），请重新登录"
        elif failed:
            status = "failed"
            message = "抓取失败"
        elif outcome.stop_reason == "rate_limited":
            status = "completed" if outcome.tweets else "failed"
            message = "命中 429 限流上限，已导出已抓数据" if outcome.tweets else "命中 429 限流上限"
        else:
            status = "completed"
            message = "抓取完成"

        task.state.status = status
        task.state.message = message
        task.state.error = error_msg
        task.state.captured_count = result.meta.total_tweets
        task.state.engine_used = outcome.engine_used
        task.state.rate_limit_wait_sec = None
        task.state.output_json = task.output_json
        task.state.output_md = task.output_md
        task.state.stop_reason = outcome.stop_reason
        task.state.updated_at = _now()

        await task.publish(
            {
                "type": "done",
                "status": status,
                "output_json": task.output_json,
                "output_md": task.output_md,
                "stop_reason": outcome.stop_reason,
                "engine_used": outcome.engine_used,
                "captured_count": result.meta.total_tweets,
                "requests_made": task.state.requests_made,
                "meta": result.meta.model_dump(),
                "error": error_msg,
                "message": message,
            }
        )
    except Exception as exc:  # noqa: BLE001
        task.state.status = "failed"
        task.state.error = f"{type(exc).__name__}: {exc}"
        task.state.message = "抓取失败"
        task.state.updated_at = _now()
        await task.publish(
            {
                "type": "done",
                "status": "failed",
                "error": task.state.error,
                "message": task.state.message,
            }
        )


# ---------------------------------------------------------------------------
# 基础接口
# ---------------------------------------------------------------------------

@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "version": app.version}


@app.post("/api/shutdown")
async def shutdown_server(force: bool = Query(False)) -> dict[str, Any]:
    """安全关闭本地 Web 服务（供前端「关闭服务」按钮调用）。"""
    running = manager.running_task()
    if running is not None and not force:
        raise HTTPException(
            status_code=409,
            detail="当前有抓取任务正在运行，请先点「停止并导出已抓数据」后再关闭服务，或再次确认强制关闭。",
        )
    if running is not None:
        running.cancel_event.set()

    callback = getattr(app.state, "shutdown_callback", None)

    def _trigger_exit() -> None:
        if callable(callback):
            try:
                callback()
                return
            except Exception:  # noqa: BLE001
                pass
        # 兜底：直接通过 uvicorn app.main:app 启动时
        import signal

        try:
            os.kill(os.getpid(), signal.SIGINT)
        except Exception:  # noqa: BLE001
            os._exit(0)

    threading.Timer(0.25, _trigger_exit).start()
    return {"ok": True, "message": "服务正在安全关闭…"}


@app.get("/api/auth/status")
async def auth_status() -> dict[str, Any]:
    status = auth_manager.status()
    status["login_window_open"] = login_task is not None and not login_task.done()
    return status


@app.post("/api/auth/login")
async def auth_login(force: bool = Query(False)) -> dict[str, Any]:
    """启动可见 Chromium 登录窗口（后台进行，前端轮询状态）。

    接口会等待浏览器窗口真正起来（最多 30 秒），启动失败时直接返回错误原因，
    避免出现「点了按钮却什么都没发生」的情况。
    ``force=true`` 时会先清空旧 Cookie，便于重新登录或切换账号。
    """
    global login_task
    running = manager.running_task()
    if running is not None and not running.cfg.cdp_url:
        raise HTTPException(
            status_code=409,
            detail=f"当前有抓取任务正在使用本地 Profile（{running.task_id}），请先停止后再打开登录窗口。",
        )
    if login_task is not None and not login_task.done():
        return {"started": False, "message": "登录窗口已打开，请在其中完成登录。"}

    server_loop = asyncio.get_running_loop()
    ready: asyncio.Future = server_loop.create_future()

    async def _apply(error: Exception | None) -> None:
        if not ready.done():
            ready.set_result(error)

    async def _on_ready(error: Exception | None) -> None:
        """运行时线程回调：把「窗口已就绪 / 启动失败」送回主循环。"""
        await call_in_loop(server_loop, lambda: _apply(error))

    async def _open() -> None:
        try:
            kwargs: dict[str, Any] = {
                "timeout_sec": 600,
                "on_log": None,
                "on_ready": _on_ready,
            }
            if force:
                kwargs["force_relogin"] = True
            await auth_manager.open_login_window(**kwargs)
        except Exception as exc:  # noqa: BLE001 - 失败原因已经记录到 last_error
            auth_manager.last_error = str(exc)
            await _on_ready(exc if isinstance(exc, Exception) else None)

    login_task = asyncio.create_task(_open())
    try:
        error = await asyncio.wait_for(asyncio.shield(ready), timeout=30)
    except asyncio.TimeoutError:
        error = None
    if error is not None:
        return JSONResponse(
            status_code=500,
            content={"detail": f"登录窗口启动失败：{error}"},
        )
    return {"started": True, "message": "登录窗口已启动，请手动完成登录。"}


@app.post("/api/auth/test-cdp")
async def auth_test_cdp(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """测试 CDP 地址连通性与登录态。"""
    cdp_url = str((payload or {}).get("cdp_url") or "").strip()
    if not cdp_url:
        raise HTTPException(status_code=400, detail="请填写 CDP 地址，例如 http://127.0.0.1:9222")
    if not cdp_url.lower().startswith(("http://", "https://", "ws://", "wss://")):
        raise HTTPException(status_code=400, detail="CDP 地址必须以 http://、https://、ws:// 或 wss:// 开头")
    try:
        return await auth_manager.test_cdp(cdp_url)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/auth/logout")
async def auth_logout() -> dict[str, Any]:
    """清除登录标记（不会删除 Profile 目录）。"""
    auth_manager.clear_marker()
    return auth_manager.status()


# ---------------------------------------------------------------------------
# 任务接口
# ---------------------------------------------------------------------------

@app.post("/api/tasks")
async def create_task(cfg: ScrapeConfig) -> dict[str, Any]:
    """创建并启动抓取任务（同时只允许一个）。"""
    if not cfg.url.strip():
        raise HTTPException(status_code=400, detail="帖子 URL 不能为空")

    try:
        cfg.root_id = parse_tweet_url(cfg.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not cfg.cdp_url and login_task is not None and not login_task.done():
        raise HTTPException(
            status_code=409,
            detail="登录窗口正在运行，请先完成或关闭登录窗口后再开始抓取。",
        )

    task = await manager.create(cfg)
    task.runner = asyncio.create_task(_run_scrape(task))
    return {"task_id": task.task_id, "status": task.state.status}


@app.get("/api/tasks")
async def list_tasks() -> dict[str, Any]:
    running = manager.running_task()
    return {
        "tasks": manager.list_tasks(),
        "running_task_id": running.task_id if running else None,
    }


@app.get("/api/tasks/{task_id}")
async def get_task(task_id: str) -> dict[str, Any]:
    _validate_task_id(task_id)
    task = manager.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    payload = task.to_dict()
    payload["logs"] = list(task.logs)
    payload["result"] = task.result.model_dump() if task.result else None
    return payload


@app.get("/api/tasks/{task_id}/events")
async def task_events(task_id: str, request: Request) -> StreamingResponse:
    """SSE 事件流。"""
    _validate_task_id(task_id)
    task = manager.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")

    queue = task.subscribe()

    async def generator():
        try:
            # 先把当前状态补发一次
            yield _sse({"type": "status", **task.to_dict()})
            if not task.is_running():
                # 订阅时任务已经结束：补发 done 让前端解除按钮禁用
                yield _sse(_done_event(task))
                return
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield _sse(event)
                if event.get("type") == "done":
                    break
        finally:
            task.unsubscribe(queue)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/tasks/{task_id}/stop")
async def stop_task(task_id: str) -> dict[str, Any]:
    """请求优雅停止任务。"""
    _validate_task_id(task_id)
    task = manager.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    if not task.is_running():
        return {"status": task.state.status, "message": "任务已结束"}

    task.state.status = "stopping"
    task.state.message = "正在停止并导出已抓数据……"
    task.cancel_event.set()
    await task.publish({"type": "status", "status": "stopping", "message": task.state.message})
    return {"status": "stopping", "message": task.state.message}


@app.post("/api/tasks/{task_id}/rebuild")
async def rebuild_task(task_id: str) -> dict[str, Any]:
    """基于原始响应离线重建导出文件。"""
    _validate_task_id(task_id)
    task = manager.get(task_id)
    raw_dir = config.RAW_CAPTURES_DIR / task_id
    if not raw_dir.exists():
        raise HTTPException(status_code=404, detail="该任务没有原始响应缓存")

    tweets, unavailable_count = await asyncio.to_thread(
        rebuild_from_raw_with_meta, task_id, raw_dir
    )
    if not tweets:
        raise HTTPException(status_code=400, detail="原始响应中没有可解析的推文")

    if task is not None:
        cfg = task.cfg
    else:
        manifest_root_id = ""
        manifest_source_url = ""
        manifest_path = raw_dir / "manifest.json"
        if manifest_path.exists():
            try:
                manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(manifest_data, dict):
                    manifest_root_id = str(manifest_data.get("root_id") or "")
                    manifest_source_url = str(manifest_data.get("source_url") or "")
            except (OSError, ValueError):
                pass
        cfg = ScrapeConfig(url=manifest_source_url, root_id=manifest_root_id)

    meta = ScrapeMeta(
        source_url=cfg.url,
        root_id=cfg.root_id,
        scraped_at=_now(),
        engine_used="offline_rebuild",
        ranking_modes=list(cfg.ranking_modes()),
        max_depth=cfg.max_depth,
        unavailable_count=unavailable_count,
        stop_reason="rebuilt",
    )
    result = build_tree(tweets, cfg.root_id, meta=meta)

    json_path, md_path = await asyncio.to_thread(
        save_result, result, config.OUTPUTS_DIR
    )
    if task is not None:
        task.result = result
        task.output_json = json_path.name
        task.output_md = md_path.name

    return {
        "output_json": json_path.name,
        "output_md": md_path.name,
        "total_tweets": result.meta.total_tweets,
        "meta": result.meta.model_dump(),
    }


# ---------------------------------------------------------------------------
# 历史与文件
# ---------------------------------------------------------------------------

#: 元信息缓存：(resolved_path, mtime_ns, size) -> ScrapeMeta | None
_META_CACHE: dict[tuple[str, int, int], ScrapeMeta | None] = {}


def _read_meta(path: Path, stat_result: Any | None = None) -> ScrapeMeta | None:
    try:
        st = stat_result or path.stat()
        cache_key = (str(path.resolve()), st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    if cache_key in _META_CACHE:
        return _META_CACHE[cache_key]

    meta_obj: ScrapeMeta | None = None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("meta"), dict):
            meta_obj = ScrapeMeta.model_validate(data["meta"])
    except Exception:  # noqa: BLE001
        meta_obj = None

    # 控制缓存上限，防止长期运行内存增长
    if len(_META_CACHE) > 512:
        _META_CACHE.clear()
    _META_CACHE[cache_key] = meta_obj
    return meta_obj


def _scan_history_sync(directory: Path) -> list[dict[str, Any]]:
    directory.mkdir(parents=True, exist_ok=True)
    entries: list[HistoryEntry] = []

    def _mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    for path in sorted(directory.glob("*"), key=_mtime, reverse=True):
        if path.suffix not in (".json", ".md") or not path.is_file():
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        entry = HistoryEntry(
            filename=path.name,
            kind="json" if path.suffix == ".json" else "md",
            size=stat.st_size,
            modified_at=datetime.fromtimestamp(stat.st_mtime, timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            meta=_read_meta(path, stat) if path.suffix == ".json" else None,
        )
        entries.append(entry)
    return [entry.model_dump() for entry in entries]


@app.get("/api/history")
async def history() -> dict[str, Any]:
    """列出 outputs/ 中已有的导出文件（线程池 + 元信息缓存）。"""
    files = await asyncio.to_thread(_scan_history_sync, config.OUTPUTS_DIR)
    return {"files": files}


def _scan_captures_sync(directory: Path) -> list[dict[str, Any]]:
    if not directory.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for sub in directory.iterdir():
        if not sub.is_dir() or not TASK_ID_RE.match(sub.name):
            continue
        json_files = [p for p in sub.glob("*.json") if p.name != "manifest.json"]
        if not json_files:
            continue
        root_id = ""
        source_url = ""
        manifest = sub / "manifest.json"
        if manifest.is_file():
            try:
                mdata = json.loads(manifest.read_text(encoding="utf-8"))
                if isinstance(mdata, dict):
                    root_id = str(mdata.get("root_id") or "")
                    source_url = str(mdata.get("source_url") or "")
            except (OSError, ValueError):
                pass
        try:
            mtime = sub.stat().st_mtime
        except OSError:
            mtime = 0.0
        items.append(
            {
                "task_id": sub.name,
                "root_id": root_id,
                "source_url": source_url,
                "capture_count": len(json_files),
                "modified_at": datetime.fromtimestamp(mtime, timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                "_mtime": mtime,
            }
        )
    items.sort(key=lambda x: x["_mtime"], reverse=True)
    for item in items:
        item.pop("_mtime", None)
    return items


@app.get("/api/captures")
async def list_captures() -> dict[str, Any]:
    """列出可供离线重建的原始抓取缓存任务。"""
    captures = await asyncio.to_thread(_scan_captures_sync, config.RAW_CAPTURES_DIR)
    return {"captures": captures}


@app.post("/api/open-outputs")
async def open_outputs_folder() -> dict[str, Any]:
    """在系统文件资源管理器中打开 outputs/ 目录。"""
    directory = config.OUTPUTS_DIR.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    try:
        if sys.platform == "win32":
            os.startfile(str(directory))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(directory)])
        else:
            subprocess.Popen(["xdg-open", str(directory)])
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"打开目录失败：{exc}") from exc
    return {"ok": True, "path": str(directory)}


def _safe_output_path(filename: str) -> Path:
    """严格校验文件名，阻止路径穿越。"""
    if not filename:
        raise HTTPException(status_code=400, detail="非法文件名")
    if "/" in filename or "\\" in filename or "\x00" in filename:
        raise HTTPException(status_code=400, detail="非法文件名")
    if filename in (".", "..") or filename.startswith("."):
        raise HTTPException(status_code=400, detail="非法文件名")

    outputs = config.OUTPUTS_DIR.resolve()
    candidate = (outputs / filename).resolve()
    try:
        candidate.relative_to(outputs)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="路径穿越已被拒绝") from exc
    if not candidate.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return candidate


@app.get("/api/files/{filename:path}")
async def get_file(filename: str, download: bool = Query(False)) -> FileResponse:
    """读取或下载 outputs/ 目录下的导出文件。"""
    path = _safe_output_path(filename)
    media_type = "application/json" if path.suffix == ".json" else "text/markdown"
    headers = {}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="{quote(path.name)}"'
    return FileResponse(path, media_type=media_type, headers=headers)


@app.delete("/api/files/{filename:path}")
async def delete_file(filename: str, pair: bool = Query(False)) -> dict[str, Any]:
    """安全删除 outputs/ 下的导出文件；``pair=true`` 时同时删除同主干的 .json 和 .md。"""
    target = _safe_output_path(filename)
    deleted: list[str] = []
    targets = [target]
    if pair and target.suffix in (".json", ".md"):
        sibling_ext = ".md" if target.suffix == ".json" else ".json"
        sibling = target.with_suffix(sibling_ext)
        if sibling.is_file():
            targets.append(sibling)
    for path in targets:
        try:
            path.unlink()
            deleted.append(path.name)
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"删除失败：{exc}") from exc
    return {"deleted": deleted}


@app.get("/api/preview/{filename:path}")
async def preview_file(filename: str) -> JSONResponse:
    """返回 JSON 导出文件的内容，供前端预览回复树。"""
    path = _safe_output_path(filename)
    if path.suffix != ".json":
        raise HTTPException(status_code=400, detail="仅支持预览 JSON 文件")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="文件解析失败") from exc
    return JSONResponse(data)


# ---------------------------------------------------------------------------
# 静态资源
# ---------------------------------------------------------------------------

config.ensure_dirs()

if config.STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(config.STATIC_DIR)), name="static")


@app.get("/")
async def index() -> FileResponse:
    path = config.STATIC_DIR / "index.html"
    if not path.exists():
        raise HTTPException(status_code=404, detail="前端文件缺失")
    return FileResponse(path, media_type="text/html")


def _done_event(task: Task) -> dict[str, Any]:
    """构造「任务已结束」事件（供 SSE 补发）。"""
    return {
        "type": "done",
        "status": task.state.status,
        "output_json": task.output_json,
        "output_md": task.output_md,
        "stop_reason": task.state.stop_reason,
        "engine_used": task.state.engine_used,
        "captured_count": task.state.captured_count,
        "requests_made": task.state.requests_made,
        "meta": task.result.meta.model_dump() if task.result else None,
        "error": task.state.error,
        "message": task.state.message,
    }


def _sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
