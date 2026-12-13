"""集中配置：目录路径、节流参数、超时与环境变量读取。"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

# ---------------------------------------------------------------------------
# 目录
# ---------------------------------------------------------------------------

#: 项目根目录（app/ 的上一级）
BASE_DIR = Path(__file__).resolve().parent.parent

APP_DIR = BASE_DIR / "app"
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = BASE_DIR / "data"

#: Playwright 持久化登录态 Profile 目录
BROWSER_PROFILE_DIR = DATA_DIR / "browser_profile"

#: 按任务保存的原始 GraphQL 响应（Checkpoint / 离线重导出）
RAW_CAPTURES_DIR = DATA_DIR / "raw_captures"

#: 最终导出文件（{tweet_id}_{timestamp}.json / .md）
OUTPUTS_DIR = BASE_DIR / "outputs"

#: 标记 Profile 已完成登录，供 /api/auth/status 快速判断
LOGIN_STATE_MARKER = BROWSER_PROFILE_DIR / ".xrs_login_state.json"

#: 代理与启动器配置文件（可视化启动器保存的配置，环境变量 XRS_PROXY 优先级更高）
LAUNCHER_SETTINGS_FILE = DATA_DIR / "launcher_settings.json"

ALL_DIRS = (
    APP_DIR,
    STATIC_DIR,
    DATA_DIR,
    BROWSER_PROFILE_DIR,
    RAW_CAPTURES_DIR,
    OUTPUTS_DIR,
)


def ensure_dirs() -> None:
    """创建所有运行时需要的目录（幂等）。"""
    for directory in ALL_DIRS:
        directory.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# 环境变量
# ---------------------------------------------------------------------------

def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def chromium_executable() -> str | None:
    """返回显式指定的浏览器可执行文件路径（``PLAYWRIGHT_CHROMIUM_EXEC``）。"""
    value = os.environ.get("PLAYWRIGHT_CHROMIUM_EXEC", "").strip()
    return value or None


# ---------------------------------------------------------------------------
# 浏览器内核探测
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BrowserChoice:
    """浏览器内核的选择结果。

    ``executable_path`` 为 ``None`` 表示使用 Playwright 自带的内核；
    ``source == "missing"`` 表示本机找不到任何可用内核。
    """

    executable_path: str | None
    source: str
    message: str

    @property
    def ok(self) -> bool:
        return self.source != "missing"


def _system_browser_candidates() -> list[str]:
    """常见系统浏览器的默认安装路径（按优先级排列）。"""
    if sys.platform == "win32":
        program_files = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        program_files_x86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        local_appdata = os.environ.get("LOCALAPPDATA", "")
        roots = [program_files, program_files_x86]
        if local_appdata:
            roots.append(local_appdata)
        relative = (
            ("Google", "Chrome", "Application", "chrome.exe"),
            ("Microsoft", "Edge", "Application", "msedge.exe"),
            ("BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
        )
        return [
            str(Path(root).joinpath(*parts))
            for root in roots
            for parts in relative
        ]
    if sys.platform == "darwin":
        return [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
    return [
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/microsoft-edge",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/snap/bin/chromium",
    ]


def playwright_browsers_dir() -> Path:
    """Playwright 内核的安装目录（``PLAYWRIGHT_BROWSERS_PATH`` 可覆盖）。"""
    override = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if override:
        return Path(override)
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local) / "ms-playwright"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "ms-playwright"
    return Path.home() / ".cache" / "ms-playwright"


def playwright_bundled_chromium_available() -> bool:
    """是否已经安装了 Playwright 自带的 Chromium（可见窗口需要它）。"""
    directory = playwright_browsers_dir()
    try:
        if not directory.is_dir():
            return False
        for child in directory.iterdir():
            # "chromium-1234" 才是带界面的内核，"chromium_headless_shell-*" 只有无头版
            if child.is_dir() and child.name.startswith("chromium-"):
                return True
    except OSError:
        return False
    return False


def resolve_browser() -> BrowserChoice:
    """选择要使用的浏览器内核。

    优先级：环境变量 ``PLAYWRIGHT_CHROMIUM_EXEC`` > Playwright 自带内核 >
    本机已安装的 Chrome / Edge / Brave。都没有时返回 ``source="missing"``，
    由调用方给出可执行的错误提示。
    """
    override = os.environ.get("PLAYWRIGHT_CHROMIUM_EXEC", "").strip()
    if override:
        if Path(override).exists():
            return BrowserChoice(
                executable_path=override,
                source="env",
                message=f"使用环境变量 PLAYWRIGHT_CHROMIUM_EXEC 指定的浏览器：{override}",
            )
        return BrowserChoice(
            executable_path=None,
            source="missing",
            message=(
                f"环境变量 PLAYWRIGHT_CHROMIUM_EXEC 指向的文件不存在：{override}"
            ),
        )

    if playwright_bundled_chromium_available():
        return BrowserChoice(
            executable_path=None,
            source="playwright",
            message="使用 Playwright 自带的 Chromium 内核",
        )

    for candidate in _system_browser_candidates():
        if Path(candidate).exists():
            return BrowserChoice(
                executable_path=candidate,
                source="system",
                message=(
                    "未检测到 Playwright 自带内核，已自动改用本机浏览器："
                    f"{candidate}"
                ),
            )

    return BrowserChoice(
        executable_path=None,
        source="missing",
        message=(
            "未找到可用的浏览器内核。请执行 `playwright install chromium` 安装内核，"
            "或安装本机 Chrome / Edge，或设置环境变量 PLAYWRIGHT_CHROMIUM_EXEC "
            "指向浏览器可执行文件。"
        ),
    )


def _read_launcher_settings() -> dict:
    """读取启动器保存的本地配置（损坏或不存在时返回空字典）。"""
    import json

    try:
        if LAUNCHER_SETTINGS_FILE.is_file():
            data = json.loads(LAUNCHER_SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (OSError, ValueError):
        pass
    return {}


def proxy_server() -> str | None:
    """可选代理，例如 ``http://127.0.0.1:7890``。

    优先读取环境变量 ``XRS_PROXY``，未设置时读取启动器保存的代理配置。
    """
    value = os.environ.get("XRS_PROXY", "").strip()
    if value:
        return value
    saved = str(_read_launcher_settings().get("proxy") or "").strip()
    return saved or None


# ---------------------------------------------------------------------------
# 抓取默认值
# ---------------------------------------------------------------------------

#: 子楼层递归深度上限（0 = 仅抓主帖直属回复流）
DEFAULT_MAX_DEPTH = 2

#: 最大总条数上限（0 = 不限）
DEFAULT_MAX_TWEETS = 500

#: 默认启用的多排序合并模式
DEFAULT_RANKING_MODES = ("Relevance", "Recency")

#: 全部可用的 rankingMode
ALL_RANKING_MODES = ("Relevance", "Recency", "Likes")

#: 连续无新增推文 / 游标不变化的最大轮数，超过则判定卡死收敛
MAX_STUCK_ROUNDS = 3

#: 智能模式 GraphQL 请求速度预设（秒）
GRAPHQL_WAIT_RANGES: dict[str, tuple[float, float]] = {
    "safe": (1.2, 2.2),
    "balanced": (0.55, 1.15),
    "fast": (0.25, 0.6),
}

#: 响应头 x-rate-limit-remaining 低于该阈值时自动降速，避免触发 429
RATE_LIMIT_LOW_REMAINING_THRESHOLD = 15

#: 剩余配额偏低时的自适应退避节流区间（秒）
RATE_LIMIT_BACKOFF_WAIT_RANGE = (1.8, 3.2)

#: 随机节流滚动等待区间（秒）
SCROLL_WAIT_RANGE = (1.0, 2.0)

#: 每次滚动的视口高度倍数区间
SCROLL_VIEWPORT_RANGE = (0.75, 1.15)

#: 页内 GraphQL fetch 单次超时（毫秒）
GRAPHQL_FETCH_TIMEOUT_MS = 20_000

#: 页面导航超时（毫秒）
NAVIGATION_TIMEOUT_MS = 60_000

#: 遇到 429 时可接受的最长等待时间（秒）；超过则优雅停止
MAX_RATE_LIMIT_WAIT_SEC = 15 * 60

#: 限流倒计时轮询间隔（秒）
RATE_LIMIT_TICK_SEC = 1.0

#: 登录检测：Cookie 中需要的字段
LOGIN_COOKIE_NAMES = ("auth_token", "ct0")

#: X.com 域名集合
X_HOSTS = ("x.com", "twitter.com", "mobile.twitter.com", "www.x.com", "www.twitter.com")

#: Playwright 启动参数（防检测 + 避免后台节流）
CHROMIUM_ARGS = (
    "--disable-blink-features=AutomationControlled",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-features=IsolateOrigins,site-per-process",
    "--no-first-run",
    "--no-default-browser-check",
)

#: 随机 User-Agent 池（降低自动化特征）
USER_AGENTS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
)

#: 服务默认监听地址与端口
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000

#: 调试模式（默认关闭）
DEBUG = _env_flag("XRS_DEBUG", False)
