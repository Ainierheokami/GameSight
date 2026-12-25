"""别的程序的窗口、用户的鼠标跑到虚拟屏上要送回主屏；游戏自己的不动。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from gamesight import vdd
from gamesight.core import quiet_run
from gamesight.core.logging_service import log_service
from gamesight.core.script_runner import ScriptRunner
from gamesight.stray_windows import DeskWindow, StrayWindows
from gamesight.windowing import MonitorInfo

PRIMARY = MonitorInfo(0, 0, 0, 2512, 1232, True, r"\\.\DISPLAY1", "Zako Display Adapter")
VIRTUAL = MonitorInfo(1, 2512, 0, 1920, 1080, False, r"\\.\DISPLAY2", "Parsec Virtual Display Adapter")
SCREENS = [PRIMARY, VIRTUAL]
GAME, BROWSER = 1, 2


class FakeDesk:
    def __init__(self, *windows: DeskWindow) -> None:
        self.all = {window.hwnd: window for window in windows}
        self.moved: list[int] = []
        self.held = self.stuck = False
        self.mouse = (100, 100)

    def windows(self):
        return list(self.all.values())

    def dragging(self) -> bool:
        return self.held

    def work_area(self, _monitor):
        return (0, 0, 2512, 1180)

    def move(self, hwnd, rect) -> bool:
        self.moved.append(hwnd)
        if self.stuck:
            return False
        old = self.all[hwnd]
        self.all[hwnd] = DeskWindow(hwnd, old.pid, old.program, rect, old.zoomed, old.owner)
        return True

    def cursor(self):
        return self.mouse

    def set_cursor(self, pos) -> None:
        self.mouse = pos


def _browser(rect=(2612, 50, 1200, 800), **more) -> DeskWindow:
    return DeskWindow(BROWSER, 20, "browser.exe", rect, **more)


def test_other_programs_go_back_to_the_main_screen_and_the_game_stays(monkeypatch) -> None:
    logs = []
    monkeypatch.setattr(log_service, "info", lambda _source, text, *_: logs.append(text))
    desk = FakeDesk(
        DeskWindow(GAME, 10, "game.exe", (2512, 0, 1920, 1080)),
        DeskWindow(5, 11, "login.exe", (3000, 300, 400, 300), owner=GAME),
        DeskWindow(6, 12, "launcher.exe", (3000, 300, 900, 600)),
        _browser(),
        DeskWindow(7, 21, "notes.exe", (100, 100, 800, 600)),
    )
    strays = StrayWindows(desk)
    strays.belongs = lambda window: window.program == "launcher.exe"
    assert strays.sweep(SCREENS, [VIRTUAL], {GAME: 10}) == 0  # 先多看一眼
    assert strays.sweep(SCREENS, [VIRTUAL], {GAME: 10}) == 1
    assert desk.moved == [BROWSER] and desk.all[BROWSER].rect == (100, 50, 1200, 800)
    assert strays.sweep(SCREENS, [VIRTUAL], {GAME: 10}) == 0
    assert any("browser.exe" in text for text in logs)


def test_maximized_and_oversized_windows_fit_the_main_screen() -> None:
    desk = FakeDesk(_browser((2504, -8, 1936, 1048), zoomed=True), DeskWindow(3, 30, "wide.exe", (2520, 700, 3000, 1500)))
    StrayWindows(desk).sweep(SCREENS, [VIRTUAL], {}, final=True)
    assert desk.all[BROWSER].rect == (-8, -8, 2528, 1196)
    desk = FakeDesk(DeskWindow(3, 30, "wide.exe", (2520, 10, 1800, 1300)))
    StrayWindows(desk).sweep([PRIMARY, VIRTUAL], [VIRTUAL], {}, final=True)
    x, y, width, height = desk.all[3].rect
    assert (width, height) == (1800, 1180) and x >= 0 and y == 0


def test_no_fight_with_a_drag_and_no_endless_tries() -> None:
    desk = FakeDesk(_browser())
    strays = StrayWindows(desk)
    desk.held = True
    assert strays.sweep(SCREENS, [VIRTUAL], {}, final=True) == 0 and desk.moved == []
    desk.held, desk.stuck = False, True
    for _ in range(20):
        strays.sweep(SCREENS, [VIRTUAL], {})
    assert len(desk.moved) == 5


def test_the_mouse_is_put_back_only_when_it_is_the_users() -> None:
    desk = FakeDesk()
    strays = StrayWindows(desk)
    strays.return_cursor(SCREENS, [VIRTUAL])
    desk.mouse = (3000, 500)
    for _ in range(3):
        assert not strays.return_cursor(SCREENS, [VIRTUAL])
    strays.may_move_cursor = lambda: True
    assert not strays.return_cursor(SCREENS, [VIRTUAL])
    assert strays.return_cursor(SCREENS, [VIRTUAL]) and desk.mouse == (100, 100)


def test_the_display_is_swept_before_it_is_removed(monkeypatch) -> None:
    manager = vdd.ParsecVddManager()
    manager.strays = StrayWindows(desk := FakeDesk(_browser()))
    manager._indices, manager._handle = [0], 1
    order = []
    monkeypatch.setattr(vdd, "list_monitors", lambda: SCREENS)
    monkeypatch.setattr(vdd, "_user_screens", dict)
    monkeypatch.setattr(vdd, "_cursor_position", lambda: None)
    monkeypatch.setattr(vdd, "_close_vdd_handle", lambda _handle: None)
    monkeypatch.setattr(vdd, "_vdd_ioctl", lambda *_: order.append(list(desk.moved)) or 0)
    assert manager.remove_display("all")["removed"]
    assert order[0] == [BROWSER]


@pytest.fixture
def quiet(tmp_path):
    """用户把浏览器也加成了游戏。"""

    game, browser = (SimpleNamespace(id=name, name=name, process_name=f"{name}.exe") for name in ("game", "browser"))
    runner = SimpleNamespace(_step_game=None, _programs=SimpleNamespace(foreground_owner=lambda: browser))
    store = SimpleNamespace(load=lambda: SimpleNamespace(enabled=True))
    mode = quiet_run.QuietMode.__new__(quiet_run.QuietMode)
    mode._runner, mode.store, mode._serving = runner, store, set()
    return mode, runner, game, browser


def test_only_the_game_being_run_is_taken_to_the_virtual_display(quiet, monkeypatch) -> None:
    mode, runner, game, browser = quiet
    monkeypatch.setattr(quiet_run, "managed_windows", lambda _programs: [(GAME, game), (BROWSER, browser)])
    assert mode._game_windows() == []
    runner._step_game = game
    assert mode._game_windows() == [(GAME, game)]
    monkeypatch.setattr(quiet_run.sys, "platform", "win32")
    assert not mode.owns_foreground()  # 用户在用浏览器，不算游戏抢了焦点
    runner._step_game = browser
    assert mode.owns_foreground()


def test_runner_tells_the_guard_what_belongs_to_the_run() -> None:
    runner = ScriptRunner()
    owners = {GAME: SimpleNamespace(id="game"), BROWSER: SimpleNamespace(id="browser")}
    runner._programs = SimpleNamespace(hwnd_owner=owners.get)
    lease = SimpleNamespace(held=False)
    runner._quiet_mode = SimpleNamespace(
        active=True, lease=lease, serves=lambda owner: owner.id == "game", owns_foreground=lambda: False
    )
    strays = StrayWindows(FakeDesk())
    runner.guard_virtual_display(strays)
    assert strays.belongs(DeskWindow(GAME, 1, "", (0, 0, 1, 1))) and not strays.belongs(_browser())
    assert not strays.belongs(DeskWindow(9, 1, "", (0, 0, 1, 1)))
    assert strays.may_move_cursor()
    lease.held = True
    assert not strays.may_move_cursor()
