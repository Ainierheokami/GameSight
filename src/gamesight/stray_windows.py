"""虚拟屏是给游戏用的，用户看不见也够不着：别的程序的窗口、用户的鼠标跑过去了就送回主屏。"""

from __future__ import annotations

from collections.abc import Callable, Iterable
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
import sys
from typing import Protocol

from gamesight.core.logging_service import log_service
from gamesight.windowing import MonitorInfo

Rect = tuple[int, int, int, int]  # x, y, 宽, 高
# 任务栏、桌面、系统弹层：每块屏都有一份，或本来就挪不动
_SHELL_CLASSES = {
    "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Progman", "WorkerW", "Windows.UI.Core.CoreWindow",
    "XamlExplorerHostIslandWindow", "TopLevelWindowForOverflowXamlIsland", "MultitaskingViewFrame", "ForegroundStaging",
    "tooltips_class32", "#32768", "IME", "MSCTFIME UI",
}  # fmt: skip
_LOOKS = 2  # 连着看到几次才动：游戏刚开的窗口可能还没登记
_MAX_MOVES = 5  # 同一个窗口最多挪几次；挪不动的（权限更高的程序）不一直试
_MIN_SIDE = 40


@dataclass(frozen=True, slots=True)
class DeskWindow:
    hwnd: int
    pid: int
    program: str
    rect: Rect
    zoomed: bool = False
    owner: int = 0  # 弹出它的窗口，没有就是它自己


class Desktop(Protocol):
    def windows(self) -> list[DeskWindow]: ...
    def dragging(self) -> bool: ...
    def work_area(self, monitor: MonitorInfo) -> Rect: ...
    def move(self, hwnd: int, rect: Rect) -> bool: ...
    def cursor(self) -> tuple[int, int] | None: ...
    def set_cursor(self, pos: tuple[int, int]) -> None: ...


def _inside(monitor: MonitorInfo, x: int, y: int) -> bool:
    return monitor.x <= x < monitor.x + monitor.width and monitor.y <= y < monitor.y + monitor.height


def _center_monitor(monitors: Iterable[MonitorInfo], rect: Rect) -> MonitorInfo | None:
    x, y = rect[0] + rect[2] // 2, rect[1] + rect[3] // 2
    return next((monitor for monitor in monitors if _inside(monitor, x, y)), None)


def home_rect(window: DeskWindow, monitor: MonitorInfo, area: Rect) -> Rect:
    """挪回主屏后放哪：最大化的铺满工作区（边框照旧伸到屏外），普通的保持大小、放得下就行。"""

    x, y, width, height = area
    if window.zoomed:
        over = max(0, monitor.x - window.rect[0])
        return x - over, y - over, width + 2 * over, height + 2 * over
    new_width, new_height = min(window.rect[2], width), min(window.rect[3], height)
    left = min(max(0, window.rect[0] - monitor.x), width - new_width)
    top = min(max(0, window.rect[1] - monitor.y), height - new_height)
    return x + left, y + top, new_width, new_height


class StrayWindows:
    """由虚拟屏的守护线程定时调用。只移动，不抢焦点、不关、不最小化。"""

    def __init__(self, desktop: Desktop | None = None) -> None:
        self.desktop = desktop or WindowsDesktop()
        # 由执行器告诉它：这个窗口是不是正在跑的游戏的；现在能不能动鼠标
        self.belongs: Callable[[DeskWindow], bool] = lambda _window: False
        self.may_move_cursor: Callable[[], bool] = lambda: False
        self._seen: dict[int, int] = {}
        self._moves: dict[int, int] = {}
        self._cursor_seen = 0
        self._cursor_home: tuple[int, int] | None = None

    def reset(self) -> None:
        self._seen.clear()
        self._moves.clear()
        self._cursor_seen = 0

    def sweep(self, monitors: list[MonitorInfo], ours: list[MonitorInfo], managed: dict[int, int | None], *, final: bool = False) -> int:
        """把不该在虚拟屏上的窗口挪回主屏，返回挪了几个。managed：托管窗口→进程；final：马上要撤屏，不再多等。"""

        primary = next((monitor for monitor in monitors if monitor.is_primary), None)
        if primary is None or not ours or primary in ours or self.desktop.dragging():
            return 0
        pids = {pid for pid in managed.values() if pid}
        strays = []
        for window in self.desktop.windows():
            home = _center_monitor(ours, window.rect)
            if home is None or window.hwnd in managed or window.owner in managed or window.pid in pids or self.belongs(window):
                continue
            strays.append((window, home))
        self._seen = {window.hwnd: self._seen.get(window.hwnd, 0) + 1 for window, _home in strays}
        moved = 0
        for window, home in strays:
            if (self._seen[window.hwnd] < _LOOKS and not final) or self._moves.get(window.hwnd, 0) >= _MAX_MOVES:
                continue
            self._moves[window.hwnd] = tries = self._moves.get(window.hwnd, 0) + 1
            if self.desktop.move(window.hwnd, home_rect(window, home, self.desktop.work_area(primary))):
                moved += 1
                log_service.info("CAPTURE", f"🖥️ {window.program or '某个程序'} 的窗口跑到了虚拟屏上，已挪回主屏。")
            elif tries == _MAX_MOVES:
                log_service.warn("CAPTURE", f"🖥️ {window.program or '某个程序'} 的窗口在虚拟屏上，没能挪回主屏。")
        return moved

    def return_cursor(self, monitors: list[MonitorInfo], ours: list[MonitorInfo]) -> bool:
        """用户的鼠标滑进虚拟屏就放回原来那块屏；我们自己借鼠标操作游戏时不碰。"""

        position = self.desktop.cursor()
        if position is None or not ours:
            return False
        if not any(_inside(monitor, *position) for monitor in ours):
            self._cursor_home, self._cursor_seen = position, 0
            return False
        if not self.may_move_cursor():
            self._cursor_seen = 0
            return False
        self._cursor_seen += 1
        if self._cursor_seen < _LOOKS:
            return False
        users = [monitor for monitor in monitors if monitor not in ours]
        home = self._cursor_home
        if home is None or not any(_inside(monitor, *home) for monitor in users):
            primary = next((monitor for monitor in users if monitor.is_primary), None)
            if primary is None:
                return False
            home = primary.x + primary.width // 2, primary.y + primary.height // 2
        self._cursor_seen = 0
        self.desktop.set_cursor(home)
        log_service.info("CAPTURE", "🖥️ 鼠标滑到了虚拟屏上，已放回来。")
        return True


class WindowsDesktop:
    def windows(self) -> list[DeskWindow]:
        if sys.platform != "win32":
            return []
        from gamesight.core.managed import _window_program

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetAncestor.restype = wintypes.HWND
        found: list[DeskWindow] = []

        def visit(hwnd: int, _lparam: int) -> bool:
            handle, rect, name = wintypes.HWND(hwnd), wintypes.RECT(), ctypes.create_unicode_buffer(256)
            if not user32.IsWindowVisible(handle) or user32.IsIconic(handle) or not user32.GetWindowRect(handle, ctypes.byref(rect)):
                return True
            width, height = rect.right - rect.left, rect.bottom - rect.top
            user32.GetClassNameW(handle, name, 256)
            if width < _MIN_SIDE or height < _MIN_SIDE or name.value in _SHELL_CLASSES or _cloaked(hwnd):
                return True
            program, _title, pid = _window_program(hwnd)
            if pid == os.getpid():  # 自己的状态条
                return True
            owner = int(user32.GetAncestor(handle, 3) or 0)
            found.append(DeskWindow(int(hwnd), pid, program or "", (rect.left, rect.top, width, height), bool(user32.IsZoomed(handle)), owner))
            return True

        callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows(callback(visit), 0)
        return found

    def dragging(self) -> bool:
        return sys.platform == "win32" and bool(ctypes.windll.user32.GetAsyncKeyState(0x01) & 0x8000)

    def work_area(self, monitor: MonitorInfo) -> Rect:
        rect = wintypes.RECT()  # SPI_GETWORKAREA：主屏去掉任务栏
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0) and rect.right > rect.left:
            return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top
        return monitor.x, monitor.y, monitor.width, monitor.height

    def move(self, hwnd: int, rect: Rect) -> bool:
        user32 = ctypes.windll.user32
        if user32.IsHungAppWindow(wintypes.HWND(hwnd)):
            return False
        # NOZORDER | NOACTIVATE | ASYNCWINDOWPOS；最大化的窗口这样挪过去还是最大化
        return bool(user32.SetWindowPos(wintypes.HWND(hwnd), None, *rect, 0x0004 | 0x0010 | 0x4000))

    def cursor(self) -> tuple[int, int] | None:
        if sys.platform != "win32":
            return None
        point = wintypes.POINT()
        return (int(point.x), int(point.y)) if ctypes.windll.user32.GetCursorPos(ctypes.byref(point)) else None

    def set_cursor(self, pos: tuple[int, int]) -> None:
        ctypes.windll.user32.SetCursorPos(*pos)


def _cloaked(hwnd: int) -> bool:
    """在别的虚拟桌面上、或后台挂起的应用：看着是可见的，其实没显示。"""

    value = wintypes.DWORD(0)
    try:
        ctypes.windll.dwmapi.DwmGetWindowAttribute(wintypes.HWND(hwnd), 14, ctypes.byref(value), ctypes.sizeof(value))
    except OSError:
        return False
    return bool(value.value)
