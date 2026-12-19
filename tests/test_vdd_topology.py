"""串流软件改显示器布局后，虚拟屏和游戏窗口要自己回来。"""

import pytest

from gamesight import vdd
from gamesight.windowing import MonitorInfo

PRIMARY = MonitorInfo(0, 0, 0, 1872, 872, True, r"\\.\DISPLAY42", "Zako Display Adapter")
VIRTUAL = MonitorInfo(1, 1872, 0, 1920, 1080, False, r"\\.\DISPLAY16", "Parsec Virtual Display Adapter")
HOME = (1872, 0, 1920, 1080)
GAME = 22


class Desk:
    def __init__(self, monkeypatch) -> None:
        self.now = 100.0
        self.monitors = [PRIMARY, VIRTUAL]
        self.rect = HOME
        self.attached = 0
        self.placed = 0
        self.sticks = True
        monkeypatch.setattr(vdd.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(vdd, "list_monitors", lambda: list(self.monitors))
        monkeypatch.setattr(vdd, "_window_rect", lambda _hwnd: self.rect)
        monkeypatch.setattr(vdd, "_is_hung_foreground", lambda _hwnd: False)
        monkeypatch.setattr(vdd, "_place_window", self._place)
        monkeypatch.setattr(vdd, "_attach_unattached_parsec_display", self._attach)
        self.manager = vdd.ParsecVddManager()
        self.manager._indices = [0]
        self.manager._managed_windows = {GAME: vdd.ManagedVddWindow(GAME, 1, "g.exe")}

    def _place(self, _hwnd, *rect) -> bool:
        self.placed += 1
        if self.sticks:
            self.rect = rect
        return True

    def _attach(self, *_args, **_kwargs) -> str:
        self.attached += 1
        self.monitors = [PRIMARY, VIRTUAL]
        return VIRTUAL.device_name

    def run(self, seconds: float) -> None:
        for _ in range(round(seconds / 0.8)):
            self.now += 0.8
            self.manager.keep_windows_on_display()

    def stream_reconnects(self) -> None:
        self.monitors = [PRIMARY]
        self.rect = (0, 0, 1872, 872)


@pytest.fixture
def desk(monkeypatch) -> Desk:
    return Desk(monkeypatch)


def test_game_returns_to_the_same_display_after_a_stream_reconnect(desk) -> None:
    desk.run(2)
    desk.stream_reconnects()
    desk.run(2)
    assert desk.attached == 0  # 等串流软件改完布局

    desk.run(12)

    assert desk.attached == 1
    assert desk.rect == HOME


def test_window_the_user_dragged_away_stays_there(desk) -> None:
    desk.run(2)
    desk.rect = (10, 10, 1280, 720)
    desk.run(2)
    desk.monitors = [PRIMARY]
    desk.run(15)

    assert desk.rect == (10, 10, 1280, 720)
    assert desk.placed == 0


def test_gives_up_when_the_game_keeps_moving_back(desk) -> None:
    desk.run(2)
    desk.stream_reconnects()
    desk.sticks = False
    desk.run(60)

    assert desk.placed == vdd._RESTORE_MAX_ATTEMPTS


def test_focus_goes_back_to_the_main_screen_on_reconnect(desk) -> None:
    released: list[set[int]] = []
    desk.manager.add_focus_listener(released.append)
    desk.run(2)
    assert released == []

    desk.stream_reconnects()
    desk.run(0.8)
    assert released == [{GAME}]  # 一重连就还，不等窗口放回去

    desk.run(15)
    assert desk.rect == HOME
    assert released[-1] == {GAME} and len(released) >= 2


def test_focus_is_released_when_the_game_hangs_in_front(desk, monkeypatch) -> None:
    released: list[set[int]] = []
    hung = [True]
    monkeypatch.setattr(vdd, "_is_hung_foreground", lambda _hwnd: hung[0])
    desk.manager.add_focus_listener(released.append)
    desk.run(8)
    assert released == []
    desk.run(5)
    assert released == [{GAME}]


def test_launcher_left_open_does_not_keep_the_display(desk, monkeypatch) -> None:
    alive = {7: True, GAME: True}
    names = {70: "games.exe", 220: "g.exe"}
    manager = desk.manager
    manager._managed_windows = {}
    removed: list[object] = []
    monkeypatch.setattr(manager, "_ensure_watchdog", lambda: None)
    monkeypatch.setattr(manager, "remove_display", lambda target: removed.append(target) or {})
    monkeypatch.setattr(vdd, "_is_window_alive", lambda hwnd: alive[hwnd])
    monkeypatch.setattr(vdd, "_is_process_alive", lambda _pid: True)
    monkeypatch.setattr(vdd, "_release_cursor_on_teardown", lambda: None)
    monkeypatch.setattr(vdd, "_is_companion", lambda pid, name: names[pid] != name)

    manager.register_managed_window(7, process_name="g.exe", pid=70)
    assert manager.reconcile_managed_windows()["auto_removed"] is False  # 启动器开着、等游戏

    manager.register_managed_window(GAME, process_name="g.exe", pid=220)
    assert manager.reconcile_managed_windows()["auto_removed"] is False

    alive[GAME] = False
    assert manager.reconcile_managed_windows()["auto_removed"] is True
    assert removed == ["all"]
