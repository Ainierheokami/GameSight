"""守护进程本体：``python -m gamesight.shelter.process <状态目录>``。

平时只做两件事：窗口和屏幕一有动静就让 ``Guard`` 看一眼；跟着主进程一起给虚拟屏驱动发心跳，主进程没了屏也不会掉。
主进程没了而游戏还在时，接手虚拟屏（掉了就重建），等主进程回来再交还。没有要看住的窗口就自己退出。
"""

from __future__ import annotations

from collections.abc import Callable
import ctypes
from ctypes import wintypes
from pathlib import Path
import sys
import threading
import time
import uuid
from typing import Any

from gamesight.core.logging_service import log_service

from gamesight import vdd
from gamesight.shelter import state
from gamesight.shelter.guard import Guard, Rect, Win
from gamesight.windowing import MonitorInfo, list_monitors

_TICK_MS = 100
_IDLE_SECONDS = 3.0  # 没有要看住的了，过这么久退出
_ORPHAN_SECONDS = 60.0  # 主进程没了，游戏窗口也没有，再等它这么久（可能正在重建窗口）
_MIN_SIDE = 120


class WindowsDesk:
    def __init__(self) -> None:
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._monitors: list[MonitorInfo] = list_monitors()

    def now(self) -> float:
        return time.monotonic()

    def monitors(self) -> list[MonitorInfo]:
        return self._monitors

    def refresh(self) -> None:
        """屏幕正在变的时候这一句会卡上一秒左右，只能在旁边的线程里、不拿锁时调。"""

        self._monitors = list_monitors()

    def window(self, hwnd: int) -> Win | None:
        handle, pid, rect = wintypes.HWND(hwnd), wintypes.DWORD(), wintypes.RECT()
        if not self.user32.GetWindowThreadProcessId(handle, ctypes.byref(pid)) or not self.user32.GetWindowRect(handle, ctypes.byref(rect)):
            return None
        return Win(
            pid.value,
            (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top),
            bool(self.user32.IsWindowVisible(handle)),
            bool(self.user32.IsIconic(handle)),
        )

    def move(self, hwnd: int, rect: Rect) -> None:
        self.user32.SetWindowPos(wintypes.HWND(hwnd), None, *rect, 0x0004 | 0x0010 | 0x4000)  # NOZORDER | NOACTIVATE | ASYNC

    def hide(self, hwnd: int) -> None:
        self.user32.ShowWindowAsync(wintypes.HWND(hwnd), 0)

    def show(self, hwnd: int, rect: Rect) -> None:
        # 位置和显示在一次调用里做完：先显示的话，系统会把它放回上次在主屏的位置再闪一下
        self.user32.SetWindowPos(wintypes.HWND(hwnd), None, *rect, 0x0004 | 0x0010 | 0x4000 | 0x0040)

    def user_moving(self) -> bool:
        """正按着鼠标左键拖，或按着 Win 键（Win+Shift+方向键换屏）。"""

        return any(self.user32.GetAsyncKeyState(key) & 0x8000 for key in (0x01, 0x5B, 0x5C))


class Pinger(threading.Thread):
    """陪着主进程发心跳。驱动一崩溃就放开句柄，不然 Windows 没法重启它。"""

    def __init__(self) -> None:
        super().__init__(name="shelter-ping", daemon=True)
        self.stop = threading.Event()

    def run(self) -> None:
        handle = 0
        while not self.stop.wait(0.1 if handle else 0.5):
            try:
                if not handle:
                    paths = vdd.find_parsec_vdd_device_paths()
                    handle = vdd._open_vdd_handle(paths[0]) if paths else 0
                if handle:
                    vdd._vdd_ioctl(handle, vdd._VDD_IOCTL_UPDATE, timeout_ms=1000)
            except OSError:
                vdd._close_vdd_handle(handle)
                handle = 0
        vdd._close_vdd_handle(handle)


class Keeper:
    """每一拍要做的事，和窗口系统无关，方便测试。"""

    def __init__(self, folder: Path, guard: Guard, manager: Any) -> None:
        self.folder, self.guard, self.manager = folder, guard, manager
        self.me = state.me()
        self.want = state.Reader(folder / state.WANT)
        self.owner = "main"
        self.finished = False
        self._published: dict[str, Any] = {}
        self._idle_since: float | None = None

    def tick(self) -> None:
        want, now = self.want.read(), self.guard.desk.now()
        self.guard.follow(want)
        main_alive = state.alive(want.get("main"))
        if self.owner == "main" and not main_alive and self.guard.armed and self.guard.windows:
            self._take_over(want.get("display") or {})
        elif self.owner == "guard" and main_alive:
            self.owner = "main"
            self.manager.let_go()
            self.guard.say("handover", "GameSight 回来了，虚拟屏交还给它。")
        self.guard.check_all()
        self.guard.put_back()
        self._maybe_finish(main_alive, now)

    def _take_over(self, display: dict[str, Any]) -> None:
        self.owner = "guard"
        self.guard.say("takeover", "GameSight 没了，先替它看着虚拟屏里的游戏。")
        windows = [(hwnd, item.pid) for hwnd, item in self.guard.windows.items()]
        self.manager.adopt(display, windows)

    def _maybe_finish(self, main_alive: bool, now: float) -> None:
        busy = bool(self.guard.windows) if not main_alive else self.guard.armed
        if busy:
            self._idle_since = None
            return
        self._idle_since = now if self._idle_since is None else self._idle_since
        if now - self._idle_since < (_IDLE_SECONDS if main_alive else _ORPHAN_SECONDS):
            return
        if self.owner == "guard":
            self.manager.close()
        self.finished = True

    def publish(self) -> None:
        data = {"guard": self.me, "owner": self.owner, "display": self.manager.display_state() if self.owner == "guard" else {}}
        data |= {"problem": self.manager.problem if self.owner == "guard" else "", **self.guard.json()}
        if data != self._published and state.write(self.folder / state.HAVE, data):
            self._published = data


class _NotifyFilter(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD), ("flags", wintypes.DWORD), ("kind", wintypes.DWORD), ("reserved", wintypes.DWORD),
        ("guid", ctypes.c_ubyte * 400),
    ]  # fmt: skip


def _on_display_removed(gone: Callable[[], None]) -> object:
    """虚拟屏的显示器或驱动从系统里消失时马上叫一声，比窗口被甩到主屏早。返回值要留着，不然回调会被回收。"""

    cfgmgr = ctypes.windll.cfgmgr32
    callback_type = ctypes.WINFUNCTYPE(wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)

    def called(_notify: int, _context: int, action: int, data: int, _size: int) -> int:
        if action == 1 and data:  # DEVICEINTERFACEREMOVAL
            link = ctypes.wstring_at(data + 24).lower()
            if "pscc" in link or vdd._VDD_ADAPTER_GUID in link:
                gone()
        return 0

    callback, handles = callback_type(called), []
    # 显示器设备，和 Parsec 虚拟显示驱动自己的接口
    for guid in ("e6f07b5f-ee97-4a90-b076-33f57bf4eaa7", vdd._VDD_ADAPTER_GUID):
        rule = _NotifyFilter(size=ctypes.sizeof(_NotifyFilter))
        ctypes.memmove(rule.guid, uuid.UUID(guid).bytes_le, 16)
        handle = ctypes.c_void_p()
        if cfgmgr.CM_Register_Notification(ctypes.byref(rule), None, callback, ctypes.byref(handle)) == 0:
            handles.append(handle)
    return callback, handles


def _pump(keeper: Keeper) -> None:
    """这个线程只收窗口事件，来了马上藏；慢的事（查显示器、读写文件、管虚拟屏）交给旁边的线程。"""

    user32, guard = keeper.guard.desk.user32, keeper.guard
    from gamesight.core.managed import _window_program

    lock, wake = threading.Lock(), threading.Event()
    pump_thread = ctypes.windll.kernel32.GetCurrentThreadId()

    def work() -> None:
        while not keeper.finished:
            wake.wait(_TICK_MS / 1000)
            wake.clear()
            try:
                guard.desk.refresh()
                with lock:
                    keeper.tick()
                keeper.publish()
            except Exception as error:
                log_service.debug("CAPTURE", f"守护进程出错: {error}")
        user32.PostThreadMessageW(pump_thread, 0x0012, 0, 0)

    names: dict[int, str] = {}
    hooks: dict[int, int] = {}
    callback_type = ctypes.WINFUNCTYPE(
        None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND, wintypes.LONG, wintypes.LONG, wintypes.DWORD, wintypes.DWORD
    )

    def on_event(_hook: int, event: int, hwnd: int, kind: int, child: int, _thread: int, _time: int) -> None:
        if kind or child or not hwnd:
            return
        try:
            with lock:
                if hwnd not in guard.windows and event != 0x000B and guard.armed and guard.programs:
                    notice(int(hwnd))
                if hwnd in guard.windows:
                    guard.touch(int(hwnd), user_moved=event == 0x000B)
                    wake.set()
        except Exception as error:
            log_service.debug("CAPTURE", f"看窗口出错: {error}")

    def notice(hwnd: int) -> None:
        """这次在跑的游戏新开的窗口，从出现那一刻就看着。"""
        if user32.GetAncestor(wintypes.HWND(hwnd), 2) != hwnd:
            return
        window = guard.desk.window(hwnd)
        if window is None or min(window.rect[2:]) < _MIN_SIDE:
            return
        if window.pid not in names:
            names[window.pid] = (_window_program(hwnd)[0] or "").lower()
        if names[window.pid] in guard.programs:
            guard.watch(hwnd, window.pid)

    keep = callback_type(on_event)
    user32.SetWinEventHook.restype = wintypes.HANDLE
    user32.GetAncestor.restype = wintypes.HWND

    def hook(first: int, last: int, pid: int = 0) -> int:
        return user32.SetWinEventHook(first, last, None, keep, pid, 0, 0x0002) or 0  # SKIPOWNPROCESS

    def follow_moves(pid: int) -> None:
        # 位置变化的事件全系统太多，只盯游戏自己的进程
        if pid and pid not in hooks:
            hooks[pid] = hook(0x800B, 0x800B, pid)

    hook(0x000B, 0x000B)
    hook(0x8000, 0x8002)

    procedure_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    user32.DefWindowProcW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    user32.DefWindowProcW.restype = ctypes.c_ssize_t

    def on_message(hwnd: int, message: int, wparam: int, lparam: int) -> int:
        if message == 0x007E:  # WM_DISPLAYCHANGE
            wake.set()
        elif message == 0x0113:  # WM_TIMER
            with lock:
                pids = {item.pid for item in guard.windows.values()}
            for pid in pids:
                follow_moves(pid)
        return user32.DefWindowProcW(hwnd, message, wparam, lparam)

    procedure = procedure_type(on_message)

    class WindowClass(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT), ("procedure", procedure_type), ("class_extra", ctypes.c_int), ("window_extra", ctypes.c_int),
            ("instance", wintypes.HANDLE), ("icon", wintypes.HANDLE), ("cursor", wintypes.HANDLE), ("background", wintypes.HANDLE),
            ("menu", wintypes.LPCWSTR), ("name", wintypes.LPCWSTR),
        ]  # fmt: skip

    entry = WindowClass(procedure=procedure, name="GameSightShelter")
    user32.RegisterClassW(ctypes.byref(entry))
    user32.CreateWindowExW.restype = wintypes.HWND
    # 不可见的普通窗口：只收消息的那种收不到 WM_DISPLAYCHANGE
    window = user32.CreateWindowExW(0, "GameSightShelter", "GameSightShelter", 0, 0, 0, 0, 0, None, None, None, None)
    user32.SetTimer(wintypes.HWND(window), 1, _TICK_MS, None)
    def display_gone() -> None:
        with lock:
            guard.display_going()
        wake.set()

    watching = _on_display_removed(display_gone)
    threading.Thread(target=work, name="shelter-work", daemon=True).start()
    message = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
        user32.DispatchMessageW(ctypes.byref(message))
    del watching
    for item in hooks.values():
        user32.UnhookWinEvent(wintypes.HANDLE(item))


def main() -> int:
    folder = Path(sys.argv[1])
    logs = folder.parent.parent / "logs" / "shelter"
    logs.mkdir(parents=True, exist_ok=True)
    log_service.logs_dir = logs  # 和主进程分开写，免得抢同一个文件
    have = state.Reader(folder / state.HAVE).read()
    if state.alive(have.get("guard")):
        return 0  # 已经有一个了
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    keeper = Keeper(folder, Guard(WindowsDesk()), vdd.ParsecVddManager())
    pinger = Pinger()
    pinger.start()
    keeper.publish()
    log_service.info("CAPTURE", "🛡️ 开始看着虚拟屏里的游戏窗口。")
    try:
        _pump(keeper)
    finally:
        pinger.stop.set()
        pinger.join(2)
        (folder / state.HAVE).unlink(missing_ok=True)
        log_service.info("CAPTURE", "🛡️ 没有要看着的游戏了，退出。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
