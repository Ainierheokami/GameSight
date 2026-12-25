"""守护进程的判断：哪个窗口该藏、什么时候放回去、什么情况算用户自己要看。

藏用的是隐藏窗口（不抢焦点，也不关、不最小化）。实测移到屏幕外不行：每次屏幕布局变化，系统都会把它弹回主屏。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any, Protocol

from gamesight.windowing import MonitorInfo, is_virtual_monitor

Rect = tuple[int, int, int, int]  # x, y, 宽, 高
_EDGE = 24  # 露出不到这么多像素不算：普通窗口有看不见的边框
_STEADY_SECONDS = 3.0  # 屏幕布局这么久没变才放回去
_BACK_SECONDS = 1.0
_MAX_BACKS = 8
_MAX_PULLS, _PULL_WINDOW = 5, 60.0  # 虚拟屏好好的，游戏却老往外跑：拉回几次就不管了


@dataclass(slots=True)
class Win:
    pid: int
    rect: Rect
    visible: bool = True
    iconic: bool = False


class Desk(Protocol):
    def now(self) -> float: ...
    def monitors(self) -> list[MonitorInfo]: ...
    def window(self, hwnd: int) -> Win | None: ...
    def move(self, hwnd: int, rect: Rect) -> None: ...
    def hide(self, hwnd: int) -> None: ...
    def show(self, hwnd: int, rect: Rect) -> None: ...
    def user_moving(self) -> bool: ...


@dataclass(slots=True)
class Guarded:
    pid: int
    seen_at: float
    home: Rect | None = None  # 相对虚拟屏的位置和大小
    hidden_at: float | None = None
    backs: int = 0
    back_at: float = float("-inf")
    released: bool = False
    pulls: list[float] = field(default_factory=list)


def _inside(rect: Rect, area: Rect) -> bool:
    return (
        rect[0] >= area[0] - _EDGE
        and rect[1] >= area[1] - _EDGE
        and rect[0] + rect[2] <= area[0] + area[2] + _EDGE
        and rect[1] + rect[3] <= area[1] + area[3] + _EDGE
    )


def _overlap(rect: Rect, monitor: MonitorInfo) -> bool:
    width = min(rect[0] + rect[2], monitor.x + monitor.width) - max(rect[0], monitor.x)
    height = min(rect[1] + rect[3], monitor.y + monitor.height) - max(rect[1], monitor.y)
    return width > _EDGE and height > _EDGE


class Guard:
    def __init__(self, desk: Desk) -> None:
        self.desk = desk
        self.windows: dict[int, Guarded] = {}
        self.programs: set[str] = set()
        self.armed = False
        self.events: deque[dict[str, Any]] = deque(maxlen=20)
        self._event_id = 0
        self._layout: tuple[Any, ...] | None = None
        self._layout_at = float("-inf")
        self._area: Rect | None = None  # 虚拟屏上次稳定时在哪
        self._show_seq: int | None = None
        self._reclaim_seq: int | None = None

    # ---- 主进程要什么 ----

    def follow(self, want: dict[str, Any]) -> None:
        self.programs = {str(name).lower() for name in want.get("programs") or ()}
        for item in want.get("windows") or ():
            self.watch(int(item["hwnd"]), int(item.get("pid") or 0))
        armed = bool(want.get("armed"))
        if self.armed and not armed:
            for hwnd in [hwnd for hwnd, item in self.windows.items() if item.hidden_at is not None]:
                self._to_user(hwnd, "安静模式关了，把游戏显示到主屏。")
        self.armed = armed
        show, reclaim = int(want.get("show_seq") or 0), int(want.get("reclaim_seq") or 0)
        if self._show_seq is not None and show != self._show_seq:
            for hwnd in list(self.windows):
                self._to_user(hwnd, "按你的要求把游戏显示到了主屏。")
        if self._reclaim_seq is not None and reclaim != self._reclaim_seq:
            for item in self.windows.values():
                item.released, item.pulls = False, []
        self._show_seq, self._reclaim_seq = show, reclaim

    def watch(self, hwnd: int, pid: int) -> None:
        if hwnd not in self.windows:
            self.windows[hwnd] = Guarded(pid, self.desk.now())

    # ---- 看窗口 ----

    def _look_at_screens(self) -> tuple[list[MonitorInfo], list[MonitorInfo], float]:
        monitors, now = self.desk.monitors(), self.desk.now()
        layout = tuple((m.device_name, m.x, m.y, m.width, m.height) for m in monitors)
        if layout != self._layout:
            if self._layout is not None:
                self._layout_at = now
            self._layout = layout
        ours = [m for m in monitors if is_virtual_monitor(m)]
        self._area = (ours[0].x, ours[0].y, ours[0].width, ours[0].height) if ours else None
        return [m for m in monitors if m not in ours], ours, now - self._layout_at

    def touch(self, hwnd: int, *, user_moved: bool = False) -> None:
        """窗口动了的事件一来就调。不去查显示器：拔屏那一阵查一次要卡上一秒，只和记住的虚拟屏位置比。"""

        item, window = self.windows.get(hwnd), self.desk.window(hwnd)
        if item is None or window is None or window.iconic or not self.armed or item.released:
            return
        if not window.visible:  # 刚建好、还没显示的，趁现在挪过去就不会在主屏闪
            if item.home is None and not item.pulls and self._area is not None and not _inside(window.rect, self._area):
                self._pull(hwnd, item, window, self._area)
            return
        if self._area is None:
            if item.hidden_at is not None:
                self.desk.hide(hwnd)
            else:
                self.check(hwnd)
        elif not _inside(window.rect, self._area):
            if item.hidden_at is None and window.rect == self._home_on(item, window, self._area):
                return  # 已经在该在的地方了，再藏再放也还是这里
            if item.home is None and item.hidden_at is None:  # 刚冒出来的，直接放到虚拟屏
                self._pull(hwnd, item, window, self._area)
            elif item.hidden_at is None and (user_moved or self.desk.user_moving()):
                self.check(hwnd, user_moved=True)
            else:
                self._conceal(hwnd, item)

    def check(self, hwnd: int, *, user_moved: bool = False) -> None:
        """屏幕变了或到点时仔细看一眼。露在用户屏幕上就处理。"""

        item = self.windows.get(hwnd)
        if item is None:
            return
        window = self.desk.window(hwnd)
        if window is None or (item.pid and window.pid != item.pid):
            del self.windows[hwnd]
            return
        if not self.armed or item.released or window.iconic or not window.visible:
            return
        users, ours, steady = self._look_at_screens()
        if not any(_overlap(window.rect, monitor) for monitor in users):
            home = next((monitor for monitor in ours if _overlap(window.rect, monitor)), None)
            area = (home.x, home.y, home.width, home.height) if home else None
            # 启动时带标题栏、比屏幕还大的那一阵不能记成原处：放回去又会算作掉出来，来回藏个没完
            if item.hidden_at is None and home is not None and area and _inside(window.rect, area) and steady >= _STEADY_SECONDS:
                item.home = window.rect[0] - home.x, window.rect[1] - home.y, window.rect[2], window.rect[3]
            return
        if item.hidden_at is None and self._area is not None and steady >= _STEADY_SECONDS:
            now = self.desk.now()
            item.pulls = [at for at in item.pulls if now - at < _PULL_WINDOW]
            if item.home is not None and (user_moved or self.desk.user_moving() or len(item.pulls) >= _MAX_PULLS):
                item.released = True
                self.say("release", "你把游戏移到了自己的屏幕，先不管它。")
            else:
                self._pull(hwnd, item, window, self._area)
            return
        self._conceal(hwnd, item)

    def _pull(self, hwnd: int, item: Guarded, window: Win, area: Rect) -> None:
        item.pulls.append(self.desk.now())
        self.desk.move(hwnd, self._home_on(item, window, area))

    def display_going(self) -> None:
        """系统说虚拟屏的设备没了，这时窗口还没被甩到主屏：趁早藏好，一点都不露。"""

        self._layout_at = self.desk.now()  # 查到的屏幕还是旧的，别当成稳定又放出来
        for hwnd, item in list(self.windows.items()):
            window = self.desk.window(hwnd)
            if not self.armed or item.released or window is None or window.iconic or not window.visible:
                continue
            if self._area is not None and _inside(window.rect, self._area):
                self._conceal(hwnd, item)

    def check_all(self) -> None:
        self._look_at_screens()  # 还没有窗口时也要记着虚拟屏在哪
        for hwnd in list(self.windows):
            self.check(hwnd)

    def _conceal(self, hwnd: int, item: Guarded) -> None:
        self.desk.hide(hwnd)
        if item.hidden_at is None:
            item.hidden_at, item.backs = self.desk.now(), 0
            self.say("hide", "游戏掉出了虚拟屏，先藏起来，免得露在你的屏幕上。")

    @staticmethod
    def _home_on(item: Guarded, window: Win, area: Rect) -> Rect:
        x, y, width, height = item.home or (0, 0, min(window.rect[2], area[2]), min(window.rect[3], area[3]))
        return area[0] + x, area[1] + y, width, height

    def put_back(self) -> None:
        """虚拟屏回来而且稳定了，把藏着的窗口放回原处，确认到位才算完。"""

        hidden = [(hwnd, item) for hwnd, item in self.windows.items() if item.hidden_at is not None]
        if not hidden:
            return
        _users, _ours, steady = self._look_at_screens()
        if self._area is None or steady < _STEADY_SECONDS:
            return
        now = self.desk.now()
        for hwnd, item in hidden:
            window = self.desk.window(hwnd)
            if window is None:
                continue
            target = self._home_on(item, window, self._area)
            if window.rect == target:
                self.desk.show(hwnd, target)
                self.say("back", f"虚拟屏回来了，游戏已放回去，藏了 {now - item.hidden_at:.0f} 秒。")
                item.hidden_at = None
            elif item.backs < _MAX_BACKS and now - item.back_at >= _BACK_SECONDS:
                item.backs, item.back_at = item.backs + 1, now
                self.desk.move(hwnd, target)

    def _to_user(self, hwnd: int, why: str) -> None:
        item, window = self.windows[hwnd], self.desk.window(hwnd)
        item.released = True
        main = next((m for m in self.desk.monitors() if m.is_primary), None)
        if window is None or main is None:
            return
        width, height = min(window.rect[2], main.width), min(window.rect[3], main.height)
        self.desk.show(hwnd, (main.x + (main.width - width) // 2, main.y + (main.height - height) // 2, width, height))
        item.hidden_at = None
        self.say("show", why)

    # ---- 告诉主进程 ----

    def say(self, kind: str, text: str) -> None:
        self._event_id += 1
        self.events.append({"id": self._event_id, "kind": kind, "text": text})

    def json(self) -> dict[str, Any]:
        return {
            "hidden": sorted(hwnd for hwnd, item in self.windows.items() if item.hidden_at is not None),
            "released": sorted(hwnd for hwnd, item in self.windows.items() if item.released),
            "windows": [{"hwnd": hwnd, "pid": item.pid} for hwnd, item in self.windows.items()],
            "events": list(self.events),
        }
