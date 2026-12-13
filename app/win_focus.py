"""Windows 窗口置前工具。

Playwright 拉起的浏览器窗口默认**不会获得焦点**，常常直接开在你的浏览器
后面，于是看起来就像「点了按钮什么都没发生」。

这里在 Windows 上通过 ctypes 找到刚刚启动的浏览器主窗口，并把它切到前台：

* 用 Toolhelp 快照枚举进程树，找出本进程派生的 ``chrome.exe``（浏览器主进程）；
* 用 ``EnumWindows`` 找到该进程可见的顶层窗口；
* 用 ``SwitchToThisWindow`` / ``AttachThreadInput`` / 临时置顶等手段强制抢焦点。

非 Windows 平台全部返回 ``False``（不需要处理）。
"""

from __future__ import annotations

import os
import sys
from ctypes import wintypes

__all__ = ["focus_newest_browser_window", "focus_pid", "is_supported"]

IS_WINDOWS = sys.platform == "win32"

# 进程快照 / 窗口相关常量
TH32CS_SNAPPROCESS = 0x00000002
SW_RESTORE = 9
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_SHOWWINDOW = 0x0040
VK_MENU = 0x12
KEYEVENTF_KEYUP = 0x0002

if IS_WINDOWS:
    import ctypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.SetFocus.argtypes = [wintypes.HWND]
    user32.SetFocus.restype = wintypes.HWND
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.SwitchToThisWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
    user32.SwitchToThisWindow.restype = None
    user32.keybd_event.argtypes = [
        wintypes.BYTE,
        wintypes.BYTE,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(PROCESSENTRY32W),
    ]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(PROCESSENTRY32W),
    ]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL


def is_supported() -> bool:
    """当前平台是否支持窗口置前。"""
    return IS_WINDOWS


def _process_tree() -> dict[int, tuple[int, str]]:
    """返回 ``{pid: (ppid, 进程名)}``。"""
    if not IS_WINDOWS:
        return {}
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == wintypes.HANDLE(-1).value:
        return {}
    tree: dict[int, tuple[int, str]] = {}
    entry = PROCESSENTRY32W()
    entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
    try:
        if kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                tree[int(entry.th32ProcessID)] = (
                    int(entry.th32ParentProcessID),
                    entry.szExeFile,
                )
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snapshot)
    return tree


def _descendant_browser_pids(root_pid: int) -> list[int]:
    """找出 ``root_pid`` 派生出的浏览器主进程 PID 列表。"""
    tree = _process_tree()
    if not tree:
        return []
    children: dict[int, list[int]] = {}
    for pid, (ppid, _name) in tree.items():
        children.setdefault(ppid, []).append(pid)

    found: list[int] = []
    seen = {root_pid}
    queue = [root_pid]
    while queue:
        current = queue.pop(0)
        for child in children.get(current, []):
            if child in seen:
                continue
            seen.add(child)
            queue.append(child)
            name = tree.get(child, (0, ""))[1].lower()
            if name in ("chrome.exe", "msedge.exe", "brave.exe", "chromium.exe"):
                found.append(child)
    return found


def _visible_windows(pid: int) -> list[int]:
    """枚举属于指定进程、且可见的顶层窗口。"""
    if not IS_WINDOWS:
        return []
    handles: list[int] = []

    def callback(hwnd, _lparam):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            handles.append(hwnd)
        return True

    user32.EnumWindows(WNDENUMPROC(callback), 0)
    return handles


def focus_pid(pid: int) -> bool:
    """把指定进程的一个可见顶层窗口切到前台。"""
    if not IS_WINDOWS:
        return False
    windows = _visible_windows(pid)
    if not windows:
        return False
    hwnd = windows[0]

    user32.ShowWindow(hwnd, SW_RESTORE)
    # 临时置顶再还原，强制压在其他窗口之上
    user32.SetWindowPos(
        hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW
    )
    user32.SetWindowPos(
        hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW
    )

    foreground = user32.GetForegroundWindow()
    current_thread = kernel32.GetCurrentThreadId()
    attached = False
    if foreground:
        foreground_thread = user32.GetWindowThreadProcessId(foreground, None)
        if foreground_thread and foreground_thread != current_thread:
            attached = bool(
                user32.AttachThreadInput(current_thread, foreground_thread, True)
            )
    try:
        # 先模拟按下并松开 ALT 键解除 Windows 前台锁，避免置前后激活目标窗口菜单栏
        user32.keybd_event(VK_MENU, 0, 0, None)
        user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, None)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        user32.SetFocus(hwnd)
        # SwitchToThisWindow 能在后台线程里强制切换前台窗口
        user32.SwitchToThisWindow(hwnd, True)
    finally:
        if attached:
            user32.AttachThreadInput(current_thread, foreground_thread, False)

    return True


def focus_newest_browser_window(root_pid: int | None = None) -> bool:
    """把本进程刚刚启动的浏览器窗口切到前台。

    返回 ``True`` 表示成功找到并置前了窗口。
    """
    if not IS_WINDOWS:
        return False
    if root_pid is None:
        root_pid = os.getpid()
    for pid in _descendant_browser_pids(root_pid):
        if focus_pid(pid):
            return True
    return False
