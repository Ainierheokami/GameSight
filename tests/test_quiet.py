"""安静模式：用假桌面走一遍借焦点、还焦点、被打断、等用户停手。"""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from gamesight.core import quiet_run, script_runner
from gamesight.core.run_reports import RunOptions, run_reports
from gamesight.core.script_runner import ScriptRunner
from gamesight.input import quiet
from gamesight.input.quiet import HookEvent, InputAbandoned, InputCancelled, InputInterrupted, InputWaitTimeout, QuietSettingsStore
from gamesight.input.sendinput import OWN_INPUT_TAG
from gamesight.profiles import ScriptProfile
from gamesight.web import app as web_app

GAME, WORK, OTHER = 22, 77, 88
GAME_AREA = (2000, 0, 1920, 1080)
HOME = (500, 400)


class FakeDesktop:
    """时钟只在 sleep 时走；看守线程用“每次 sleep 和用户输入后看一眼”代替。"""

    def __init__(self, *, hook: bool = True) -> None:
        self.time = 1000.0
        self.front = WORK
        self.pos = HOME
        self.last_input = 0.0
        self.hook_works = hook
        self.hook_silent = False
        self.callback: Callable[[HookEvent], None] | None = None
        self.tick: Callable[[], bool] | None = None
        self.plan: list[tuple[float, Callable[[], None]]] = []
        self.alive = {GAME, WORK, OTHER}
        self.hung: set[int] = set()
        self.fullscreen = self.pressed = self.locked = False
        self.stuck_focus = False
        self.unclipped = 0
        self.activated: list[tuple[int, bool]] = []

    # 发生的事
    def at(self, seconds: float, action: Callable[[], None]) -> None:
        self.plan.append((self.time + seconds, action))

    def user(self, pos: tuple[int, int] | None = None, tag: int = 0) -> None:
        self.last_input = self.time
        if pos is not None:
            self.pos = pos
        if self.callback:
            self.callback(HookEvent(tag, pos))
        self._look()

    def own(self, pos: tuple[int, int] | None = None) -> None:
        self.last_input = self.time
        if pos is not None:
            self.pos = pos
        if self.callback and not self.hook_silent:
            self.callback(HookEvent(OWN_INPUT_TAG, pos))

    def _look(self) -> None:
        if self.tick and not self.tick():
            self.tick = None

    # QuietDesktop
    def now(self) -> float:
        return self.time

    def sleep(self, seconds: float) -> None:
        self.time += max(seconds, 0.001)
        due = [item for item in self.plan if item[0] <= self.time]
        self.plan = [item for item in self.plan if item[0] > self.time]
        for _, action in due:
            action()
        self._look()

    def last_input_at(self) -> float:
        return self.last_input

    def input_ready(self) -> bool:
        return not self.locked

    def foreground(self) -> int:
        return self.front

    def foreground_is_fullscreen(self) -> bool:
        return self.fullscreen

    def anything_pressed(self) -> bool:
        return self.pressed

    def cursor(self) -> tuple[int, int]:
        return self.pos

    def set_cursor(self, pos: tuple[int, int]) -> None:
        self.pos = pos

    def release_clip(self) -> None:
        self.unclipped += 1

    def is_window(self, hwnd: int) -> bool:
        return hwnd in self.alive

    def is_hung(self, hwnd: int) -> bool:
        return hwnd in self.hung

    def unminimize(self, _hwnd: int) -> None: ...

    def activate(self, hwnd: int, *, may_attach: bool) -> bool:
        self.activated.append((hwnd, may_attach))
        if hwnd == GAME and self.stuck_focus:
            return False
        self.front = hwnd
        return True

    def drain(self, _hwnd: int) -> None: ...

    def window_centers(self, _hwnd: int) -> list[tuple[int, int]]:
        return [(2960, 540)]

    def screen_area(self, _hwnd: int) -> tuple[int, int, int, int]:
        return GAME_AREA

    def start_hook(self, callback):
        if not self.hook_works:
            return None
        self.callback = callback

        def stop() -> None:
            self.callback = None

        return stop

    def start_watch(self, tick, _kick) -> None:
        self.tick = tick


class FakeKeys:
    """记录发出的键鼠和当时的前台窗口；``then`` 在某一下之后插入用户动作。"""

    def __init__(self, desktop: FakeDesktop) -> None:
        self.desktop = desktop
        self.calls: list[tuple[str, object, int]] = []
        self.then: dict[int, Callable[[], None]] = {}

    def _send(self, name: str, value: object, pos: tuple[int, int] | None = None) -> None:
        self.calls.append((name, value, self.desktop.front))
        self.desktop.own(pos)
        action = self.then.pop(len(self.calls), None)
        if action:
            action()

    def key_down(self, code): self._send("key_down", code)
    def key_up(self, code): self._send("key_up", code)
    def mouse_down(self, button): self._send("mouse_down", button)
    def mouse_up(self, button): self._send("mouse_up", button)
    def move_to(self, x, y): self._send("move_to", (x, y), (x, y))
    def move_relative(self, dx, dy): self._send("move_relative", (dx, dy))
    def scroll(self, dx, dy): self._send("scroll", (dx, dy))
    def type_text(self, text): self._send("type_text", text)

    def names(self) -> list[str]:
        return [name for name, *_ in self.calls]


class Rig:
    def __init__(self, tmp_path, monkeypatch, **options) -> None:
        self.desktop = FakeDesktop(**options)
        self.store = QuietSettingsStore(tmp_path / "quiet.json")
        self.keys = FakeKeys(self.desktop)
        self.runner = ScriptRunner(quiet_settings=self.store, quiet_desktop=self.desktop)
        self.runner._controller = self.keys
        self.runner._current_status.captured_hwnd = GAME
        self.placed: list[int] = []
        monkeypatch.setattr(self.runner, "_place_input_window", self.placed.append)
        monkeypatch.setattr(quiet_run, "display_problem", lambda: "")
        monkeypatch.setattr(quiet_run.GameWindowKeeper, "start", lambda _self: None)
        monkeypatch.setattr(script_runner, "_capture_error_snapshot", lambda *_: None)
        self.lease = self.runner._quiet_mode.lease

    def script(self, *steps: str, **options) -> bool:
        # 开始运行会清掉状态里的窗口，正常由 wait_window 绑定
        self.runner._capture_manager = SimpleNamespace(selected=SimpleNamespace(hwnd=GAME))
        return self.runner.run_script(ScriptProfile("s", "", "S", steps=steps), **options)

    def assert_given_back(self) -> None:
        assert self.desktop.front != GAME
        assert not self.lease.held
        assert self.desktop.callback is None
        assert self.lease._down == [] and not self.runner._held_scan_codes and not self.runner._held_mouse_buttons
        pressed: list[object] = []
        for name, value, _front in self.keys.calls:
            if name in {"key_down", "mouse_down"}:
                pressed.append(value)
            elif name in {"key_up", "mouse_up"}:
                pressed.remove(value)
        assert pressed == []


@pytest.fixture
def rig(tmp_path, monkeypatch) -> Rig:
    return Rig(tmp_path, monkeypatch)


def test_a_click_borrows_focus_and_gives_everything_back(rig) -> None:
    assert rig.script('click(x=2100, y=300)') is True
    assert rig.keys.names() == ["move_to", "mouse_down", "mouse_up"]
    assert {front for *_, front in rig.keys.calls} == {GAME}
    rig.assert_given_back()
    assert rig.desktop.front == WORK and rig.desktop.pos == HOME
    assert rig.desktop.unclipped >= 1
    assert (GAME, True) in rig.desktop.activated
    assert (WORK, False) in rig.desktop.activated  # 前台是游戏时绝不关联它的输入队列
    assert rig.runner.quiet_waited_seconds() == 0


def test_mouse_stays_where_it_was_left_when_not_restoring(rig) -> None:
    rig.store.save(quiet.QuietSettings(restore_mouse=False))
    rig.script('click(x=2100, y=300)')
    assert rig.desktop.front == WORK and rig.desktop.pos == (2100, 300)


def test_scrolling_after_a_separate_move_happens_where_the_script_put_the_mouse(rig) -> None:
    runner = rig.runner
    runner.execute_step("input_move(x=2100, y=300)")
    rig.desktop.sleep(quiet.HANDOVER_GRACE_SECONDS + 0.1)
    assert rig.desktop.pos == HOME  # 中间鼠标还给了用户
    runner.execute_step("input_scroll(dy=-3)")
    assert rig.keys.names() == ["move_to", "move_to", "scroll"]
    assert rig.keys.calls[1][1] == (2100, 300)


@pytest.mark.parametrize("tag", [0, 12345], ids=["键鼠", "串流注入"])
def test_waits_until_the_user_stops(rig, tag) -> None:
    desktop = rig.desktop
    desktop.last_input = desktop.time - 1
    for second in range(1, 6):
        desktop.at(second, lambda: desktop.user(tag=tag))
    begun = desktop.time
    assert rig.script('press_scan_codes(scan_code="F")') is True
    assert rig.keys.names() == ["key_down", "key_up"]
    assert desktop.time - begun >= 13  # 最后一次输入在第 5 秒，再空 8 秒
    assert 12 <= rig.runner.quiet_waited_seconds() <= 14
    assert rig.runner.get_status().json()["quiet"] == {
        "enabled": True, "waiting": False, "reason": "", "waited_seconds": round(rig.runner.quiet_waited_seconds(), 1)
    }


def test_own_input_is_not_mistaken_for_the_user(rig) -> None:
    rig.script(*['press_scan_codes(scan_code="F")', "sleep(seconds=0.01)"] * 5)
    assert rig.keys.names() == ["key_down", "key_up"] * 5
    assert rig.runner.quiet_waited_seconds() == 0


@pytest.mark.parametrize("hook", [True, False], ids=["钩子", "没有钩子"])
def test_user_input_midway_releases_keys_and_retries(tmp_path, monkeypatch, hook) -> None:
    rig = Rig(tmp_path, monkeypatch, hook=hook)
    seen: list[tuple[int, list[str]]] = []

    def user_types() -> None:
        rig.desktop.time += 0.1
        rig.desktop.user()
        seen.append((rig.desktop.front, rig.keys.names()))

    rig.keys.then[1] = user_types  # Ctrl 按下之后、C 按下之前
    assert rig.script('press_chord(keys="Ctrl+C")') is True
    # 马上松开并还了焦点，松开时焦点还在游戏上
    assert seen == [(WORK, ["key_down", "key_up"])]
    assert rig.keys.calls[1] == ("key_up", 29, GAME)
    # 等停手后整个组合键重来
    assert rig.keys.names()[2:] == ["key_down", "key_down", "key_up", "key_up"]
    assert rig.runner.quiet_waited_seconds() >= 7.5
    rig.assert_given_back()


def test_a_click_that_already_went_out_is_not_repeated(rig) -> None:
    rig.keys.then[2] = rig.desktop.user
    assert rig.script('click(x=2100, y=300)') is True
    assert rig.keys.names() == ["move_to", "mouse_down", "mouse_up"]
    rig.assert_given_back()


def test_typing_continues_with_the_rest(rig) -> None:
    rig.keys.then[2] = rig.desktop.user
    assert rig.script('type_text(text="abcd")') is True
    assert "".join(value for name, value, _ in rig.keys.calls if name == "type_text") == "abcd"
    assert {front for *_, front in rig.keys.calls} == {GAME}


def test_turning_the_camera_continues_with_the_rest(rig) -> None:
    rig.keys.then[2] = rig.desktop.user
    assert rig.script("input_move_rel(dx=100, dy=-30, steps=4, interval_seconds=0)") is True
    moves = [value for name, value, _ in rig.keys.calls if name == "move_relative"]
    assert (sum(x for x, _ in moves), sum(y for _, y in moves)) == (100, -30)


def test_key_held_across_steps_is_pressed_again_after_a_break(rig) -> None:
    rig.keys.then[1] = lambda: None

    def user_during_sleep() -> None:
        assert rig.lease.held  # 按着键时焦点一直借着
        rig.desktop.user()
        assert rig.desktop.front == WORK

    monkey = rig.runner._perform_step_once

    def step(expr, *args):
        if expr.startswith("sleep"):
            user_during_sleep()
            return True
        return monkey(expr, *args)

    rig.runner._perform_step_once = step
    assert rig.script(
        'input_key_down(scan_code="Alt")', "sleep(seconds=1)", 'press_scan_codes(scan_code="F")', 'input_key_up(scan_code="Alt")'
    ) is True
    assert [(name, value) for name, value, _ in rig.keys.calls] == [
        ("key_down", 56), ("key_up", 56), ("key_down", 56), ("key_down", 33), ("key_up", 33), ("key_up", 56)
    ]
    rig.assert_given_back()


def test_an_interrupted_drag_fails_instead_of_dropping_somewhere_else(rig) -> None:
    rig.keys.then[1] = rig.desktop.user
    assert rig.script('input_mouse_down(button="left")', "input_move(x=2200, y=10)", 'input_mouse_up(button="left")') is False
    assert "拖动" in rig.runner.get_status().error_message
    assert rig.keys.names() == ["mouse_down", "mouse_up"]
    rig.assert_given_back()


def test_mouse_jitter_and_game_recentering_are_ignored(rig) -> None:
    def noise() -> None:
        rig.desktop.user(pos=(2101, 301))
        rig.desktop.user(pos=(2960, 540))
        assert rig.lease.held

    rig.keys.then[2] = noise
    rig.script('click(x=2100, y=300)')
    assert rig.lease.monitor.user_at < rig.desktop.time - 100

    rig.keys.then[5] = lambda: rig.desktop.user(pos=(2140, 300))
    rig.script('click(x=2100, y=300)')
    assert rig.lease.monitor.user_at > rig.desktop.time - 100


def test_dead_hook_falls_back_to_input_times(rig) -> None:
    rig.desktop.hook_silent = True
    with rig.runner.input_session("tap") as session:
        controller = rig.runner._get_controller()
        controller.key_down(33)
        rig.desktop.sleep(0.4)
        assert rig.lease.held and not rig.lease.monitor.hook_live
        controller.key_up(33)
        rig.desktop.sleep(0.2)
        assert rig.lease.held
        rig.desktop.user()
        assert not rig.lease.held and rig.lease.interrupted()
        with pytest.raises(InputInterrupted):
            controller.key_down(33)
    assert session.waited == 0


def test_user_clicking_elsewhere_is_left_alone(rig) -> None:
    def click_other() -> None:
        rig.desktop.front, rig.desktop.pos = OTHER, (30, 30)
        rig.desktop.user(pos=(30, 30))

    rig.keys.then[2] = click_other
    rig.script('click(x=2100, y=300)')
    assert rig.desktop.front == OTHER and rig.desktop.pos == (30, 30)
    assert WORK not in [hwnd for hwnd, _ in rig.desktop.activated]
    rig.assert_given_back()


def test_a_popup_stealing_focus_stops_the_input(rig) -> None:
    rig.keys.then[1] = lambda: setattr(rig.desktop, "front", OTHER)
    assert rig.script('press_chord(keys="Ctrl+C")') is True
    assert [front for name, _, front in rig.keys.calls if name == "key_down"] == [GAME] * 3


@pytest.mark.parametrize(
    ("condition", "reason"),
    [("fullscreen", "前台是用户的全屏程序"), ("pressed", "用户正按着键盘或鼠标"), ("locked", "电脑锁屏了，或正在弹系统确认框")],
)
def test_other_reasons_to_wait(rig, condition, reason) -> None:
    desktop = rig.desktop
    desktop.last_input = desktop.time - 30
    setattr(desktop, condition, True)
    states: list[dict] = []
    desktop.at(3, lambda: states.append(rig.runner.get_status().json()["quiet"]))
    desktop.at(5, lambda: setattr(desktop, condition, False))
    assert rig.script('press_scan_codes(scan_code="F")') is True
    assert states[0]["waiting"] is True and states[0]["reason"] == reason and states[0]["waited_seconds"] > 2
    assert rig.keys.names() == ["key_down", "key_up"]


def test_gives_up_after_max_wait_without_touching_anything(rig) -> None:
    rig.store.save(quiet.QuietSettings(max_wait_seconds=60))
    rig.desktop.fullscreen = True
    begun = rig.desktop.time
    assert rig.script('press_scan_codes(scan_code="F")') is False
    assert 60 <= rig.desktop.time - begun <= 62
    assert "没有强行抢焦点" in rig.runner.get_status().error_message
    assert rig.keys.calls == [] and rig.desktop.activated == []
    # 同一次运行里后面的步骤不再各等一遍
    with pytest.raises(InputWaitTimeout), rig.runner.input_session():
        pass
    begun = rig.desktop.time
    with pytest.raises(InputWaitTimeout), rig.runner.input_session():
        pass
    assert rig.desktop.time - begun <= 15


def test_constant_interruptions_do_not_flap_forever(rig) -> None:
    original = rig.keys._send

    def always_disturbed(name, value, pos=None):
        original(name, value, pos)
        if name == "move_to":
            rig.desktop.user()

    rig.keys._send = always_disturbed
    assert rig.script('click(x=2100, y=300)') is False
    assert "打断" in rig.runner.get_status().error_message
    assert "mouse_down" not in rig.keys.names()
    rig.assert_given_back()


def test_stop_while_waiting_takes_effect_at_once(rig) -> None:
    rig.desktop.fullscreen = True
    stopped_at: list[float] = []

    def stop() -> None:
        stopped_at.append(rig.desktop.time)
        rig.runner.stop()

    rig.desktop.at(20, stop)
    assert rig.script('press_scan_codes(scan_code="F")') is False
    assert rig.desktop.time - stopped_at[0] < 0.2
    status = rig.runner.get_status()
    assert status.status == "stopped" and status.script_outcomes[-1]["outcome"] == "stopped"
    assert rig.keys.calls == []


def test_stop_while_a_key_is_down_gives_everything_back(rig) -> None:
    rig.keys.then[1] = rig.runner.stop
    rig.script('press_chord(keys="Ctrl+C")')
    assert rig.keys.names() == ["key_down", "key_up"]
    rig.assert_given_back()
    assert rig.desktop.front == WORK


@pytest.mark.parametrize("fault", ["send", "give_up_key"])
def test_errors_still_give_focus_back(rig, fault) -> None:
    def fail(*_args) -> None:
        raise OSError("发送失败")

    if fault == "send":
        rig.keys.mouse_down = fail
    else:
        rig.keys.mouse_up = fail
    rig.script('click(x=2100, y=300)')
    assert rig.desktop.front == WORK and rig.desktop.pos == HOME and not rig.lease.held
    assert rig.desktop.callback is None


def test_game_crashing_midway_returns_mouse_and_focus(rig) -> None:
    def crash() -> None:
        rig.desktop.alive.discard(GAME)
        rig.desktop.front = 0

    rig.keys.then[2] = crash
    rig.script('click(x=2100, y=300)')
    assert rig.desktop.front == WORK and rig.desktop.pos == HOME
    assert not rig.lease.held


def test_sessions_nest_and_hold_focus_until_the_outer_one_ends(rig) -> None:
    runner = rig.runner
    with runner.input_session("tap", "外层"):
        with runner.input_session("tap", "里层"):
            assert rig.desktop.front == GAME
        rig.desktop.sleep(3)
        assert rig.desktop.front == GAME
        runner.execute_step('press_scan_codes(scan_code="F")')
    rig.desktop.sleep(quiet.HANDOVER_GRACE_SECONDS + 0.1)
    assert rig.desktop.front == WORK
    assert [hwnd for hwnd, _ in rig.desktop.activated] == [GAME, WORK]


def test_steps_inside_an_interrupted_session_carry_on_but_raw_input_does_not(rig) -> None:
    runner = rig.runner
    with pytest.raises(InputInterrupted), runner.input_session("burst"):
        rig.desktop.user()
        assert rig.desktop.front == WORK
        assert runner.execute_step('press_scan_codes(scan_code="F")') is True
        assert rig.desktop.front == GAME
        runner._get_controller().key_down(1)
    assert rig.keys.names() == ["key_down", "key_up"]


def test_burst_needs_a_longer_pause_first(rig) -> None:
    rig.desktop.last_input = rig.desktop.time - 9
    with rig.runner.input_session("tap") as session:
        assert session.waited == 0
    with rig.runner.input_session("burst") as session:
        assert session.waited == 0  # 焦点还借着，不用重新等
    rig.desktop.sleep(1)
    with rig.runner.input_session("burst") as session:
        assert 8 <= session.waited <= 11


def test_input_outside_a_session_is_refused(rig) -> None:
    with pytest.raises(RuntimeError, match="input_session"):
        rig.runner._get_controller().key_down(1)
    assert rig.keys.calls == []


def test_position_found_before_a_long_wait_is_looked_up_again(rig, monkeypatch) -> None:
    from gamesight.core.contracts import Rect

    rig.desktop.last_input = rig.desktop.time - 1
    looks: list[float] = []
    frame = SimpleNamespace(shape=(1080, 1920, 3))
    monkeypatch.setattr(rig.runner, "_latest_match_frame", lambda: (frame, None, (2000, 0)))

    def look(_frame):
        looks.append(rig.desktop.time)
        box = Rect(100 * len(looks), 100, 10, 10)
        return SimpleNamespace(box=box, line=SimpleNamespace(text="领取", score=0.9)), [], None

    monkeypatch.setattr(rig.runner, "_read_text_step", lambda *_: ("领取", look))
    assert rig.script('find_text(text="领取")') is True
    assert len(looks) == 2 and looks[1] - looks[0] > 5
    assert rig.keys.calls[0][:2] == ("move_to", (2205, 105))


def test_hung_or_unreachable_game_is_reported(rig) -> None:
    rig.desktop.hung.add(GAME)
    assert rig.script('press_scan_codes(scan_code="F")') is False
    assert "没有响应" in rig.runner.get_status().error_message
    rig.desktop.hung.clear()
    rig.desktop.stuck_focus = True
    assert rig.script('press_scan_codes(scan_code="F")') is False
    assert "切不到游戏窗口" in rig.runner.get_status().error_message
    assert rig.keys.calls == []
    assert rig.desktop.front == WORK


def test_stream_reconnect_gives_way_and_restarts_the_count(rig) -> None:
    rig.keys.then[1] = lambda: rig.runner.quiet_give_way("串流重连")
    begun = rig.desktop.time
    assert rig.script('press_chord(keys="Ctrl+C")') is True
    assert rig.desktop.time - begun >= 8
    rig.assert_given_back()


def test_without_a_virtual_display_nothing_starts(rig, monkeypatch) -> None:
    monkeypatch.setattr(quiet_run, "display_problem", lambda: quiet_run.NO_DISPLAY)
    assert rig.runner.quiet_problem() == quiet_run.NO_DISPLAY
    assert rig.script('press_scan_codes(scan_code="F")') is False
    status = rig.runner.get_status()
    assert status.status == "failed" and "虚拟屏" in status.error_message
    assert rig.keys.calls == [] and rig.desktop.activated == []
    # 单次关掉安静模式就照旧跑，不经过借用
    assert rig.runner.quiet_problem(False) == ""
    assert rig.script('press_scan_codes(scan_code="F")', options=RunOptions(quiet=False)) is True
    assert rig.keys.names() == ["key_down", "key_up"] and rig.desktop.activated == []


def test_a_game_that_cannot_be_moved_is_not_operated(tmp_path, monkeypatch) -> None:
    rig = Rig(tmp_path, monkeypatch)
    monkeypatch.undo()
    monkeypatch.setattr(quiet_run, "display_problem", lambda: "")
    monkeypatch.setattr(quiet_run.GameWindowKeeper, "start", lambda _self: None)
    monkeypatch.setattr(quiet_run, "on_game_monitor", lambda _hwnd: False)
    monkeypatch.setattr(script_runner, "_ensure_input_access", lambda _hwnd: None)
    monkeypatch.setattr(rig.runner, "_ensure_window_on_virtual_display", lambda *_a, **_k: None)
    assert rig.script('press_scan_codes(scan_code="F")') is False
    assert "虚拟屏" in rig.runner.get_status().error_message
    assert rig.keys.calls == [] and rig.desktop.activated == []


def test_quiet_never_uses_a_real_second_monitor(monkeypatch) -> None:
    from gamesight import windowing

    monitors = [
        windowing.MonitorInfo(0, 0, 0, 1920, 1080, True, "A", "NVIDIA"),
        windowing.MonitorInfo(1, 1920, 0, 1920, 1080, False, "B", "NVIDIA"),
        windowing.MonitorInfo(2, 3840, 0, 1920, 1080, False, "C", "Zako Display Adapter"),
    ]
    monkeypatch.setattr(windowing, "list_monitors", lambda: list(monitors))
    assert quiet_run.game_monitors() == []
    monitors.append(windowing.MonitorInfo(3, 5760, 0, 1920, 1080, False, "D", "Parsec Virtual Display Adapter"))
    assert [m.device_name for m in quiet_run.game_monitors()] == ["D"]


def _keeper(rig, windows, on_display, settled=lambda: True):
    placed: list[int] = []

    def place(hwnd, _game):
        placed.append(hwnd)

    keeper = quiet_run.GameWindowKeeper(
        rig.lease, rig.desktop, windows=lambda: windows, settled=settled, on_display=on_display,
        place=place, owns_foreground=lambda: rig.desktop.front == GAME,
    )
    return keeper, placed


def test_new_game_windows_are_moved_but_not_fought_over(rig) -> None:
    keeper, placed = _keeper(rig, [(GAME, None)], lambda _hwnd: False)
    for _ in range(10):
        keeper.tick()
    assert placed == [GAME] * 3
    # 虚拟屏正被串流踢掉时交给虚拟屏管理器
    keeper, placed = _keeper(rig, [(GAME, None)], lambda _hwnd: False, settled=lambda: False)
    keeper.tick()
    assert placed == []


def test_game_jumping_to_the_front_returns_focus_once(rig) -> None:
    rig.lease._hwnd = GAME
    keeper, _ = _keeper(rig, [], lambda _hwnd: True)
    keeper.tick()
    rig.desktop.front = GAME
    keeper.tick()
    assert rig.desktop.front == WORK
    # 启动阶段过后，用户自己切到游戏看一眼不抢
    rig.desktop.time += 100
    keeper.tick()
    rig.desktop.front = GAME
    rig.desktop.user()
    keeper.tick()
    keeper.tick()
    assert rig.desktop.front == GAME


def test_real_watch_thread_gives_way_while_the_script_is_busy(tmp_path, monkeypatch) -> None:
    """用真的看守线程和真的时间：脚本正睡着，用户一动也要马上还；另一个线程喊停不能互相卡住。"""
    import threading
    import time

    from gamesight.input.quiet_win import WindowsQuietDesktop

    class Live(FakeDesktop):
        def __init__(self) -> None:
            super().__init__()
            self._armed, self._watch_thread = threading.Event(), None

        def now(self) -> float:
            return time.monotonic()

        def sleep(self, seconds: float) -> None:
            time.sleep(seconds)

        start_watch = WindowsQuietDesktop.start_watch

        def user(self, pos=None, tag=0) -> None:
            self.last_input = self.now()
            self.callback(HookEvent(tag, pos))

        def own(self, pos=None) -> None:
            self.last_input = self.now()
            if self.callback:
                self.callback(HookEvent(OWN_INPUT_TAG, pos))

    def until(check) -> bool:
        deadline = time.monotonic() + 3
        while not check() and time.monotonic() < deadline:
            time.sleep(0.005)
        return check()

    rig = Rig(tmp_path, monkeypatch)
    desktop = rig.desktop = Live()
    rig.store.save(quiet.QuietSettings(idle_seconds=1))
    runner = rig.runner = ScriptRunner(quiet_settings=rig.store, quiet_desktop=desktop)
    rig.keys = runner._controller = FakeKeys(desktop)
    monkeypatch.setattr(runner, "_place_input_window", lambda _hwnd: None)
    rig.lease = runner._quiet_mode.lease
    thread = threading.Thread(target=rig.script, args=('hold_key(scan_code="W", seconds=30)',), daemon=True)
    thread.start()
    assert until(lambda: "key_down" in rig.keys.names())
    desktop.user()
    assert until(lambda: desktop.front == WORK)
    assert rig.keys.names() == ["key_down", "key_up"]
    assert until(lambda: rig.keys.names().count("key_down") == 2)  # 停手一秒后接着按
    runner.stop()
    thread.join(3)
    assert not thread.is_alive()
    rig.assert_given_back()


def test_waiting_does_not_eat_into_step_time_limits(rig) -> None:
    rig.desktop.last_input = rig.desktop.time - 1
    before = rig.runner._active_clock()
    with rig.runner.input_session("tap") as session:
        pass
    assert session.waited > 6
    assert rig.runner._active_clock() == pytest.approx(before - session.waited, abs=1)


def test_waiting_goes_into_the_run_report(rig) -> None:
    rig.desktop.last_input = rig.desktop.time - 1
    rig.script('press_scan_codes(scan_code="F")', options=RunOptions(run_id="quiet-wait"))
    assert run_reports.get("quiet-wait")["waits"]["user_seconds"] == pytest.approx(7, abs=0.3)


def test_being_interrupted_is_not_a_failure_to_ask_about(rig) -> None:
    rig.keys.then[1] = rig.desktop.user
    assert rig.script('press_chord(keys="Ctrl+C")', options=RunOptions(run_id="quiet-ask", assist=True)) is True
    assert run_reports.get("quiet-ask")["assists"] == []


@pytest.mark.parametrize("step", ["click(x=2100, y=300)", "hold_key(scan_code=W, seconds=1)", 'type_text(text="ab")'])
def test_assist_action_is_dropped_when_the_user_steps_in(rig, step) -> None:
    rig.keys.then[1] = rig.desktop.user
    with pytest.raises(InputAbandoned), rig.runner.input_session("tap", "协助动作", once=True):
        rig.runner._perform_step(step, None, None, 0, 10)
    assert len(rig.keys.calls) <= 2  # 只发过第一下，按下的话再加一次松开
    rig.assert_given_back()
    rig.desktop.sleep(10)
    assert rig.script('press_scan_codes(scan_code="F")') is True  # 不影响后面的步骤


def test_assist_drag_dropped_by_the_user_does_not_break_the_next_action(rig) -> None:
    runner, controller = rig.runner, rig.runner._get_controller()
    with pytest.raises(InputAbandoned), runner.input_session("tap", "协助动作", once=True):
        runner._track_mouse_down("left", controller)
        try:
            rig.desktop.user()
            controller.move_to(2300, 5)
        finally:
            runner._track_mouse_up("left", controller)
    rig.assert_given_back()
    with runner.input_session("tap", once=True):
        controller.scroll(0, 1)
    assert rig.keys.names()[-1] == "scroll"


def test_a_withdrawn_action_stops_waiting_for_the_user(rig) -> None:
    rig.desktop.fullscreen = True
    withdrawn: list[bool] = []
    rig.desktop.at(5, lambda: withdrawn.append(True))
    begun = rig.desktop.time
    with pytest.raises(InputCancelled), rig.runner.input_session("tap", once=True, cancelled=lambda: bool(withdrawn)):
        pass
    assert rig.desktop.time - begun < 5.2


def test_macro_playback_borrows_and_returns_focus(rig) -> None:
    from gamesight.input.macro import Macro, MacroEvent
    from gamesight.input.macro_runtime import MacroRuntime

    runtime = MacroRuntime(
        controller_factory=rig.runner._get_controller,
        install_input_hooks=False,
        session_factory=lambda stop: rig.runner.input_session("tap", "回放", stop_event=stop),
    )
    runtime._latest = Macro((MacroEvent(0, "key_down", 30), MacroEvent(1, "key_up", 30)))
    assert runtime.play() and runtime.wait_for_playback(5)
    assert runtime.status().error is None
    assert [front for *_, front in rig.keys.calls] == [GAME, GAME]
    rig.desktop.sleep(1)
    assert rig.desktop.front == WORK


def test_settings_are_clamped_saved_and_survive_a_bad_file(tmp_path) -> None:
    path = tmp_path / "quiet.json"
    store = QuietSettingsStore(path)
    assert store.load() == quiet.QuietSettings()
    store.save(quiet.QuietSettings(idle_seconds=0, max_wait_seconds=1))
    assert QuietSettingsStore(path).load() == quiet.QuietSettings(idle_seconds=1, max_wait_seconds=5)
    path.write_text('{"idle_seconds": "很久"}', encoding="utf-8")
    assert QuietSettingsStore(path).load() == quiet.QuietSettings()


def test_api_settings_and_refusal(tmp_path, monkeypatch) -> None:
    client = TestClient(web_app.app, base_url="http://127.0.0.1:8787")
    monkeypatch.setattr(web_app, "quiet_settings", QuietSettingsStore(tmp_path / "quiet.json"))
    assert client.get("/api/settings/quiet").json()["quiet"] == {
        "enabled": True, "idle_seconds": 8.0, "max_wait_seconds": 600.0, "restore_mouse": True
    }
    saved = client.put("/api/settings/quiet", json={"idle_seconds": 20}).json()["quiet"]
    assert saved["idle_seconds"] == 20 and saved["enabled"] is True
    assert client.get("/api/execution/status").json()["status"]["quiet"]["enabled"] is False  # 这台没有假桌面

    ran: list[dict] = []
    script = ScriptProfile("s", "", "S", steps=("sleep(seconds=0)",))
    monkeypatch.setattr(web_app, "profile_registry", SimpleNamespace(ensure_defaults=lambda: None, scripts=lambda: [script]))
    monkeypatch.setattr(web_app, "_checked_params", lambda _ids, given: given)
    monkeypatch.setattr(web_app.script_runner, "quiet_problem", lambda quiet=None, **_: "" if quiet is False else "没有虚拟屏")
    monkeypatch.setattr(web_app.script_runner, "run_script", lambda _script, **options: ran.append(options))
    refused = client.post("/api/scripts/s/run")
    assert refused.status_code == 409 and refused.json()["detail"] == "没有虚拟屏"
    assert client.post("/api/scripts/s/run", json={"quiet": False}).status_code == 200
    assert ran[0]["params"] == {} and ran[0]["options"].quiet is False


def test_cancelled_is_not_treated_as_an_interruption() -> None:
    assert not issubclass(InputCancelled, InputInterrupted)
