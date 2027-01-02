"""安静模式用到的 Windows 调用都在这里；判断逻辑在 quiet.py。"""

from __future__ import annotations

from collections.abc import Callable
import ctypes
from ctypes import wintypes
import sys
import threading
import time
from typing import Any

from gamesight.core.logging_service import log_service
from gamesight.input.quiet import HookEvent
from gamesight.input.sendinput import OWN_INPUT_TAG, _Input, _InputUnion, _MouseInput
from gamesight.windowing import window_hung

_WH_KEYBOARD_LL, _WH_MOUSE_LL = 13, 14
_WM_MOUSEMOVE, _WM_QUIT = 0x0200, 0x0012
_GWL_STYLE, _GWL_EXSTYLE = -16, -20
_WS_CAPTION = 0x00C00000
_OVERLAY_STYLES = 0x00000020 | 0x00000080 | 0x08000000  # TRANSPARENT | TOOLWINDOW | NOACTIVATE
_SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "XamlExplorerHostIslandWindow"}
_WATCH_INTERVAL_SECONDS = 0.03
_ACTIVATE_WAIT_SECONDS = 0.4


class _KeyboardHookInfo(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _MouseHookInfo(ctypes.Structure):
    _fields_ = [
        ("pt", wintypes.POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _LastInputInfo(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


class _MonitorInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


class WindowsQuietDesktop:
    def __init__(self) -> None:
        # 用自己的 DLL 句柄声明参数类型，不影响别处用的 ctypes.windll
        user32 = self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        hwnd, dword = wintypes.HWND, wintypes.DWORD
        self._hook_proc = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        signatures: dict[str, tuple[Any, tuple[Any, ...]]] = {
            "GetForegroundWindow": (hwnd, ()),
            "SetForegroundWindow": (wintypes.BOOL, (hwnd,)),
            "BringWindowToTop": (wintypes.BOOL, (hwnd,)),
            "ShowWindowAsync": (wintypes.BOOL, (hwnd, ctypes.c_int)),
            "IsWindow": (wintypes.BOOL, (hwnd,)),
            "IsIconic": (wintypes.BOOL, (hwnd,)),
            "IsHungAppWindow": (wintypes.BOOL, (hwnd,)),
            "GetWindowRect": (wintypes.BOOL, (hwnd, ctypes.POINTER(wintypes.RECT))),
            "GetClientRect": (wintypes.BOOL, (hwnd, ctypes.POINTER(wintypes.RECT))),
            "ClientToScreen": (wintypes.BOOL, (hwnd, ctypes.POINTER(wintypes.POINT))),
            "GetWindowLongW": (wintypes.LONG, (hwnd, ctypes.c_int)),
            "GetClassNameW": (ctypes.c_int, (hwnd, wintypes.LPWSTR, ctypes.c_int)),
            "MonitorFromWindow": (wintypes.HMONITOR, (hwnd, dword)),
            "GetMonitorInfoW": (wintypes.BOOL, (wintypes.HMONITOR, ctypes.POINTER(_MonitorInfo))),
            "GetWindowThreadProcessId": (dword, (hwnd, ctypes.POINTER(dword))),
            "AttachThreadInput": (wintypes.BOOL, (dword, dword, wintypes.BOOL)),
            "GetAsyncKeyState": (ctypes.c_short, (ctypes.c_int,)),
            "GetCursorPos": (wintypes.BOOL, (ctypes.POINTER(wintypes.POINT),)),
            "SetCursorPos": (wintypes.BOOL, (ctypes.c_int, ctypes.c_int)),
            "ClipCursor": (wintypes.BOOL, (ctypes.POINTER(wintypes.RECT),)),
            "GetLastInputInfo": (wintypes.BOOL, (ctypes.POINTER(_LastInputInfo),)),
            "OpenInputDesktop": (wintypes.HANDLE, (dword, wintypes.BOOL, dword)),
            "CloseDesktop": (wintypes.BOOL, (wintypes.HANDLE,)),
            "GetUserObjectInformationW": (
                wintypes.BOOL,
                (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, dword, ctypes.POINTER(dword)),
            ),
            "SendInput": (wintypes.UINT, (wintypes.UINT, ctypes.POINTER(_Input), ctypes.c_int)),
            "SendMessageTimeoutW": (
                ctypes.c_ssize_t,
                (hwnd, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM, wintypes.UINT, wintypes.UINT,
                 ctypes.POINTER(ctypes.c_size_t)),
            ),
            "SetWindowsHookExW": (wintypes.HANDLE, (ctypes.c_int, self._hook_proc, wintypes.HINSTANCE, dword)),
            "UnhookWindowsHookEx": (wintypes.BOOL, (wintypes.HANDLE,)),
            "CallNextHookEx": (ctypes.c_ssize_t, (wintypes.HANDLE, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)),
            "GetMessageW": (ctypes.c_int, (ctypes.POINTER(wintypes.MSG), hwnd, wintypes.UINT, wintypes.UINT)),
            "PeekMessageW": (
                wintypes.BOOL, (ctypes.POINTER(wintypes.MSG), hwnd, wintypes.UINT, wintypes.UINT, wintypes.UINT)
            ),
            "PostThreadMessageW": (wintypes.BOOL, (dword, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)),
        }
        for name, (restype, argtypes) in signatures.items():
            function = getattr(user32, name)
            function.restype, function.argtypes = restype, argtypes
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        kernel32.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
        kernel32.GetTickCount.restype = dword
        kernel32.GetCurrentThreadId.restype = dword
        self._armed = threading.Event()
        self._watch_thread: threading.Thread | None = None

    # ---- 时间和用户输入 ----

    def now(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(max(0.0, seconds))

    def last_input_at(self) -> float | None:
        info = _LastInputInfo(cbSize=ctypes.sizeof(_LastInputInfo))
        if not self._user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        age_ms = (self._kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF
        # 两次读取之间又来了输入时会算出接近 2^32 的差，当作刚刚发生
        return time.monotonic() - (age_ms / 1000 if age_ms < 0x80000000 else 0.0)

    def input_ready(self) -> bool:
        """当前接收输入的是普通桌面；锁屏和 UAC 确认框在另一个桌面上。"""
        desktop = self._user32.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
        if not desktop:
            return False
        try:
            name = ctypes.create_unicode_buffer(256)
            needed = wintypes.DWORD()
            if not self._user32.GetUserObjectInformationW(desktop, 2, name, ctypes.sizeof(name), ctypes.byref(needed)):
                return True
            return name.value.lower() == "default"
        finally:
            self._user32.CloseDesktop(desktop)

    def anything_pressed(self) -> bool:
        return any(self._user32.GetAsyncKeyState(key) & 0x8000 for key in range(1, 255))

    # ---- 窗口 ----

    def foreground(self) -> int:
        return int(self._user32.GetForegroundWindow() or 0)

    def foreground_is_fullscreen(self) -> bool:
        hwnd = self.foreground()
        if not hwnd:
            return False
        name = ctypes.create_unicode_buffer(128)
        self._user32.GetClassNameW(hwnd, name, len(name))
        if name.value in _SHELL_CLASSES or self._user32.GetWindowLongW(hwnd, _GWL_EXSTYLE) & _OVERLAY_STYLES:
            return False
        # 普通窗口最大化也可能铺满屏幕（任务栏自动隐藏时），全屏程序没有标题栏
        if self._user32.GetWindowLongW(hwnd, _GWL_STYLE) & _WS_CAPTION == _WS_CAPTION:
            return False
        rect, area = wintypes.RECT(), self.screen_area(hwnd)
        if area is None or not self._user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return False
        return (
            rect.left <= area[0]
            and rect.top <= area[1]
            and rect.right >= area[0] + area[2]
            and rect.bottom >= area[1] + area[3]
        )

    def is_window(self, hwnd: int) -> bool:
        return bool(hwnd) and bool(self._user32.IsWindow(hwnd))

    def is_hung(self, hwnd: int) -> bool:
        return window_hung(hwnd, self._user32)

    def screen_area(self, hwnd: int) -> tuple[int, int, int, int] | None:
        info = _MonitorInfo(cbSize=ctypes.sizeof(_MonitorInfo))
        monitor = self._user32.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
        if not monitor or not self._user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            return None
        r = info.rcMonitor
        return r.left, r.top, r.right - r.left, r.bottom - r.top

    def window_centers(self, hwnd: int) -> list[tuple[int, int]]:
        centers: list[tuple[int, int]] = []
        rect, point = wintypes.RECT(), wintypes.POINT()
        if self._user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            centers.append(((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2))
        if self._user32.GetClientRect(hwnd, ctypes.byref(rect)) and self._user32.ClientToScreen(hwnd, ctypes.byref(point)):
            centers.append((point.x + rect.right // 2, point.y + rect.bottom // 2))
        return centers

    def unminimize(self, hwnd: int) -> None:
        """最小化的窗口截不到画面；还原但不激活。"""
        if self._user32.IsIconic(hwnd):
            self._user32.ShowWindowAsync(hwnd, 4)  # SW_SHOWNOACTIVATE
            deadline = time.monotonic() + 0.8
            while self._user32.IsIconic(hwnd) and time.monotonic() < deadline:
                time.sleep(0.02)

    def activate(self, hwnd: int, *, may_attach: bool) -> bool:
        """切到前台。``may_attach``：切不过去时可以借当前前台窗口的输入队列（前台是游戏时绝不能这么做）。"""
        user32 = self._user32
        if self.foreground() == hwnd:
            return True
        if user32.IsIconic(hwnd):
            user32.ShowWindowAsync(hwnd, 9)  # SW_RESTORE
        for attempt in range(2):
            # 系统只让刚产生过输入的程序换前台；发一个不移动的鼠标事件就够，不会惊动用户窗口里的菜单
            self._nudge()
            user32.SetForegroundWindow(hwnd)
            if self._wait_foreground(hwnd):
                return True
            if attempt == 0:
                user32.BringWindowToTop(hwnd)
        front = self.foreground()
        # 共用输入队列对不常取消息的窗口也有风险，这里只看系统的标记
        if may_attach and front and not user32.IsHungAppWindow(front):
            theirs = user32.GetWindowThreadProcessId(front, None)
            mine = self._kernel32.GetCurrentThreadId()
            if theirs and theirs != mine and user32.AttachThreadInput(theirs, mine, True):
                try:
                    user32.SetForegroundWindow(hwnd)
                finally:
                    user32.AttachThreadInput(theirs, mine, False)
                return self._wait_foreground(hwnd)
        return False

    def _nudge(self) -> None:
        event = _Input(0, _InputUnion(mi=_MouseInput(0, 0, 0, 0x0001, 0, OWN_INPUT_TAG)))
        self._user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(_Input))

    def _wait_foreground(self, hwnd: int) -> bool:
        deadline = time.monotonic() + _ACTIVATE_WAIT_SECONDS
        while self.foreground() != hwnd:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)
        return True

    def drain(self, hwnd: int) -> None:
        """等目标窗口处理完激活消息，否则紧接着的第一下按键会丢；卡住就不等。"""
        result = ctypes.c_size_t()
        self._user32.SendMessageTimeoutW(hwnd, 0, 0, 0, 0, 1000, ctypes.byref(result))

    # ---- 鼠标 ----

    def cursor(self) -> tuple[int, int] | None:
        point = wintypes.POINT()
        return (point.x, point.y) if self._user32.GetCursorPos(ctypes.byref(point)) else None

    def set_cursor(self, pos: tuple[int, int]) -> None:
        self._user32.SetCursorPos(int(pos[0]), int(pos[1]))

    def release_clip(self) -> None:
        self._user32.ClipCursor(None)

    # ---- 钩子和看守线程 ----

    def start_hook(self, callback: Callable[[HookEvent], None]) -> Callable[[], None] | None:
        """只在借着焦点的几秒里装；返回拆掉它的函数，装不上返回 None。"""
        user32 = self._user32
        ready = threading.Event()
        state: dict[str, Any] = {"thread_id": 0, "ok": False}

        def on_key(code: int, wparam: int, lparam: int) -> int:
            if code == 0:
                info = ctypes.cast(lparam, ctypes.POINTER(_KeyboardHookInfo)).contents
                callback(HookEvent(info.dwExtraInfo))
            return user32.CallNextHookEx(None, code, wparam, lparam)

        def on_mouse(code: int, wparam: int, lparam: int) -> int:
            if code == 0:
                info = ctypes.cast(lparam, ctypes.POINTER(_MouseHookInfo)).contents
                callback(HookEvent(info.dwExtraInfo, (info.pt.x, info.pt.y) if wparam == _WM_MOUSEMOVE else None))
            return user32.CallNextHookEx(None, code, wparam, lparam)

        def run() -> None:
            procs = (self._hook_proc(on_key), self._hook_proc(on_mouse))
            message = wintypes.MSG()
            user32.PeekMessageW(ctypes.byref(message), None, 0, 0, 0)  # 先建好消息队列，之后才收得到退出消息
            state["thread_id"] = self._kernel32.GetCurrentThreadId()
            module = self._kernel32.GetModuleHandleW(None)
            hooks = [
                user32.SetWindowsHookExW(kind, proc, module, 0)
                for kind, proc in zip((_WH_KEYBOARD_LL, _WH_MOUSE_LL), procs)
            ]
            state["ok"] = all(hooks)
            ready.set()
            try:
                while state["ok"] and user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                    pass
            finally:
                for hook in hooks:
                    if hook:
                        user32.UnhookWindowsHookEx(hook)

        threading.Thread(target=run, name="gamesight-quiet-hook", daemon=True).start()

        def stop() -> None:
            user32.PostThreadMessageW(state["thread_id"], _WM_QUIT, 0, 0)

        if not ready.wait(1.0) or not state["ok"]:
            log_service.warn("INPUT", "装不上输入钩子，改用系统的最后输入时间判断用户是否在操作。")
            if state["thread_id"]:
                stop()
            return None
        return stop

    def start_watch(self, tick: Callable[[], bool], kick: threading.Event) -> None:
        def run() -> None:
            while True:
                self._armed.wait()
                self._armed.clear()
                try:
                    while tick():
                        kick.wait(_WATCH_INTERVAL_SECONDS)
                        kick.clear()
                except Exception as error:
                    log_service.warn("INPUT", f"安静模式看守出错: {error}")
                    self._armed.set()
                    time.sleep(0.2)

        self._armed.set()
        if self._watch_thread is None:
            self._watch_thread = threading.Thread(target=run, name="gamesight-quiet-watch", daemon=True)
            self._watch_thread.start()


def quiet_desktop() -> WindowsQuietDesktop | None:
    return WindowsQuietDesktop() if sys.platform == "win32" else None
