"""限速与节流：429 倒计时等待、随机节流与状态汇报。"""

from __future__ import annotations

import asyncio
import random
import time
from typing import Awaitable, Callable

from . import config

__all__ = ["RateLimiter", "RateLimitState"]

#: 等待进度回调签名：``(remaining_seconds, reset_at)``
WaitCallback = Callable[[float, float], Awaitable[None]]


class RateLimitState:
    """限速器当前状态。"""

    def __init__(self) -> None:
        self.limited: bool = False
        self.reset_at: float = 0.0
        self.remaining: float = 0.0
        self.hits: int = 0
        self.total_waited: float = 0.0
        self.quota_remaining: int | None = None
        self.quota_limit: int | None = None

    def snapshot(self) -> dict:
        return {
            "limited": self.limited,
            "reset_at": self.reset_at,
            "remaining": round(self.remaining, 1),
            "hits": self.hits,
            "total_waited": round(self.total_waited, 1),
            "quota_remaining": self.quota_remaining,
            "quota_limit": self.quota_limit,
        }


class RateLimiter:
    """基于 ``x-rate-limit-reset`` 响应头的限速器。

    * :meth:`handle_response` 观察响应头，发现 429 时进入倒计时等待。
    * :meth:`throttle` 提供随机节流（真人节奏）。
    * 等待过程中通过回调把剩余秒数实时推送给 SSE。
    """

    def __init__(
        self,
        *,
        max_wait_sec: float = config.MAX_RATE_LIMIT_WAIT_SEC,
        on_wait: WaitCallback | None = None,
        on_log=None,
        wait_range: tuple[float, float] = config.SCROLL_WAIT_RANGE,
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        self.max_wait_sec = max_wait_sec
        self.on_wait = on_wait
        self.on_log = on_log
        self.wait_range = wait_range
        self.cancel_event = cancel_event
        self._lock = asyncio.Lock()
        self.state = RateLimitState()

    # ------------------------------------------------------------------
    def _log(self, message: str) -> None:
        if self.on_log:
            self.on_log(message)

    def observe_headers(self, headers: dict[str, str] | None) -> None:
        """从正常响应头中记录 ``x-rate-limit-remaining`` / ``x-rate-limit-limit``，用于自适应控速。"""
        if not headers:
            return
        for key, value in headers.items():
            lowered = key.lower()
            if lowered == "x-rate-limit-remaining":
                try:
                    self.state.quota_remaining = int(float(value))
                except (TypeError, ValueError):
                    pass
            elif lowered == "x-rate-limit-limit":
                try:
                    self.state.quota_limit = int(float(value))
                except (TypeError, ValueError):
                    pass

    def reset_at_from_headers(self, headers: dict[str, str] | None) -> float:
        """从响应头解析 ``x-rate-limit-reset``（Unix 秒级时间戳）。"""
        if not headers:
            return 0.0
        for key, value in headers.items():
            if key.lower() == "x-rate-limit-reset":
                try:
                    return float(value)
                except (TypeError, ValueError):
                    return 0.0
        return 0.0

    def compute_wait(self, reset_at: float) -> float:
        """根据重置时间点计算需要等待的秒数。"""
        if reset_at <= 0:
            # 没有 reset 头时退化为固定 60 秒
            return 60.0
        return max(0.0, reset_at - time.time())

    def is_wait_acceptable(self, wait_seconds: float) -> bool:
        """等待时间是否在可接受范围内。"""
        return 0 < wait_seconds <= self.max_wait_sec

    # ------------------------------------------------------------------
    def _is_cancelled(self) -> bool:
        return bool(self.cancel_event is not None and self.cancel_event.is_set())

    async def handle_response(self, status: int, headers: dict[str, str] | None = None) -> bool:
        """处理一个响应。

        返回 ``True`` 表示可以继续抓取，``False`` 表示应当停止抓取
        （例如 429 等待时间超过可接受上限或任务已取消）。
        """
        if status != 429:
            return True
        if self._is_cancelled():
            return False

        async with self._lock:
            if self._is_cancelled():
                return False

            self.state.hits += 1
            reset_at = self.reset_at_from_headers(headers)
            wait_seconds = self.compute_wait(reset_at)
            if wait_seconds <= 0:
                return True

            self.state.limited = True
            self.state.reset_at = reset_at or (time.time() + wait_seconds)
            self.state.remaining = wait_seconds

            if not self.is_wait_acceptable(wait_seconds):
                self.state.limited = False
                self._log(
                    f"检测到 429 限流，需等待 {wait_seconds:.0f}s，超过上限 "
                    f"{self.max_wait_sec:.0f}s，将停止抓取。"
                )
                return False

            self._log(f"检测到 429 限流，倒计时等待 {wait_seconds:.0f}s …")
            await self.wait_for_reset(self.state.reset_at)
            return not self._is_cancelled()

    async def wait_for_reset(self, reset_at: float) -> float:
        """等待到指定时间点，并实时汇报剩余秒数（可被 cancel_event 即时打断）。"""
        deadline = reset_at if reset_at > 0 else time.time() + 60
        start = time.monotonic()
        last_report = 0.0
        cancelled = False
        while True:
            if self._is_cancelled():
                cancelled = True
                break
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            self.state.remaining = remaining
            now = time.monotonic()
            if self.on_wait and (now - last_report >= config.RATE_LIMIT_TICK_SEC or last_report == 0.0):
                last_report = now
                try:
                    await self.on_wait(remaining, deadline)
                except Exception:  # noqa: BLE001 - 汇报失败不影响主流程
                    pass
            await asyncio.sleep(min(0.25, remaining))
        waited = max(0.0, time.monotonic() - start)
        self.state.limited = False
        self.state.remaining = 0.0
        self.state.total_waited += waited
        if cancelled:
            self._log("收到停止信号，中断限流等待。")
        else:
            self._log("限流等待结束，恢复抓取。")
        return waited

    async def throttle(self, extra: float = 0.0) -> float:
        """随机节流等待（模拟真人阅读节奏）。"""
        delay = self.next_delay(extra)
        await asyncio.sleep(delay)
        return delay

    def next_delay(self, extra: float = 0.0) -> float:
        """计算下一次节流等待的秒数（剩余配额偏低时自动退避降速）。"""
        low, high = self.wait_range
        if (
            self.state.quota_remaining is not None
            and self.state.quota_remaining <= config.RATE_LIMIT_LOW_REMAINING_THRESHOLD
        ):
            backoff_low, backoff_high = config.RATE_LIMIT_BACKOFF_WAIT_RANGE
            low = max(low, backoff_low)
            high = max(high, backoff_high)
        return random.uniform(low, high) + extra

    async def random_delay(self, low: float = 0.2, high: float = 0.8) -> None:
        """短随机延迟。"""
        await asyncio.sleep(random.uniform(low, high))

    def snapshot(self) -> dict:
        return self.state.snapshot()
