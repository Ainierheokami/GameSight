"""虚拟屏没了先把游戏藏好：驱动崩溃、改分辨率、主进程没了、反复崩溃、用户自己拿走。"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from gamesight import vdd
from gamesight.core.script_runner import ScriptRunner
from gamesight.shelter import state
from gamesight.shelter.client import Shelter
from gamesight.shelter.guard import Guard, Win
from gamesight.shelter.process import Keeper
from gamesight.vdd_device import CRASHED, NO_RIGHTS, DeviceReset, VddDevice
from gamesight.windowing import MonitorInfo

MAIN = MonitorInfo(0, 0, 0, 2512, 1232, True, "A", "Zako Display Adapter")
PARSEC = MonitorInfo(1, 2512, 0, 1920, 1080, False, "B", "Parsec Virtual Display Adapter")
GAME, PID = 7, 70
FULL = (2512, 0, 1920, 1080)


class FakeDesk:
    def __init__(self) -> None:
        self.time, self.screens, self.dragging = 100.0, [MAIN, PARSEC], False
        self.windows = {GAME: Win(PID, FULL)}

    def now(self) -> float:
        return self.time

    def monitors(self):
        return list(self.screens)

    def window(self, hwnd):
        return self.windows.get(hwnd)

    def move(self, hwnd, rect) -> None:
        self.windows[hwnd].rect = rect

    def hide(self, hwnd) -> None:
        self.windows[hwnd].visible = False

    def show(self, hwnd, rect) -> None:
        self.windows[hwnd].visible, self.windows[hwnd].rect = True, rect

    def user_moving(self) -> bool:
        return self.dragging


def _want(**more) -> dict:
    windows = [{"hwnd": GAME, "pid": PID}]
    return {"armed": True, "programs": ["game.exe"], "windows": windows, "show_seq": 0, "reclaim_seq": 0, **more}


@pytest.fixture
def desk() -> FakeDesk:
    return FakeDesk()


@pytest.fixture
def guard(desk) -> Guard:
    made = Guard(desk)
    made.follow(_want())
    made.check_all()
    return made


def _drop(desk: FakeDesk, main: MonitorInfo = MAIN) -> None:
    """虚拟屏没了，系统把窗口甩到主屏。"""
    desk.windows[GAME].rect = (0, 0, 1531, 720)
    desk.screens = [main]


def test_the_game_is_hidden_at_once_and_put_back_when_the_display_returns(desk, guard) -> None:
    game = desk.windows[GAME]
    game.rect = (0, 0, 1531, 720)
    guard.touch(GAME)  # 事件先到，这时查屏幕还是旧的
    assert not game.visible and guard.json()["hidden"] == [GAME]
    _drop(desk, MonitorInfo(0, 0, 0, 1531, 720, True, "A", "Zako Display Adapter"))
    guard.check_all()
    guard.put_back()
    game.visible = True  # 有什么又把它显示出来了
    guard.touch(GAME)
    assert not game.visible
    desk.screens = [desk.screens[0], MonitorInfo(1, 1531, 0, 1920, 1080, False, "C", PARSEC.adapter_name)]
    guard.put_back()
    assert not game.visible  # 布局刚变，等它稳定
    desk.time += 4
    guard.put_back()
    desk.time += 0.1
    guard.put_back()
    assert game.visible and game.rect == (1531, 0, 1920, 1080)
    assert guard.json()["hidden"] == [] and [item["kind"] for item in guard.events] == ["hide", "back"]
    guard.check_all()
    assert game.visible


def test_a_vanishing_display_hides_the_game_before_it_falls_out(desk, guard) -> None:
    guard.display_going()
    assert not desk.windows[GAME].visible and desk.windows[GAME].rect == FULL
    guard.put_back()
    assert not desk.windows[GAME].visible
    desk.time += 4
    guard.put_back()  # 虚惊一场，屏还在
    assert desk.windows[GAME].visible


def test_new_windows_of_the_game_go_straight_to_the_display(desk, guard) -> None:
    desk.windows[8] = Win(PID, (300, 200, 800, 600), visible=False)  # 还没显示就先挪好
    guard.watch(8, PID)
    guard.touch(8)
    assert desk.windows[8].rect == (2512, 0, 800, 600) and not desk.windows[8].visible


def test_a_window_bigger_than_the_display_while_starting_is_not_hidden_over_and_over(desk) -> None:
    game, guard = desk.windows[GAME], Guard(desk)
    game.rect = (2512, 0, 1920 + 40, 1080 + 60)  # 刚启动，还带着标题栏和边框
    guard.follow(_want())
    guard.check_all()
    desk.time += 10
    for _ in range(6):
        guard.check_all()
        guard.touch(GAME)
        guard.put_back()
        desk.time += 0.1
    assert game.visible and "hide" not in [item["kind"] for item in guard.events]
    game.rect = FULL
    guard.check_all()
    guard.touch(GAME)
    assert game.visible and guard.windows[GAME].home == (0, 0, 1920, 1080)


def test_what_the_user_does_himself_is_left_alone(desk, guard) -> None:
    game = desk.windows[GAME]
    game.rect, desk.dragging = (100, 100, 1920, 1080), True
    guard.touch(GAME)
    assert game.visible and game.rect[0] == 100 and guard.json()["released"] == [GAME]
    desk.dragging = False
    guard.check_all()
    assert game.rect[0] == 100
    guard.follow(_want(reclaim_seq=1))  # 脚本要继续了
    guard.check_all()
    assert game.rect == FULL


@pytest.mark.parametrize("change", [{"show_seq": 1}, {"armed": False}])
def test_a_hidden_game_can_always_be_found_again(desk, guard, change) -> None:
    _drop(desk)
    guard.touch(GAME)
    assert not desk.windows[GAME].visible
    guard.follow(_want(**change))
    game = desk.windows[GAME]
    assert game.visible and game.rect[0] >= 0 and game.rect[0] + game.rect[2] <= MAIN.width
    guard.check_all()
    assert game.visible


def test_windows_nobody_asked_to_guard_are_never_touched(desk) -> None:
    guard = Guard(desk)
    guard.follow(_want(armed=False))
    _drop(desk)
    guard.touch(GAME)
    guard.check_all()
    assert desk.windows[GAME].visible
    desk.windows[9] = Win(90, (0, 0, 800, 600))
    guard.touch(9)
    assert desk.windows[9].visible


# ---- 主进程没了 ----


class FakeManager:
    problem = ""

    def __init__(self) -> None:
        self.calls: list = []
        self.indices = [0]

    def display_state(self):
        return {"indices": self.indices, "mode": [1920, 1080, 60], "devices": {}}

    def adopt(self, display, windows) -> bool:
        self.calls.append(("adopt", display["indices"], windows))
        return True

    def let_go(self) -> None:
        self.calls.append("let_go")

    def close(self) -> None:
        self.calls.append("close")

    def managed_windows(self):
        return [SimpleNamespace(hwnd=GAME, pid=PID)]


def test_the_guard_takes_over_when_the_main_process_dies_and_gives_it_back(tmp_path, desk, monkeypatch) -> None:
    living = {"pid": 1, "started": 1}
    monkeypatch.setattr(state, "alive", lambda process: process == living)
    display = {"indices": [0], "mode": [1920, 1080, 60], "devices": {}}
    state.write(tmp_path / state.WANT, _want(main=living, display=display))
    keeper = Keeper(tmp_path, Guard(desk), FakeManager())
    keeper.tick()
    assert keeper.owner == "main" and keeper.manager.calls == []
    state.write(tmp_path / state.WANT, _want(main={"pid": 2, "started": 9}, display=display))
    keeper.tick()
    keeper.tick()
    keeper.publish()
    assert keeper.manager.calls == [("adopt", [0], [(GAME, PID)])]
    assert state.Reader(tmp_path / state.HAVE).read()["owner"] == "guard"
    state.write(tmp_path / state.WANT, _want(main=living, display=display))
    keeper.tick()
    assert keeper.owner == "main" and keeper.manager.calls[-1] == "let_go"


def test_the_guard_leaves_nothing_behind_when_the_game_quits(tmp_path, desk, monkeypatch) -> None:
    monkeypatch.setattr(state, "alive", lambda _process: False)
    state.write(tmp_path / state.WANT, _want(main={}, windows=[{"hwnd": GAME, "pid": PID}], display={"indices": [0]}))
    keeper = Keeper(tmp_path, Guard(desk), FakeManager())
    keeper.tick()
    desk.windows.clear()
    state.write(tmp_path / state.WANT, _want(main={}, windows=[], display={"indices": [0]}))
    keeper.tick()
    desk.time += 30
    keeper.tick()
    assert not keeper.finished  # 游戏可能正在重建窗口
    desk.time += 60
    keeper.tick()
    assert keeper.finished and keeper.manager.calls[-1] == "close"


def _shelter(tmp_path, manager, **more) -> tuple[Shelter, dict]:
    seen = {"armed": True, "started": 0, "released": 0}

    def start(_folder) -> None:
        seen["started"] += 1

    def released() -> None:
        seen["released"] += 1

    made = Shelter(
        tmp_path, manager, armed=lambda: seen["armed"], programs=lambda: ["game.exe"], released=released, start=start, **more
    )
    return made, seen


def test_the_main_side_starts_a_guard_and_hears_from_it(tmp_path) -> None:
    clock = [0.0]
    shelter, seen = _shelter(tmp_path, FakeManager(), clock=lambda: clock[0])
    shelter.tick()
    shelter.tick()
    assert seen["started"] == 1
    want = state.Reader(tmp_path / state.WANT).read()
    assert want["armed"] and want["windows"] == [{"hwnd": GAME, "pid": PID}] and want["programs"] == ["game.exe"]
    have = {"guard": state.me(), "owner": "main", "hidden": [GAME], "released": [], "windows": [], "events": []}
    state.write(tmp_path / state.HAVE, have)
    shelter.tick()
    clock[0] += 5
    assert shelter.hidden() and shelter.json()["seconds"] == 5
    state.write(tmp_path / state.HAVE, {**have, "hidden": [], "released": [GAME]})
    shelter.tick()
    shelter.tick()
    assert seen["released"] == 1 and not shelter.hidden()
    shelter.reclaim()
    assert state.Reader(tmp_path / state.WANT).read()["reclaim_seq"] == 1
    state.write(tmp_path / state.HAVE, {**have, "guard": {"pid": os.getpid(), "started": -5}})
    assert not shelter.hidden()  # 守护进程已经没了，留下的旧文件不算


def test_leaving_keeps_the_display_only_while_a_game_is_on_it(tmp_path) -> None:
    manager = FakeManager()
    shelter, seen = _shelter(tmp_path, manager)
    shelter.tick()
    assert not shelter.leave()  # 守护进程没起来，按老办法拔屏
    shelter, seen = _shelter(tmp_path, manager)
    state.write(tmp_path / state.HAVE, {"guard": state.me(), "windows": [{"hwnd": GAME, "pid": PID}]})
    shelter.tick()
    assert shelter.leave() and manager.calls == ["let_go"]
    manager.managed_windows = lambda: []
    shelter.tick()
    assert state.Reader(tmp_path / state.WANT).read()["windows"]  # 走了以后不再改
    again, _seen = _shelter(tmp_path, manager)
    assert again.take_back() and manager.calls[-1] == ("adopt", [0], [(GAME, PID)])


# ---- 脚本停下等 ----


def _runner(monkeypatch, hidden) -> ScriptRunner:
    runner = ScriptRunner()
    shelter = SimpleNamespace(hidden=hidden, json=lambda: {"problem": "驱动停了"})
    runner._quiet_mode = SimpleNamespace(shelter=shelter)
    runner._current_status.is_running = True
    return runner


def test_the_script_waits_while_the_game_is_hidden_and_its_clock_stops(monkeypatch) -> None:
    looks = iter([True, True, True, False])
    runner = _runner(monkeypatch, lambda: next(looks, False))
    before = runner._active_clock()
    assert runner._wait_if_paused()
    assert runner._user_wait_seconds > 0 and runner._active_clock() - before < 0.1
    assert not runner._wait_while_sheltered()


def test_a_display_that_stays_away_is_reported_once(monkeypatch) -> None:
    from gamesight.core import script_runner

    monkeypatch.setattr(script_runner, "_SHELTER_HELP_SECONDS", 0.0)
    looks = iter([True] * 5)
    runner, told = _runner(monkeypatch, lambda: next(looks, False)), []
    monkeypatch.setattr(runner, "_ask_about_display", lambda reason, _over: told.append(reason))
    assert runner._wait_while_sheltered()
    assert len(told) == 1 and "驱动停了" in told[0] and "进度没丢" in told[0]


def test_taking_the_game_out_pauses_the_run(monkeypatch) -> None:
    runner = _runner(monkeypatch, lambda: False)
    runner._quiet_mode.active = True
    reclaimed = []
    runner._quiet_mode.shelter.reclaim = lambda: reclaimed.append(1)
    runner._game_taken_out()
    assert runner._current_status.is_paused
    assert runner.resume() and reclaimed == [1]


# ---- 驱动崩溃后重启设备 ----


def test_only_a_confirmed_crash_restarts_the_device_and_only_a_few_times() -> None:
    clock, device, restarts = [0.0], [VddDevice("X", CRASHED)], []
    reset = DeviceReset(find=lambda: device, restart=lambda item: restarts.append(item.instance_id), elevated=lambda: True, clock=lambda: clock[0])
    assert reset.step(1) == "" and restarts == []
    reset.step(6)
    reset.step(7)
    assert restarts == ["X"]
    for _ in range(20):
        clock[0] += 61
        text = reset.step(100)
    assert len(restarts) == 3 and "先不再试" in text
    device[0] = VddDevice("X", 22)  # 用户自己停用的
    assert "代码 22" in reset.step(100) and len(restarts) == 3
    device[0] = VddDevice("X", 0)
    assert [reset.healthy() for _ in range(3)] == [False, False, True]


def test_a_driver_found_crashed_at_start_is_restarted_first() -> None:
    clock, device, restarts = [0.0], [VddDevice("X", CRASHED)], []

    def restart(item) -> None:
        restarts.append(item.instance_id)
        device[0] = VddDevice("X", 0)

    def later(seconds: float) -> None:
        clock[0] += seconds

    reset = DeviceReset(find=lambda: device, restart=restart, elevated=lambda: True, clock=lambda: clock[0])
    assert reset.wake(lambda: not device[0].problem, sleep=later) == "" and restarts == ["X"]
    assert reset.wake(lambda: False, sleep=later) and restarts == ["X"]  # 没崩溃就不重启
    device[0] = VddDevice("X", CRASHED)
    denied = DeviceReset(find=lambda: device, restart=restarts.append, elevated=lambda: False, clock=lambda: clock[0])
    assert denied.wake(lambda: False, sleep=later) == NO_RIGHTS and restarts == ["X"]


def test_no_rights_or_no_certainty_means_no_restart() -> None:
    restarts = []
    find = [[VddDevice("X", CRASHED)], [VddDevice("X", CRASHED), VddDevice("Y", CRASHED)], []]
    assert DeviceReset(find=lambda: find[0], restart=restarts.append, elevated=lambda: False).step(9) == NO_RIGHTS
    assert "不止一个" in DeviceReset(find=lambda: find[1], restart=restarts.append, elevated=lambda: True).step(9)
    assert "找不到" in DeviceReset(find=lambda: find[2], restart=restarts.append, elevated=lambda: True).step(9)
    assert restarts == []


def test_repeated_crashes_are_rebuilt_less_and_less_often(monkeypatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(vdd.time, "monotonic", lambda: clock[0])
    manager = vdd.ParsecVddManager()
    manager._lost_at = 1000.0
    assert not manager._waiting_to_rebuild()
    manager._rebuilt_at = [990.0]
    assert manager._waiting_to_rebuild() and "10 秒" in manager.problem
    clock[0] += 11
    assert not manager._waiting_to_rebuild()
    manager._rebuilt_at = [990.0] * 5
    clock[0] += 600
    assert manager._waiting_to_rebuild() and "先不再重建" in manager.problem
    manager.try_again()
    assert not manager._waiting_to_rebuild()


def test_a_display_can_change_hands_without_being_removed(monkeypatch) -> None:
    codes = []
    monkeypatch.setattr(vdd, "find_parsec_vdd_device_paths", lambda: ["vdd"])
    monkeypatch.setattr(vdd, "_open_vdd_handle", lambda _path: 5)
    monkeypatch.setattr(vdd, "_close_vdd_handle", lambda _handle: None)
    monkeypatch.setattr(vdd, "_vdd_ioctl", lambda _h, code, *_a, **_k: codes.append(code) or 0)
    monkeypatch.setattr(vdd, "list_monitors", lambda: [MAIN, PARSEC])
    first, second = vdd.ParsecVddManager(), vdd.ParsecVddManager()
    for manager in (first, second):
        monkeypatch.setattr(manager, "_ensure_heartbeat", lambda: None)
        monkeypatch.setattr(manager, "_ensure_watchdog", lambda: None)
    first._indices, first._handle, first._managed_devices = [2], 5, {2: {"b"}}
    kept = first.display_state()
    first.let_go()
    assert second.adopt(kept, [(GAME, PID)])
    assert second._indices == [2] and [item.hwnd for item in second.managed_windows()] == [GAME]
    assert vdd._VDD_IOCTL_REMOVE not in codes and first._indices == []
