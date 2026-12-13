"""Windows 兼容的 Playwright 运行时。

Playwright 的异步 API 通过 asyncio 子进程拉起 Node 驱动。Windows 上只有
``ProactorEventLoop`` 支持子进程，而 uvicorn 在 ``--reload`` / ``--workers>1``
时会使用 ``SelectorEventLoop``，此时 Playwright 会直接抛出
``NotImplementedError``，表现为「点了按钮却什么都没发生」。

这里把 Playwright 相关协程放进一个独立线程的 ``ProactorEventLoop`` 中执行，
再用 ``run_coroutine_threadsafe`` 与调用方的事件循环通信，
从而不依赖服务端的启动方式。
"""

from __future__ import annotations

import asyncio
import sys
import threading
from typing import Any, Callable, Coroutine, TypeVar

__all__ = [
    "call_in_loop",
    "current_loop",
    "loop_supports_subprocess",
    "run_in_playwright_loop",
]

T = TypeVar("T")

_runtime_lock = threading.Lock()
_runtime_loop: asyncio.AbstractEventLoop | None = None
_runtime_thread: threading.Thread | None = None


def current_loop() -> asyncio.AbstractEventLoop | None:
    """返回当前正在运行的事件循环（没有则返回 ``None``）。"""
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def loop_supports_subprocess(loop: asyncio.AbstractEventLoop | None = None) -> bool:
    """判断该事件循环是否支持 asyncio 子进程。

    Windows 上只有 ``ProactorEventLoop`` 支持 ``create_subprocess_exec``；
    其他平台一律返回 ``True``。
    """
    if loop is None:
        loop = current_loop()
    if loop is None:
        return True
    if sys.platform != "win32":
        return True
    proactor = getattr(asyncio, "ProactorEventLoop", None)
    if proactor is not None and isinstance(loop, proactor):
        return True
    # 某些实现（如 uvloop 的 Windows 变体）没有 _proactor 属性，直接按不支持处理
    return hasattr(loop, "_proactor")


def _run_loop_forever(loop: asyncio.AbstractEventLoop) -> None:
    asyncio.set_event_loop(loop)
    try:
        loop.run_forever()
    finally:
        try:
            loop.close()
        except Exception:  # noqa: BLE001 - 关闭失败无需处理
            pass


def _ensure_runtime_loop() -> asyncio.AbstractEventLoop:
    """获取（或创建）运行 Playwright 的专用事件循环。"""
    global _runtime_loop, _runtime_thread
    with _runtime_lock:
        if _runtime_loop is not None and not _runtime_loop.is_closed():
            return _runtime_loop
        if sys.platform == "win32":
            proactor = getattr(asyncio, "ProactorEventLoop", None)
            loop = proactor() if proactor is not None else asyncio.new_event_loop()
        else:
            loop = asyncio.new_event_loop()
        thread = threading.Thread(
            target=_run_loop_forever,
            args=(loop,),
            name="xrs-playwright",
            daemon=True,
        )
        thread.start()
        _runtime_loop = loop
        _runtime_thread = thread
        return loop


async def _invoke(factory: Callable[[], Coroutine[Any, Any, T]]) -> T:
    return await factory()


async def run_in_playwright_loop(factory: Callable[[], Coroutine[Any, Any, T]]) -> T:
    """在支持子进程的事件循环中执行 Playwright 协程。

    当前事件循环本身就支持子进程时直接就地执行（零额外开销）；
    否则交给专用的 Proactor 线程执行，并把结果回传给调用方。
    """
    loop = current_loop()
    if loop is not None and loop_supports_subprocess(loop):
        return await factory()

    runtime_loop = _ensure_runtime_loop()
    future = asyncio.run_coroutine_threadsafe(_invoke(factory), runtime_loop)
    return await asyncio.wrap_future(future, loop=asyncio.get_running_loop())


async def call_in_loop(
    loop: asyncio.AbstractEventLoop,
    coro_factory: Callable[[], Coroutine[Any, Any, T]],
) -> T:
    """在指定事件循环里执行协程（允许跨线程调用）。

    * 已经在目标循环中 → 直接执行；
    * 否则通过 ``run_coroutine_threadsafe`` 调度过去，并等待其完成。
    """
    running = asyncio.get_running_loop()
    if running is loop:
        return await coro_factory()
    future = asyncio.run_coroutine_threadsafe(coro_factory(), loop)
    return await asyncio.wrap_future(future, loop=running)
