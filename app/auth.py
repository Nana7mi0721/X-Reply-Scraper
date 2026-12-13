"""登录态管理：持久化 Profile 登录窗口与可选 CDP 浏览器接管。"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import config
from .pw_runtime import run_in_playwright_loop
from .win_focus import focus_newest_browser_window, is_supported as focus_supported

__all__ = ["AuthManager", "AuthError", "LoginTimeoutError"]

#: 隐藏 Playwright 自动化特征
STEALTH_INIT_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
Object.defineProperty(navigator, 'languages', { get: () => ['zh-CN', 'zh', 'en'] });
window.chrome = window.chrome || { runtime: {} };
"""


class AuthError(RuntimeError):
    """登录态相关错误。"""


class LoginTimeoutError(AuthError):
    """等待登录超时。"""


class AuthManager:
    """负责本地 Profile 登录态与 CDP 接管。"""

    def __init__(self, profile_dir: Path | str | None = None) -> None:
        self.profile_dir = Path(profile_dir or config.BROWSER_PROFILE_DIR)
        self.marker_path = self.profile_dir / config.LOGIN_STATE_MARKER.name
        #: 最近一条登录流程日志，供 UI 轮询展示
        self.last_log = ""
        #: 最近一次登录窗口启动失败的原因（成功时为 ``None``）
        self.last_error: str | None = None

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        """返回本地 Profile 的登录状态摘要。"""
        profile_exists = self.profile_dir.exists() and any(self.profile_dir.iterdir())
        logged_in = False
        saved_at: str | None = None
        if self.marker_path.exists():
            try:
                data = json.loads(self.marker_path.read_text(encoding="utf-8"))
                logged_in = bool(data.get("logged_in"))
                saved_at = data.get("saved_at")
            except (OSError, ValueError):
                logged_in = False
        choice = config.resolve_browser()
        return {
            "profile_dir": str(self.profile_dir),
            "profile_exists": profile_exists,
            "logged_in": logged_in,
            "saved_at": saved_at,
            "last_log": self.last_log,
            "last_error": self.last_error,
            "proxy": config.proxy_server(),
            "browser": {
                "source": choice.source,
                "message": choice.message,
                "executable_path": choice.executable_path,
                "available": choice.ok,
            },
        }

    def _write_marker(self, logged_in: bool, extra: dict[str, Any] | None = None) -> None:
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "logged_in": logged_in,
            "saved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        if extra:
            payload.update(extra)
        self.marker_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def clear_marker(self) -> None:
        """清除登录标记（不删除 Profile 目录）。"""
        if self.marker_path.exists():
            try:
                self.marker_path.unlink()
            except OSError:
                pass

    # ------------------------------------------------------------------
    # 启动参数
    # ------------------------------------------------------------------
    def _launch_options(
        self, headless: bool, choice: config.BrowserChoice | None = None
    ) -> dict[str, Any]:
        options: dict[str, Any] = {
            "headless": headless,
            "args": list(config.CHROMIUM_ARGS),
        }
        if choice is None:
            choice = config.resolve_browser()
        if choice.executable_path:
            options["executable_path"] = choice.executable_path
        proxy = config.proxy_server()
        if proxy:
            options["proxy"] = {"server": proxy}
        return options

    def _context_options(
        self, headless: bool, choice: config.BrowserChoice | None = None
    ) -> dict[str, Any]:
        options = self._launch_options(headless, choice)
        options["viewport"] = {"width": 1440, "height": 960}
        options["locale"] = "zh-CN"
        options["timezone_id"] = "Asia/Shanghai"
        options["ignore_default_args"] = ["--enable-automation"]
        return options

    @staticmethod
    def _launch_error_message(exc: Exception) -> str:
        """把 Playwright 的启动异常翻译成可操作的中文提示。"""
        text = str(exc)
        lowered = text.lower()
        if "executable doesn't exist" in lowered or "playwright install" in lowered:
            return (
                "浏览器内核缺失：Playwright 自带的 Chromium 未安装。"
                "请执行 `playwright install chromium`，或安装本机 Chrome / Edge，"
                "或设置环境变量 PLAYWRIGHT_CHROMIUM_EXEC 指向浏览器可执行文件。"
            )
        if "processsingleton" in lowered or "already in use" in lowered:
            return (
                "浏览器 Profile 正被占用，请关闭使用同一 Profile 的 Chrome 窗口后重试。"
                f"（{text[:200]}）"
            )
        if isinstance(exc, NotImplementedError):
            return (
                "当前事件循环不支持子进程（Windows 下需 ProactorEventLoop）。"
                "请改用 `python run.py` 启动服务。"
            )
        return f"浏览器启动失败：{text[:300]}"

    # ------------------------------------------------------------------
    # 登录窗口
    # ------------------------------------------------------------------
    async def open_login_window(
        self,
        timeout_sec: float = 300.0,
        on_log: Callable[[str], None] | None = None,
        on_ready: Callable[[Exception | None], Awaitable[None]] | None = None,
        force_relogin: bool = False,
    ) -> dict[str, Any]:
        """打开可见的 Chromium 登录窗口并等待用户完成登录。

        检测到 Cookie 中同时存在 ``auth_token`` 与非空 ``ct0`` 时视为登录成功；
        用户手动关闭窗口同样视为结束（此时按实际登录状态返回）。

        ``on_ready`` 会在浏览器窗口真正起来（或启动失败）后被调用一次，
        便于接口层立刻把真实错误返回给前端，而不是静默失败。
        """
        async def _factory() -> dict[str, Any]:
            return await self._open_login_window_impl(
                timeout_sec, on_log, on_ready, force_relogin=force_relogin
            )

        try:
            result = await run_in_playwright_loop(_factory)
        except AuthError:
            raise
        except Exception as exc:  # noqa: BLE001
            message = self._launch_error_message(exc)
            self.last_error = message
            raise AuthError(message) from exc
        self.last_error = None
        return result

    @staticmethod
    async def _focus_login_window(log, attempts: int = 3) -> bool:
        """把登录窗口切到前台（Windows 上浏览器默认不会抢焦点）。

        失败时只提示用户从任务栏切换，不影响登录流程本身。
        """
        if not focus_supported():
            return False
        focused = False
        for index in range(attempts):
            focused = await asyncio.to_thread(focus_newest_browser_window)
            if focused:
                break
            await asyncio.sleep(0.4 * (index + 1))
        if focused:
            log("登录窗口已切到前台。")
        else:
            log("登录窗口已在后台打开；若看不到，请在任务栏切换到该 Chrome 窗口。")
        return focused

    async def _open_login_window_impl(
        self,
        timeout_sec: float,
        on_log: Callable[[str], None] | None,
        on_ready: Callable[[Exception | None], Awaitable[None]] | None,
        force_relogin: bool = False,
    ) -> dict[str, Any]:
        from playwright.async_api import async_playwright

        def log(message: str) -> None:
            self.last_log = message
            if on_log:
                on_log(message)

        choice = config.resolve_browser()
        if not choice.ok:
            self.last_error = choice.message
            raise AuthError(choice.message)
        log(choice.message)

        self.profile_dir.mkdir(parents=True, exist_ok=True)

        async with async_playwright() as playwright:
            try:
                context = await playwright.chromium.launch_persistent_context(
                    user_data_dir=str(self.profile_dir),
                    **self._context_options(headless=False, choice=choice),
                )
            except Exception as exc:  # noqa: BLE001
                message = self._launch_error_message(exc)
                self.last_error = message
                if on_ready:
                    await on_ready(AuthError(message))
                raise AuthError(message) from exc
            await context.add_init_script(STEALTH_INIT_SCRIPT)

            initial_auth_token = ""
            if force_relogin:
                try:
                    await context.clear_cookies()
                    log("已清除旧登录 Cookie，请重新登录账号……")
                except Exception:  # noqa: BLE001
                    pass
            else:
                try:
                    existing = self._extract_x_cookies(await context.cookies())
                    initial_auth_token = existing.get("auth_token", "")
                except Exception:  # noqa: BLE001
                    initial_auth_token = ""

            page = context.pages[0] if context.pages else await context.new_page()
            log("已打开登录窗口，请手动完成登录……")
            # 浏览器窗口默认不会获得焦点，必须主动切到前台，否则会被其它窗口盖住
            await self._focus_login_window(log)
            if on_ready:
                await on_ready(None)
            try:
                await page.goto(
                    "https://x.com/i/flow/login",
                    wait_until="domcontentloaded",
                    timeout=config.NAVIGATION_TIMEOUT_MS,
                )
            except Exception as exc:  # noqa: BLE001 - 登录页可能跳转失败，不影响流程
                log(f"登录页加载提示: {exc}")
            # 页面加载后窗口才算真正可见，再抢一次焦点
            await self._focus_login_window(log, attempts=2)

            deadline = time.monotonic() + timeout_sec
            logged_in = False
            try:
                while time.monotonic() < deadline:
                    if not context.pages or all(p.is_closed() for p in context.pages):
                        break
                    try:
                        cookies = await context.cookies()
                    except Exception:  # noqa: BLE001
                        cookies = []
                    names = self._extract_x_cookies(cookies)
                    auth_tok = names.get("auth_token")
                    ct0 = names.get("ct0")
                    if auth_tok and ct0:
                        current_url = ""
                        try:
                            current_url = page.url or ""
                        except Exception:  # noqa: BLE001
                            current_url = ""
                        # 如果旧 Cookie 已失效但仍留在 Profile 中，X 会停在 /i/flow/login；
                        # 此时必须等 Cookie 刷新或页面真正离开登录页才判定登录成功。
                        stale_on_login = (
                            bool(initial_auth_token)
                            and auth_tok == initial_auth_token
                            and "/i/flow/login" in current_url
                        )
                        if not stale_on_login:
                            logged_in = True
                            log("检测到登录态（auth_token / ct0）")
                            break
                    try:
                        await page.wait_for_timeout(800)
                    except Exception:  # noqa: BLE001 - 用户可能直接关掉了窗口
                        break
            finally:
                try:
                    await context.close()
                except Exception:  # noqa: BLE001
                    pass

        self._write_marker(logged_in)
        if logged_in:
            log("登录成功，登录态已保存到本地 Profile。")
        else:
            log("未检测到登录态（窗口已关闭或超时）。")
        return {"logged_in": logged_in, **self.status()}

    # ------------------------------------------------------------------
    # 抓取用上下文
    # ------------------------------------------------------------------
    async def launch_context(self, headless: bool = False):
        """启动持久化 Profile 的浏览器上下文（供抓取使用）。"""
        from playwright.async_api import async_playwright

        choice = config.resolve_browser()
        if not choice.ok:
            raise AuthError(choice.message)

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        playwright = await async_playwright().start()
        try:
            context = await playwright.chromium.launch_persistent_context(
                user_data_dir=str(self.profile_dir),
                **self._context_options(headless=headless, choice=choice),
            )
            await context.add_init_script(STEALTH_INIT_SCRIPT)
        except Exception as exc:
            # 启动失败时必须停掉驱动进程，否则会残留孤儿 node 进程
            try:
                await playwright.stop()
            except Exception:  # noqa: BLE001
                pass
            raise AuthError(self._launch_error_message(exc)) from exc
        return playwright, context

    async def connect_cdp(self, cdp_url: str):
        """通过 CDP 接管已有 Chrome，返回 ``(playwright, browser, context)``。"""
        from playwright.async_api import async_playwright

        if not cdp_url:
            raise AuthError("CDP 地址不能为空")
        playwright = await async_playwright().start()
        try:
            browser = await playwright.chromium.connect_over_cdp(cdp_url)
            if not browser.contexts:
                raise AuthError("CDP 浏览器没有可用上下文")
            context = browser.contexts[0]
            await context.add_init_script(STEALTH_INIT_SCRIPT)
        except Exception as exc:  # noqa: BLE001
            try:
                await playwright.stop()
            except Exception:  # noqa: BLE001
                pass
            if isinstance(exc, AuthError):
                raise
            raise AuthError(f"CDP 接管失败: {exc}") from exc
        return playwright, browser, context

    async def test_cdp(self, cdp_url: str) -> dict[str, Any]:
        """测试 CDP 接管连通性与 X.com 登录态（绝不关闭用户的浏览器）。"""

        async def _probe() -> dict[str, Any]:
            playwright, _browser, context = await self.connect_cdp(cdp_url)
            try:
                logged_in = await self.check_login(context)
                pages_count = len(context.pages)
                return {
                    "ok": True,
                    "logged_in": logged_in,
                    "pages_count": pages_count,
                    "message": (
                        f"已连接到 Chrome（{pages_count} 个标签页），检测到 X.com 登录态。"
                        if logged_in
                        else f"已连接到 Chrome（{pages_count} 个标签页），但未检测到 X.com 登录 Cookie，请先在该浏览器登录 x.com。"
                    ),
                }
            finally:
                try:
                    await playwright.stop()
                except Exception:  # noqa: BLE001
                    pass

        return await run_in_playwright_loop(_probe)

    @staticmethod
    def _extract_x_cookies(cookies: list[dict[str, Any]]) -> dict[str, str]:
        """提取属于 x.com / twitter.com 域的有效 Cookie（优先 x.com）。"""
        picked: dict[str, tuple[int, str]] = {}
        for cookie in cookies or []:
            if not isinstance(cookie, dict):
                continue
            name = cookie.get("name")
            value = cookie.get("value")
            if not name or not value:
                continue
            domain = str(cookie.get("domain") or "").lstrip(".").lower()
            if domain:
                if domain == "x.com" or domain.endswith(".x.com"):
                    priority = 2
                elif domain == "twitter.com" or domain.endswith(".twitter.com"):
                    priority = 1
                else:
                    continue
            else:
                # 兼容未携带 domain 的测试 mock Cookie
                priority = 1
            prev = picked.get(name)
            if prev is None or priority >= prev[0]:
                picked[name] = (priority, str(value))
        return {k: v for k, (_, v) in picked.items()}

    async def check_login(self, context) -> bool:
        """检查浏览器上下文中的登录 Cookie。"""
        try:
            cookies = await context.cookies()
        except Exception:  # noqa: BLE001
            return False
        names = self._extract_x_cookies(cookies)
        return bool(names.get("auth_token") and names.get("ct0"))

    async def get_ct0(self, context) -> str:
        """从浏览器上下文 Cookie 中读取 ``ct0``（供 GraphQL CSRF 头兜底）。"""
        try:
            cookies = await context.cookies()
        except Exception:  # noqa: BLE001
            return ""
        return self._extract_x_cookies(cookies).get("ct0", "")

    async def save_state(self, context) -> None:
        """保存 storage state 并更新登录标记。"""
        try:
            state = await context.storage_state()
            state_path = self.profile_dir / "storage_state.json"
            state_path.write_text(
                json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:  # noqa: BLE001
            pass
        self._write_marker(True)
