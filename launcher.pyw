"""X Reply Scraper 桌面快捷启动器（无需命令行）。

双击 ``启动 X Reply Scraper.vbs``（或 ``launcher.pyw``）即可：
1. 自动探测已安装依赖（fastapi / uvicorn / playwright）的 Python 解释器；
2. 静默拉起本地后端服务（无黑色命令行窗口），若服务已在运行则直接复用；
3. 自动用系统默认浏览器打开 Web UI；
4. 提供小巧的桌面控制面板：打开界面、打开导出目录、配置代理、创建桌面快捷方式、查看日志与优雅退出。
"""

from __future__ import annotations

import json
import os
import queue
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DATA_DIR = ROOT / "data"
OUTPUTS_DIR = ROOT / "outputs"
SETTINGS_FILE = DATA_DIR / "launcher_settings.json"
ICON_FILE = ROOT / "static" / "app.ico"
VBS_FILE = ROOT / "启动 X Reply Scraper.vbs"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def load_settings() -> dict:
    try:
        if SETTINGS_FILE.is_file():
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (OSError, ValueError):
        pass
    return {}


def save_settings(data: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _is_xrs_healthy(host: str, port: int, timeout: float = 0.8) -> bool:
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/api/health", timeout=timeout) as resp:
            if resp.status == 200:
                text = resp.read().decode("utf-8", errors="ignore")
                return '"ok":true' in text.replace(" ", "")
    except Exception:  # noqa: BLE001
        return False
    return False


def _open_browser_url(url: str) -> None:
    """在系统默认浏览器中打开 URL（Windows 上优先使用 os.startfile，更稳定且自动置前）。"""
    try:
        if sys.platform == "win32":
            os.startfile(url)  # type: ignore[attr-defined]
            return
    except Exception:  # noqa: BLE001
        pass
    webbrowser.open(url)


def _find_running_xrs_port(host: str, preferred: int, span: int = 20) -> int | None:
    """扫描 preferred..preferred+span-1，查找已在运行的 X Reply Scraper 实例端口。"""
    for port in range(preferred, preferred + span):
        if _is_xrs_healthy(host, port, timeout=0.35):
            return port
    return None


def _find_free_port(host: str, preferred: int, span: int = 20) -> int:
    for port in range(preferred, preferred + span):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((host, port))
                return port
            except OSError:
                continue
    return preferred


def _probe_python(exe: Path) -> bool:
    """检查给定 python 可执行文件是否安装了核心依赖。"""
    if not exe.is_file():
        return False
    try:
        proc = subprocess.run(
            [str(exe), "-c", "import fastapi, uvicorn, playwright, pydantic"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=6,
            creationflags=CREATE_NO_WINDOW,
        )
        return proc.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def find_runtime_python() -> str:
    """优先使用当前解释器对应的控制台 python.exe；否则探测本机可用的 Python 环境。"""
    candidates: list[Path] = []

    # 1. 项目内虚拟环境
    for venv_name in (".venv", "venv", "env"):
        candidates.append(ROOT / venv_name / "Scripts" / "python.exe")
        candidates.append(ROOT / venv_name / "bin" / "python")

    # 2. 当前解释器（pythonw.exe -> 同目录 python.exe，便于捕获子进程输出日志）
    current = Path(sys.executable)
    if current.name.lower() == "pythonw.exe":
        sibling = current.with_name("python.exe")
        if sibling.is_file():
            candidates.append(sibling)
    candidates.append(current)

    # 3. 常见 Windows Python 安装目录
    if sys.platform == "win32":
        pf = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
        local = Path(os.environ.get("LOCALAPPDATA", ""))
        for ver in ("310", "311", "312", "313", "314"):
            candidates.append(pf / f"Python{ver}" / "python.exe")
            if str(local):
                candidates.append(local / "Programs" / "Python" / f"Python{ver}" / "python.exe")

    seen: set[str] = set()
    for cand in candidates:
        key = str(cand).lower()
        if key in seen:
            continue
        seen.add(key)
        if _probe_python(cand):
            return str(cand)

    return sys.executable


def create_desktop_shortcut(target_dir: Path | None = None) -> Path:
    """在 Windows 桌面创建带自定义图标的快捷方式（.lnk）。"""
    if sys.platform != "win32":
        raise RuntimeError("桌面快捷方式仅支持 Windows。")
    desktop = target_dir or (Path.home() / "Desktop")
    if not desktop.is_dir():
        # 兼容 OneDrive 重定向桌面
        onedrive_desktop = Path(os.environ.get("OneDrive", "")) / "Desktop"
        if onedrive_desktop.is_dir():
            desktop = onedrive_desktop
        else:
            desktop.mkdir(parents=True, exist_ok=True)

    lnk_path = desktop / "X Reply Scraper.lnk"
    vbs_target = str(VBS_FILE)
    work_dir = str(ROOT)
    icon_loc = str(ICON_FILE) if ICON_FILE.is_file() else ""

    def _vbs_esc(val: str) -> str:
        return val.replace('"', '""')

    lines = [
        'Set ws = CreateObject("WScript.Shell")',
        f'Set sc = ws.CreateShortcut("{_vbs_esc(str(lnk_path))}")',
        'sc.TargetPath = "wscript.exe"',
        f'sc.Arguments = """{_vbs_esc(vbs_target)}"""',
        f'sc.WorkingDirectory = "{_vbs_esc(work_dir)}"',
        'sc.Description = "X Reply Scraper"',
    ]
    if icon_loc:
        lines.append(f'sc.IconLocation = "{_vbs_esc(icon_loc)},0"')
    lines.append("sc.Save")

    import tempfile

    tmp_vbs = Path(tempfile.gettempdir()) / f"xrs_mklnk_{os.getpid()}.vbs"
    try:
        # UTF-16 LE with BOM：Windows cscript 原生支持任意 Unicode / 中文路径，执行仅需 ~50ms
        tmp_vbs.write_bytes(("\r\n".join(lines) + "\r\n").encode("utf-16"))
        result = subprocess.run(
            ["cscript.exe", "//Nologo", str(tmp_vbs)],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        if result.returncode != 0 or not lnk_path.is_file():
            raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "创建快捷方式失败")
    finally:
        try:
            tmp_vbs.unlink(missing_ok=True)
        except OSError:
            pass
    return lnk_path


# ---------------------------------------------------------------------------
# 桌面控制面板 GUI
# ---------------------------------------------------------------------------

def _enable_dpi_awareness() -> None:
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:  # noqa: BLE001
            pass


def run_gui() -> int:
    _enable_dpi_awareness()
    import tkinter as tk
    from tkinter import messagebox, scrolledtext

    settings = load_settings()
    host = DEFAULT_HOST
    preferred_port = int(settings.get("port") or DEFAULT_PORT)
    saved_proxy = str(settings.get("proxy") or os.environ.get("XRS_PROXY") or "").strip()

    # 若已有实例正在运行（无论在默认端口还是顺延端口），直接打开浏览器并退出，避免重复开启多实例
    running_port = _find_running_xrs_port(host, preferred_port)
    if running_port is not None:
        _open_browser_url(f"http://{host}:{running_port}")
        return 0

    port = _find_free_port(host, preferred_port)
    base_url = f"http://{host}:{port}"
    reused_existing = False

    root = tk.Tk()
    root.title("X Reply Scraper 启动器")
    root.configure(bg="#F5F7FA")
    root.resizable(False, False)

    if ICON_FILE.is_file():
        try:
            root.iconbitmap(str(ICON_FILE))
        except Exception:  # noqa: BLE001
            pass

    # 居中窗口
    win_w, win_h_compact = 460, 325
    win_h_expanded = 510
    sw = root.winfo_screenwidth()
    sh = root.winfo_screenheight()
    root.geometry(f"{win_w}x{win_h_compact}+{(sw - win_w) // 2}+{(sh - win_h_compact) // 2}")

    # 颜色与字体
    BG = "#F5F7FA"
    CARD = "#FFFFFF"
    BORDER = "#E2E8F0"
    INK = "#0F172A"
    MUTED = "#64748B"
    ACCENT = "#1D9BF0"
    ACCENT_HOVER = "#1484D1"
    OK = "#16A34A"
    WARN = "#D97706"
    ERR = "#DC2626"
    FONT_UI = ("Microsoft YaHei UI", 9)
    FONT_BOLD = ("Microsoft YaHei UI", 10, "bold")
    FONT_TITLE = ("Microsoft YaHei UI", 13, "bold")
    FONT_MONO = ("Consolas", 9)

    state: dict = {
        "proc": None,
        "running": reused_existing,
        "reused": reused_existing,
        "port": port,
        "url": base_url,
        "logs_visible": False,
        "python_exe": "",
    }
    log_queue: queue.Queue[str] = queue.Queue()

    # --- 顶部标题与状态卡片 ---
    outer = tk.Frame(root, bg=BG, padx=18, pady=16)
    outer.pack(fill="both", expand=True)

    header = tk.Frame(outer, bg=BG)
    header.pack(fill="x", pady=(0, 12))

    tk.Label(header, text="X Reply Scraper", font=FONT_TITLE, fg=INK, bg=BG).pack(side="left")

    status_pill = tk.Frame(header, bg="#E0F2FE", padx=10, pady=3)
    status_pill.pack(side="right")
    status_dot = tk.Label(status_pill, text="●", font=("Segoe UI", 9), fg=WARN, bg="#E0F2FE")
    status_dot.pack(side="left", padx=(0, 4))
    status_text = tk.Label(status_pill, text="正在启动…", font=("Microsoft YaHei UI", 8, "bold"), fg=INK, bg="#E0F2FE")
    status_text.pack(side="left")

    # 信息卡片
    card = tk.Frame(outer, bg=CARD, highlightbackground=BORDER, highlightthickness=1, padx=14, pady=12)
    card.pack(fill="x", pady=(0, 12))

    url_var = tk.StringVar(value=base_url)
    info_var = tk.StringVar(value="正在检测 Python 运行环境与浏览器内核…")

    row1 = tk.Frame(card, bg=CARD)
    row1.pack(fill="x", pady=(0, 6))
    tk.Label(row1, text="本地地址", font=FONT_UI, fg=MUTED, bg=CARD, width=9, anchor="w").pack(side="left")
    url_lbl = tk.Label(row1, textvariable=url_var, font=("Consolas", 10, "bold"), fg=ACCENT, bg=CARD, cursor="hand2")
    url_lbl.pack(side="left")
    url_lbl.bind("<Button-1>", lambda _e: _open_browser_url(state["url"]))

    row2 = tk.Frame(card, bg=CARD)
    row2.pack(fill="x", pady=(0, 10))
    tk.Label(row2, text="运行状态", font=FONT_UI, fg=MUTED, bg=CARD, width=9, anchor="w").pack(side="left")
    tk.Label(row2, textvariable=info_var, font=FONT_UI, fg=INK, bg=CARD, anchor="w", wraplength=310, justify="left").pack(side="left", fill="x", expand=True)

    # 代理快捷配置行
    row3 = tk.Frame(card, bg=CARD)
    row3.pack(fill="x")
    tk.Label(row3, text="可选代理", font=FONT_UI, fg=MUTED, bg=CARD, width=9, anchor="w").pack(side="left")
    proxy_var = tk.StringVar(value=saved_proxy)
    proxy_entry = tk.Entry(
        row3,
        textvariable=proxy_var,
        font=FONT_MONO,
        fg=INK,
        bg="#F8FAFC",
        relief="solid",
        bd=1,
    )
    proxy_entry.pack(side="left", fill="x", expand=True, padx=(0, 6), ipady=3)

    def _on_save_proxy() -> None:
        val = proxy_var.get().strip()
        cfg = load_settings()
        cfg["proxy"] = val
        cfg["port"] = state["port"]
        save_settings(cfg)
        append_log(f"已保存代理配置：{val or '（清空，沿用系统代理）'}")
        if not state["reused"]:
            restart_server()
        else:
            info_var.set("代理已保存；下次由启动器拉起服务时生效。")

    save_proxy_btn = tk.Button(
        row3,
        text="应用",
        font=("Microsoft YaHei UI", 8),
        fg=INK,
        bg="#F1F5F9",
        activebackground="#E2E8F0",
        relief="flat",
        padx=10,
        pady=3,
        cursor="hand2",
        command=_on_save_proxy,
    )
    save_proxy_btn.pack(side="right")

    tk.Label(
        card,
        text="留空则自动沿用系统代理；例如 http://127.0.0.1:7890",
        font=("Microsoft YaHei UI", 8),
        fg=MUTED,
        bg=CARD,
        anchor="w",
    ).pack(fill="x", pady=(4, 0), padx=(74, 0))

    # --- 主按钮区 ---
    open_btn = tk.Button(
        outer,
        text="在浏览器中打开 X Reply Scraper",
        font=FONT_BOLD,
        fg="#FFFFFF",
        bg=ACCENT,
        activebackground=ACCENT_HOVER,
        activeforeground="#FFFFFF",
        relief="flat",
        pady=9,
        cursor="hand2",
        command=lambda: _open_browser_url(state["url"]),
    )
    open_btn.pack(fill="x", pady=(0, 10))

    btn_row = tk.Frame(outer, bg=BG)
    btn_row.pack(fill="x", pady=(0, 8))

    def _mk_secondary_btn(parent, text, cmd):
        b = tk.Button(
            parent,
            text=text,
            font=("Microsoft YaHei UI", 8),
            fg=INK,
            bg=CARD,
            activebackground="#F1F5F9",
            relief="flat",
            highlightbackground=BORDER,
            highlightthickness=1,
            padx=8,
            pady=5,
            cursor="hand2",
            command=cmd,
        )
        return b

    def _open_outputs() -> None:
        OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(str(OUTPUTS_DIR))  # type: ignore[attr-defined]
        else:
            webbrowser.open(OUTPUTS_DIR.as_uri())

    def _make_shortcut() -> None:
        try:
            lnk = create_desktop_shortcut()
            append_log(f"已创建桌面快捷方式：{lnk}")
            messagebox.showinfo("快捷方式已创建", f"已在桌面创建快捷方式：\n{lnk}\n\n以后双击桌面图标即可直接启动！")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("创建失败", str(exc))

    def _toggle_logs() -> None:
        state["logs_visible"] = not state["logs_visible"]
        if state["logs_visible"]:
            log_frame.pack(fill="both", expand=True, pady=(6, 0))
            log_toggle_btn.configure(text="收起日志")
            root.geometry(f"{win_w}x{win_h_expanded}")
        else:
            log_frame.pack_forget()
            log_toggle_btn.configure(text="服务日志")
            root.geometry(f"{win_w}x{win_h_compact}")

    _mk_secondary_btn(btn_row, "打开导出目录", _open_outputs).pack(side="left", expand=True, fill="x", padx=(0, 5))
    _mk_secondary_btn(btn_row, "创建桌面快捷方式", _make_shortcut).pack(side="left", expand=True, fill="x", padx=(0, 5))
    log_toggle_btn = _mk_secondary_btn(btn_row, "服务日志", _toggle_logs)
    log_toggle_btn.pack(side="left", expand=True, fill="x", padx=(0, 5))

    def _stop_and_exit() -> None:
        stop_server()
        root.destroy()

    quit_btn = tk.Button(
        btn_row,
        text="退出",
        font=("Microsoft YaHei UI", 8),
        fg=ERR,
        bg="#FEF2F2",
        activebackground="#FEE2E2",
        relief="flat",
        highlightbackground="#FECACA",
        highlightthickness=1,
        padx=10,
        pady=5,
        cursor="hand2",
        command=_stop_and_exit,
    )
    quit_btn.pack(side="right")

    # 可折叠日志区
    log_frame = tk.Frame(outer, bg=BG)
    log_widget = scrolledtext.ScrolledText(
        log_frame,
        height=9,
        font=FONT_MONO,
        bg="#0F172A",
        fg="#E2E8F0",
        relief="flat",
        padx=8,
        pady=6,
        state="disabled",
    )
    log_widget.pack(fill="both", expand=True)

    def append_log(line: str) -> None:
        log_queue.put(line)

    def flush_logs() -> None:
        items: list[str] = []
        while True:
            try:
                items.append(log_queue.get_nowait())
            except queue.Empty:
                break
        if items:
            log_widget.configure(state="normal")
            for line in items:
                log_widget.insert("end", line.rstrip("\r\n") + "\n")
            log_widget.see("end")
            log_widget.configure(state="disabled")

        # 若用户在浏览器网页中点击「关闭服务」，后端正常退出（代码 0）时同步自动关闭启动器窗口
        proc = state.get("proc")
        if proc is not None and state.get("running") and proc.poll() is not None:
            code = proc.returncode
            state["proc"] = None
            state["running"] = False
            if code == 0 and not state.get("restarting"):
                root.destroy()
                return
            if not state.get("restarting"):
                set_status("已停止", WARN, "#FEF3C7", f"后台服务已退出（代码 {code}）。")

        root.after(200, flush_logs)

    def set_status(label: str, color: str, pill_bg: str, detail: str) -> None:
        status_dot.configure(fg=color, bg=pill_bg)
        status_text.configure(text=label, bg=pill_bg)
        status_pill.configure(bg=pill_bg)
        info_var.set(detail)

    def stop_server() -> None:
        proc = state.get("proc")
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        state["proc"] = None

    def start_server(auto_open: bool = True) -> None:
        def _worker() -> None:
            if _is_xrs_healthy(host, state["port"]):
                state["running"] = True
                state["reused"] = True
                root.after(
                    0,
                    lambda: set_status(
                        "运行中（已复用）",
                        OK,
                        "#DCFCE7",
                        "检测到服务已在后台运行，已直接打开网页界面。",
                    ),
                )
                if auto_open:
                    root.after(0, lambda: _open_browser_url(state["url"]))
                return

            py_exe = state["python_exe"] or find_runtime_python()
            state["python_exe"] = py_exe
            append_log(f"使用解释器：{py_exe}")

            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUNBUFFERED"] = "1"
            proxy_val = proxy_var.get().strip()
            if proxy_val:
                env["XRS_PROXY"] = proxy_val
            else:
                env.pop("XRS_PROXY", None)

            cmd = [py_exe, str(ROOT / "run.py"), "--host", host, "--port", str(state["port"])]
            append_log("启动命令：" + " ".join(cmd))

            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(ROOT),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=CREATE_NO_WINDOW,
                )
            except Exception as exc:  # noqa: BLE001
                append_log(f"启动失败：{exc}")
                root.after(0, lambda e=exc: set_status("启动失败", ERR, "#FEE2E2", f"无法启动服务：{e}"))
                return

            state["proc"] = proc
            state["reused"] = False
            state["restarting"] = False

            def _pump_output() -> None:
                assert proc.stdout is not None
                for line in proc.stdout:
                    append_log(line)

            threading.Thread(target=_pump_output, daemon=True).start()

            deadline = time.monotonic() + 25.0
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    code = proc.returncode
                    root.after(
                        0,
                        lambda c=code: set_status(
                            "启动失败",
                            ERR,
                            "#FEE2E2",
                            f"后端进程异常退出（代码 {c}），请点击「服务日志」查看原因。",
                        ),
                    )
                    return
                if _is_xrs_healthy(host, state["port"], timeout=0.6):
                    state["running"] = True
                    root.after(
                        0,
                        lambda: set_status(
                            "运行中",
                            OK,
                            "#DCFCE7",
                            "服务已就绪；可在网页右上角点「关闭服务」或直接关闭本窗口退出。",
                        ),
                    )
                    if auto_open:
                        root.after(0, lambda: _open_browser_url(state["url"]))
                    return
                time.sleep(0.25)

            root.after(
                0,
                lambda: set_status(
                    "启动超时",
                    WARN,
                    "#FEF3C7",
                    "服务启动耗时较长，请查看「服务日志」或稍后点击打开。",
                ),
            )

        threading.Thread(target=_worker, daemon=True).start()

    def restart_server() -> None:
        state["restarting"] = True
        set_status("正在重启…", WARN, "#FEF3C7", "正在应用配置并重启本地服务……")
        stop_server()
        start_server(auto_open=False)

    root.protocol("WM_DELETE_WINDOW", _stop_and_exit)
    root.after(100, flush_logs)
    start_server(auto_open=True)
    root.mainloop()
    stop_server()
    return 0


def main() -> int:
    if "--create-shortcut" in sys.argv:
        lnk = create_desktop_shortcut()
        print(f"Created shortcut: {lnk}")
        return 0
    return run_gui()


if __name__ == "__main__":
    raise SystemExit(main())
