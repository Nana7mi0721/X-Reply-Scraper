"""登录窗口相关回归测试。

覆盖三类曾经导致「点了『打开登录窗口』却什么都没发生」的问题：

1. Playwright 内核缺失时没有可执行的内核（没有兜底、没有报错）；
2. 启动异常被 ``except Exception: pass`` 静默吞掉；
3. Windows 下事件循环不支持子进程（``NotImplementedError``）。
"""

from __future__ import annotations

import asyncio
import sys
import threading

import pytest

from app import config
from app.auth import AuthError, AuthManager
from app.pw_runtime import call_in_loop, loop_supports_subprocess, run_in_playwright_loop


# ---------------------------------------------------------------------------
# 浏览器内核探测
# ---------------------------------------------------------------------------

def test_resolve_browser_prefers_env_override(monkeypatch, tmp_path):
    exe = tmp_path / "chrome.exe"
    exe.write_text("x", encoding="utf-8")
    monkeypatch.setenv("PLAYWRIGHT_CHROMIUM_EXEC", str(exe))
    choice = config.resolve_browser()
    assert choice.ok is True
    assert choice.source == "env"
    assert choice.executable_path == str(exe)


def test_resolve_browser_reports_missing_env_override(monkeypatch, tmp_path):
    missing = tmp_path / "nope.exe"
    monkeypatch.setenv("PLAYWRIGHT_CHROMIUM_EXEC", str(missing))
    choice = config.resolve_browser()
    assert choice.ok is False
    assert choice.source == "missing"
    assert "不存在" in choice.message


def test_resolve_browser_uses_bundled_chromium(monkeypatch):
    monkeypatch.delenv("PLAYWRIGHT_CHROMIUM_EXEC", raising=False)
    monkeypatch.setattr(config, "playwright_bundled_chromium_available", lambda: True)
    choice = config.resolve_browser()
    assert choice.ok is True
    assert choice.source == "playwright"
    assert choice.executable_path is None


def test_resolve_browser_falls_back_to_system_browser(monkeypatch, tmp_path):
    """没有 Playwright 内核时自动使用本机已安装的 Chrome / Edge。"""
    exe = tmp_path / "msedge.exe"
    exe.write_text("x", encoding="utf-8")
    monkeypatch.delenv("PLAYWRIGHT_CHROMIUM_EXEC", raising=False)
    monkeypatch.setattr(config, "playwright_bundled_chromium_available", lambda: False)
    monkeypatch.setattr(config, "_system_browser_candidates", lambda: [str(exe)])
    choice = config.resolve_browser()
    assert choice.ok is True
    assert choice.source == "system"
    assert choice.executable_path == str(exe)


def test_resolve_browser_reports_missing_everything(monkeypatch):
    monkeypatch.delenv("PLAYWRIGHT_CHROMIUM_EXEC", raising=False)
    monkeypatch.setattr(config, "playwright_bundled_chromium_available", lambda: False)
    monkeypatch.setattr(config, "_system_browser_candidates", lambda: [])
    choice = config.resolve_browser()
    assert choice.ok is False
    assert choice.source == "missing"
    assert "playwright install chromium" in choice.message


def test_playwright_bundled_chromium_detection(monkeypatch, tmp_path):
    """内核目录里只有 headless shell 时不算可用（登录窗口需要可见内核）。"""
    browsers_dir = tmp_path / "ms-playwright"
    browsers_dir.mkdir()
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(browsers_dir))

    (browsers_dir / "chromium_headless_shell-1259").mkdir()
    assert config.playwright_bundled_chromium_available() is False

    (browsers_dir / "chromium-1259").mkdir()
    assert config.playwright_bundled_chromium_available() is True


# ---------------------------------------------------------------------------
# 运行时（Windows 子进程问题）
# ---------------------------------------------------------------------------

def test_run_in_playwright_loop_uses_current_loop_when_supported():
    async def scenario():
        async def factory():
            return threading.current_thread().ident

        return await run_in_playwright_loop(factory)

    assert asyncio.run(scenario()) == threading.current_thread().ident


def test_run_in_playwright_loop_uses_dedicated_thread_when_unsupported(monkeypatch):
    """当前循环不支持子进程时（例如 Windows + uvicorn --reload）改用专用线程。"""
    monkeypatch.setattr("app.pw_runtime.loop_supports_subprocess", lambda _loop=None: False)

    async def scenario():
        async def factory():
            return threading.current_thread().ident

        return await run_in_playwright_loop(factory)

    ident = asyncio.run(scenario())
    assert ident != threading.current_thread().ident


def test_run_in_playwright_loop_propagates_errors():
    async def scenario():
        async def factory():
            raise ValueError("boom")

        return await run_in_playwright_loop(factory)

    with pytest.raises(ValueError):
        asyncio.run(scenario())


def test_call_in_loop_bridges_across_loops():
    """跨线程调用：目标协程必须真的在目标事件循环里执行。"""
    box: dict[str, object] = {}
    ready = threading.Event()

    def worker() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        box["loop"] = loop
        ready.set()
        loop.run_forever()
        loop.close()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    assert ready.wait(timeout=10)
    remote = box["loop"]

    async def scenario():
        async def target():
            return (threading.current_thread().ident, id(asyncio.get_running_loop()))

        return await call_in_loop(remote, target)

    thread_ident, loop_ident = asyncio.run(scenario())
    assert thread_ident != threading.current_thread().ident
    assert loop_ident == id(remote)


def test_loop_supports_subprocess_distinguishes_windows_loops():
    """Windows 上必须能区分 Proactor（支持）与 Selector（不支持）。"""
    if sys.platform != "win32":
        loop = asyncio.new_event_loop()
        try:
            assert loop_supports_subprocess(loop) is True
        finally:
            loop.close()
        return

    selector = asyncio.SelectorEventLoop()
    try:
        assert loop_supports_subprocess(selector) is False
    finally:
        selector.close()

    proactor = asyncio.ProactorEventLoop()
    try:
        assert loop_supports_subprocess(proactor) is True
    finally:
        proactor.close()


# ---------------------------------------------------------------------------
# 登录接口：错误必须可见
# ---------------------------------------------------------------------------

def test_auth_status_exposes_browser_and_last_error():
    manager = AuthManager()
    manager.last_error = "浏览器内核缺失"
    status = manager.status()
    assert status["last_error"] == "浏览器内核缺失"
    assert status["browser"]["available"] is True
    assert status["browser"]["message"]


def test_login_endpoint_reports_startup_failure(client, monkeypatch):
    """登录窗口启动失败时，接口必须返回真实原因，而不是静默成功。"""

    async def fake_open(self, timeout_sec=300.0, on_log=None, on_ready=None):
        raise AuthError("浏览器内核缺失：请执行 playwright install chromium")

    monkeypatch.setattr(AuthManager, "open_login_window", fake_open)
    response = client.post("/api/auth/login")
    assert response.status_code == 500
    detail = response.json()["detail"]
    assert "playwright install chromium" in detail


def test_login_endpoint_reports_missing_browser(client, monkeypatch):
    """本机没有任何浏览器内核时，接口给出可执行的提示。"""
    monkeypatch.setattr(
        config,
        "resolve_browser",
        lambda: config.BrowserChoice(
            executable_path=None,
            source="missing",
            message="未找到可用的浏览器内核。请执行 `playwright install chromium`",
        ),
    )

    async def fake_open(self, timeout_sec=300.0, on_log=None, on_ready=None):
        raise AuthError(config.resolve_browser().message)

    monkeypatch.setattr(AuthManager, "open_login_window", fake_open)
    response = client.post("/api/auth/login")
    assert response.status_code == 500
    assert "playwright install chromium" in response.json()["detail"]


def test_login_endpoint_succeeds_when_window_opens(client, monkeypatch):
    """窗口正常打开时，接口返回 started=True。"""
    calls: list[str] = []

    async def fake_open(self, timeout_sec=300.0, on_log=None, on_ready=None):
        calls.append("opened")
        if on_ready:
            await on_ready(None)
        return {"logged_in": False}

    monkeypatch.setattr(AuthManager, "open_login_window", fake_open)
    response = client.post("/api/auth/login")
    assert response.status_code == 200
    assert response.json()["started"] is True
    assert calls == ["opened"]


def test_login_window_raises_actionable_error_without_browser(monkeypatch):
    """AuthManager 在没有内核时必须抛出可操作的 AuthError。"""
    monkeypatch.setattr(
        config,
        "resolve_browser",
        lambda: config.BrowserChoice(
            executable_path=None,
            source="missing",
            message="未找到可用的浏览器内核。请执行 `playwright install chromium`",
        ),
    )
    manager = AuthManager()
    with pytest.raises(AuthError) as exc:
        asyncio.run(manager.open_login_window(timeout_sec=1))
    assert "playwright install chromium" in str(exc.value)
    assert manager.last_error


def test_launch_context_raises_auth_error_without_browser(monkeypatch):
    monkeypatch.setattr(
        config,
        "resolve_browser",
        lambda: config.BrowserChoice(
            executable_path=None,
            source="missing",
            message="未找到可用的浏览器内核",
        ),
    )
    manager = AuthManager()
    with pytest.raises(AuthError):
        asyncio.run(manager.launch_context(headless=True))


def test_focus_helper_can_enumerate_processes():
    """窗口置前工具：进程树枚举必须可用（找不到窗口时返回 False 而不抛错）。"""
    import os

    from app import win_focus

    if not win_focus.is_supported():
        pytest.skip("仅 Windows 需要窗口置前")
    tree = win_focus._process_tree()
    assert isinstance(tree, dict)
    assert os.getpid() in tree
    pids = win_focus._descendant_browser_pids(os.getpid())
    assert isinstance(pids, list)
    # 没有浏览器窗口时不应抛异常
    assert win_focus.focus_pid(999999) is False


def test_focus_helper_is_noop_on_other_platforms():
    from app import win_focus

    if win_focus.is_supported():
        pytest.skip("Windows 平台跳过")
    assert win_focus.focus_newest_browser_window() is False
    assert win_focus.focus_pid(1) is False


def test_scraper_runs_in_dedicated_thread_when_needed(monkeypatch, tmp_path):
    """抓取器在不支持子进程的循环下也应正常工作（改走专用线程）。"""
    from test_scraper import FakeContext, FakePage, make_config

    from app.scraper import Scraper

    monkeypatch.setattr("app.pw_runtime.loop_supports_subprocess", lambda _loop=None: False)
    monkeypatch.setattr(config, "RAW_CAPTURES_DIR", tmp_path / "raw")

    page = FakePage()

    async def fake_launch(self, headless=False):
        class FakePlaywright:
            async def stop(self):
                return None

        return FakePlaywright(), FakeContext(page)

    monkeypatch.setattr(AuthManager, "launch_context", fake_launch)

    scraper = Scraper(make_config(), "task-threaded")
    outcome = asyncio.run(scraper.run())
    assert outcome.error is None
    assert outcome.captured_count >= 2
