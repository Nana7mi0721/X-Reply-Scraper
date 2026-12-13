"""启动入口（Windows 友好）。

直接运行即可::

    python run.py

与 ``uvicorn app.main:app`` 的区别：

* Windows 上强制使用 ``ProactorEventLoop``（Playwright 需要 asyncio 子进程支持）；
* 启动前打印浏览器内核、代理、Profile 目录等关键信息，便于排查
  「点了『打开登录窗口』却什么都没发生」这类问题；
* Playwright 相关协程始终运行在专用的 Proactor 线程里（见 ``app/pw_runtime.py``），
  因此 ``--reload`` 模式下也能正常拉起浏览器。

可选参数：``--host``、``--port``、``--reload``。
"""

from __future__ import annotations

import argparse
import asyncio
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MIN_PYTHON = (3, 10)


def _prepare_event_loop() -> None:
    """Windows 上使用 ProactorEventLoop（支持 asyncio 子进程）。"""
    if sys.platform == "win32":
        proactor = getattr(asyncio, "WindowsProactorEventLoopPolicy", None)
        if proactor is not None:
            asyncio.set_event_loop_policy(proactor())


def _is_xrs_running(host: str, port: int, timeout: float = 0.8) -> bool:
    """检查目标端口上是否已经是本工具在运行。"""
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/api/health", timeout=timeout) as resp:
            if resp.status == 200:
                body = resp.read().decode("utf-8", errors="ignore")
                return '"ok":true' in body.replace(" ", "")
    except Exception:  # noqa: BLE001
        return False
    return False


def _pick_free_port(host: str, preferred: int, span: int = 20) -> int:
    """优先使用 ``preferred``，若被其它程序占用则顺延寻找空闲端口。"""
    for port in range(preferred, preferred + span):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((host, port))
                return port
            except OSError:
                continue
    return preferred


def _open_browser_when_ready(host: str, port: int) -> None:
    url = f"http://{host}:{port}"
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        if _is_xrs_running(host, port, timeout=0.5):
            webbrowser.open(url)
            return
        time.sleep(0.25)


def _print_banner(host: str, port: int) -> None:
    from app import config

    choice = config.resolve_browser()
    proxy = config.proxy_server()
    lines = [
        "",
        "  X Reply Scraper",
        "  " + "-" * 46,
        f"  Python        : {sys.version.split()[0]} ({sys.platform})",
        f"  地址          : http://{host}:{port}",
        f"  浏览器内核    : {choice.message}",
        f"  Profile 目录  : {config.BROWSER_PROFILE_DIR}",
        f"  导出目录      : {config.OUTPUTS_DIR}",
        f"  代理          : {proxy or '（未设置）'}",
    ]
    if not choice.ok:
        lines += [
            "",
            "  ⚠ 未找到可用的浏览器内核，登录窗口与抓取都会失败。请先执行：",
            "      playwright install chromium",
            "    或安装本机 Chrome / Edge，或设置环境变量 PLAYWRIGHT_CHROMIUM_EXEC。",
        ]
    if proxy:
        lines += ["  （抓取与登录都将走该代理）"]
    lines.append("")
    print("\n".join(lines), flush=True)


def main() -> int:
    if sys.version_info < MIN_PYTHON:
        print(
            f"需要 Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} 或更高版本，"
            f"当前为 {sys.version.split()[0]}。",
            file=sys.stderr,
        )
        return 1

    parser = argparse.ArgumentParser(description="启动 X Reply Scraper")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--reload", action="store_true", help="开发模式：改动自动重载")
    parser.add_argument("--open", action="store_true", help="服务就绪后自动在浏览器打开界面")
    parser.add_argument(
        "--auto-port", action="store_true", help="端口被占用时自动顺延到空闲端口"
    )
    args = parser.parse_args()

    host = args.host
    port = args.port

    if args.open and _is_xrs_running(host, port):
        print(f"X Reply Scraper 已在 http://{host}:{port} 运行，正在打开浏览器……", flush=True)
        webbrowser.open(f"http://{host}:{port}")
        return 0

    if args.auto_port:
        port = _pick_free_port(host, port)

    _prepare_event_loop()
    _print_banner(host, port)

    if args.open:
        threading.Thread(
            target=_open_browser_when_ready, args=(host, port), daemon=True
        ).start()

    import uvicorn

    if args.reload:
        uvicorn.run(
            "app.main:app",
            host=host,
            port=port,
            reload=True,
            log_level="info",
        )
        return 0

    from app.main import app as fastapi_app

    uv_config = uvicorn.Config(
        fastapi_app,
        host=host,
        port=port,
        log_level="info",
    )
    server = uvicorn.Server(uv_config)

    def _graceful_shutdown() -> None:
        server.should_exit = True

    fastapi_app.state.shutdown_callback = _graceful_shutdown
    server.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
