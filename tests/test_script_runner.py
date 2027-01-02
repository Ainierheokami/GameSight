from types import SimpleNamespace
from pathlib import Path

import time
import numpy as np

import pytest

from gamesight.core import script_runner
from gamesight.core.contracts import Rect
from gamesight.core.script_runner import ScriptRunner


class FakeController:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    def move_to(self, x: int, y: int) -> None:
        self.calls.append(("move_to", (x, y)))

    def mouse_down(self, button: str) -> None:
        self.calls.append(("mouse_down", button))

    def mouse_up(self, button: str) -> None:
        self.calls.append(("mouse_up", button))

    def key_down(self, scan_code: int) -> None:
        self.calls.append(("key_down", scan_code))

    def key_up(self, scan_code: int) -> None:
        self.calls.append(("key_up", scan_code))

    def mouse_down(self, button: str) -> None:
        self.calls.append(("mouse_down", button))

    def mouse_up(self, button: str) -> None:
        self.calls.append(("mouse_up", button))


def test_click_rejects_elevated_game_before_sending_input(monkeypatch) -> None:
    controller = FakeController()
    runner = ScriptRunner()
    runner._controller = controller
    game = SimpleNamespace(process_name="starrail.exe", name="星铁")

    monkeypatch.setattr(script_runner, "_find_window_by_process", lambda *_: 15470942)
    monkeypatch.setattr(
        script_runner,
        "_ensure_input_access",
        lambda _hwnd: (_ for _ in ()).throw(PermissionError("目标游戏正在以管理员权限运行")),
        raising=False,
    )

    with pytest.raises(PermissionError, match="管理员权限"):
        runner.execute_step('click(x=959, y=1012, button="left")', game=game)

    assert controller.calls == []


def test_key_down_focuses_game_before_sending_input(monkeypatch) -> None:
    events: list[tuple[str, object]] = []
    controller = FakeController()
    runner = ScriptRunner()
    runner._controller = controller
    game = SimpleNamespace(process_name="starrail.exe", name="星铁")

    monkeypatch.setattr(script_runner.sys, "platform", "win32")
    monkeypatch.setattr(script_runner, "_find_window_by_process", lambda *_: 15470942)
    monkeypatch.setattr(script_runner, "_ensure_input_access", lambda _hwnd: None)
    monkeypatch.setattr(
        script_runner,
        "_bring_to_foreground",
        lambda hwnd: events.append(("foreground", hwnd)) or True,
    )

    original_key_down = controller.key_down

    def record_key_down(scan_code: int) -> None:
        events.append(("key_down", scan_code))
        original_key_down(scan_code)

    controller.key_down = record_key_down
    runner.execute_step("input_key_down(scan_code=Alt)", game=game)

    assert events == [("foreground", 15470942), ("key_down", 56)]


def test_foreground_noops_when_target_is_already_active(monkeypatch) -> None:
    class ActiveWindowUser32:
        def GetForegroundWindow(self) -> int:
            return 15470942

        def __getattr__(self, name: str):
            raise AssertionError(f"已处于前台时不应再调用 {name}")

    fake_windll = SimpleNamespace(
        user32=ActiveWindowUser32(),
        kernel32=SimpleNamespace(),
    )
    monkeypatch.setattr(script_runner.sys, "platform", "win32")
    monkeypatch.setattr(script_runner.ctypes, "windll", fake_windll)

    assert script_runner._bring_to_foreground(15470942) is True


def test_capture_point_scales_to_live_client_size_after_display_change(monkeypatch) -> None:
    class ResizedWindowUser32:
        def GetClientRect(self, _hwnd, rect_ptr) -> bool:
            rect = rect_ptr._obj
            rect.left, rect.top, rect.right, rect.bottom = 0, 0, 1536, 864
            return True

        def ClientToScreen(self, _hwnd, point_ptr) -> bool:
            point = point_ptr._obj
            point.x += -1536
            point.y += 100
            return True

    monkeypatch.setattr(
        script_runner.ctypes,
        "windll",
        SimpleNamespace(user32=ResizedWindowUser32()),
    )

    screen_x, screen_y, client_size = script_runner._capture_point_to_screen(
        123,
        960,
        540,
        1920,
        1080,
    )

    assert (screen_x, screen_y) == (-768, 532)
    assert client_size == (1536, 864)


def test_find_template_does_not_map_desktop_fallback_through_window(monkeypatch, tmp_path: Path) -> None:
    template_path = tmp_path / "button.png"
    template_path.write_bytes(b"placeholder")
    frame = np.zeros((100, 120, 3), dtype=np.uint8)

    class CaptureFallback:
        def latest_frame_with_source(self):
            # The selected window existed, but WGC fell back to a desktop frame.
            return frame, None

    controller = FakeController()
    runner = ScriptRunner(capture_manager=CaptureFallback())
    runner._controller = controller

    # Patch the imported matcher class at its module boundary.
    from gamesight.vision.template import TemplateMatcher
    from gamesight.vision.template import MatchResult
    monkeypatch.setattr(
        TemplateMatcher,
        "locate_best",
        lambda *_args, **_kwargs: MatchResult(True, 0.99, Rect(10, 20, 20, 10), (20, 25)),
    )
    monkeypatch.setattr(
        script_runner,
        "_capture_point_to_screen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("desktop fallback must not be window-mapped")),
    )

    assert runner.execute_step(f'find_template(path="{template_path}", action="click")') is True
    assert ("move_to", (20, 25)) in controller.calls


def test_failed_script_releases_held_inputs() -> None:
    controller = FakeController()
    runner = ScriptRunner()
    runner._controller = controller
    script = SimpleNamespace(
        id="failed",
        game_id="",
        name="失败流程",
        steps=(
            "input_key_down(scan_code=Alt)",
            'find_template(path="missing-template.png")',
        ),
    )

    assert runner.run_script(script, game=SimpleNamespace(process_name="", name="")) is False
    assert controller.calls[-1] == ("key_up", 56)


def test_find_template_clicks_only_after_position_stabilizes(monkeypatch, tmp_path: Path) -> None:
    template_path = tmp_path / "moving-button.png"
    template_path.write_bytes(b"placeholder")
    frame = np.zeros((100, 120, 3), dtype=np.uint8)

    class CaptureFrames:
        def latest_frame_with_source(self):
            return frame, None

    positions = iter([
        Rect(10, 20, 20, 10),
        Rect(30, 40, 20, 10),
        Rect(31, 41, 20, 10),
    ])
    from gamesight.vision.template import MatchResult, TemplateMatcher
    monkeypatch.setattr(
        TemplateMatcher,
        "locate_best",
        lambda *_args, **_kwargs: MatchResult(True, 0.95, next(positions), (0, 0)),
    )

    controller = FakeController()
    runner = ScriptRunner(capture_manager=CaptureFrames())
    runner._controller = controller

    assert runner.execute_step(
        f'find_template(path="{template_path}", action="click", timeout_seconds=1, stable_frames=2, stable_tolerance_px=3)'
    ) is True
    assert ("move_to", (41, 46)) in controller.calls
    assert ("move_to", (20, 25)) not in controller.calls
    assert ("move_to", (40, 45)) not in controller.calls


def test_find_any_falls_back_to_template_when_ocr_misses(monkeypatch, tmp_path: Path) -> None:
    from gamesight.vision import ocr
    from gamesight.vision.template import MatchResult, TemplateMatcher

    template_path = tmp_path / "claim_btn.png"
    template_path.write_bytes(b"placeholder")
    frame = np.zeros((100, 120, 3), dtype=np.uint8)

    class CaptureFrames:
        def latest_frame_with_source(self):
            return frame, None

    monkeypatch.setattr(ocr.TextReader, "read", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        TemplateMatcher,
        "locate_best",
        lambda *_args, **_kwargs: MatchResult(True, 0.94, Rect(20, 30, 40, 20), (40, 40)),
    )

    controller = FakeController()
    runner = ScriptRunner(capture_manager=CaptureFrames())
    runner._controller = controller

    assert runner.execute_step(f'find_any(text="领取", path="{template_path}", action="click")') is True
    assert ("move_to", (40, 40)) in controller.calls


def test_retry_until_is_idempotent_and_retries_until_target_appears(monkeypatch) -> None:
    from gamesight.vision import ocr

    frame = np.zeros((100, 120, 3), dtype=np.uint8)

    class CaptureFrames:
        def latest_frame_with_source(self):
            return frame, None

    controller = FakeController()
    runner = ScriptRunner(capture_manager=CaptureFrames())
    runner._controller = controller

    # 1. 目标文字已在画面中 -> 幂等跳过，不触发按键
    monkeypatch.setattr(
        ocr.TextReader,
        "read",
        lambda *_args, **_kwargs: [ocr.TextLine("星际和平指南", 0.99, Rect(10, 10, 50, 20))],
    )
    assert runner.execute_step('retry_until(scan_code=F1, until_text="星际和平指南", max_attempts=3)') is True
    assert controller.calls == []

    # 2. 初始不在目标界面，第一次按键后未跳转，第二次按键后出现目标文字
    monkeypatch.setattr(
        ocr.TextReader,
        "read",
        lambda *_args, **_kwargs: (
            [ocr.TextLine("星际和平指南", 0.99, Rect(10, 10, 50, 20))]
            if controller.calls.count(("key_down", 59)) >= 2
            else []
        ),
    )
    assert runner.execute_step('retry_until(scan_code=F1, until_text="星际和平指南", max_attempts=3, interval_seconds=0.2)') is True
    assert controller.calls.count(("key_down", 59)) == 2


def test_retry_until_looks_again_when_reading_is_slow(monkeypatch) -> None:
    """界面过一会儿才弹出来、认字又慢：不能凭刚按下去那一帧就再按一次，把它关掉。"""
    from gamesight.vision import ocr

    class Menu(FakeController):
        pressed: list[float] = []

        def key_down(self, code):
            super().key_down(code)
            self.pressed = [*self.pressed, time.monotonic()]

    menu = Menu()

    class CaptureFrames:
        def latest_frame_with_source(self):
            shown = len(menu.pressed) % 2 == 1 and time.monotonic() - menu.pressed[-1] > 0.35
            return np.full((100, 120, 3), 255 if shown else 0, dtype=np.uint8), None

    def read(_self, image, *_args, **_kwargs):
        time.sleep(0.4)
        return [ocr.TextLine("索拉指南", 0.99, Rect(10, 10, 50, 20))] if image.max() else []

    monkeypatch.setattr(ocr.TextReader, "read", read)
    runner = ScriptRunner(capture_manager=CaptureFrames())
    runner._controller = menu
    assert runner.execute_step('retry_until(scan_code=Esc, until_text="索拉指南", max_attempts=4, interval_seconds=0.5)') is True
    assert len(menu.pressed) == 1


def test_run_script_tracks_skipped_steps_count() -> None:
    runner = ScriptRunner()
    script = SimpleNamespace(
        id="skip_counter",
        game_id="",
        name="局部跳过脚本",
        steps=(
            'find_template(path="missing_a.png", on_failure="skip")',
            'find_template(path="missing_b.png", on_failure="skip")',
        ),
    )

    assert runner.run_script(script, game=SimpleNamespace(process_name="", name="")) is True
    outcomes = runner.get_status().script_outcomes
    assert len(outcomes) == 1
    assert outcomes[0]["outcome"] == "completed"
    assert outcomes[0]["skipped_steps"] == 2
    assert len(outcomes[0]["skipped_reasons"]) == 2


def test_input_move_rel_and_hold_key_primitives() -> None:
    class CameraController(FakeController):
        def move_relative(self, dx: int, dy: int, *, steps: int = 1, interval_seconds: float = 0.0) -> None:
            self.calls.append(("move_rel", (dx, dy, steps, interval_seconds)))

    controller = CameraController()
    runner = ScriptRunner()
    runner._controller = controller

    assert runner.execute_step("input_move_rel(dx=120, dy=-20, steps=4, interval_seconds=0)") is True
    assert ("move_rel", (120, -20, 4, 0.0)) in controller.calls

    assert runner.execute_step("hold_key(scan_code=W, seconds=0.02)") is True
    down_idx = controller.calls.index(("key_down", 17))
    up_idx = controller.calls.index(("key_up", 17))
    assert down_idx < up_idx


def test_combo_presses_in_order_on_this_computer() -> None:
    controller = FakeController()
    runner = ScriptRunner()
    runner._controller = controller
    assert runner.execute_step('combo(keys="W:0.02 左键*2@0.05 E")') is True
    pressed = [call for call in controller.calls if call[0] in ("key_down", "key_up", "mouse_down", "mouse_up")]
    assert pressed == [("key_down", 17), ("key_up", 17), *[("mouse_down", "left"), ("mouse_up", "left")] * 2, ("key_down", 18), ("key_up", 18)]


def test_snap_back_restores_work_focus_and_f12_triggers_escape(monkeypatch) -> None:
    from gamesight import windowing
    from gamesight.core.execution_hotkeys import ExecutionHotkeyManager

    events = []
    monkeypatch.setattr(windowing, "capture_focus_snapshot", lambda: (7777, (500, 400)))
    monkeypatch.setattr(
        windowing,
        "restore_focus_snapshot",
        lambda hwnd, pos, activator=None: events.append(("restore", hwnd, pos)) or True,
    )
    monkeypatch.setattr(
        windowing,
        "escape_to_primary_monitor",
        lambda **kwargs: events.append(("escape", kwargs.get("preferred_hwnd"), kwargs.get("preferred_pos"))) or {"ok": True},
    )

    controller = FakeController()
    runner = ScriptRunner()
    runner._controller = controller

    assert runner.run_single_step("press_scan_codes(scan_code=Esc)", snap_back=True) is True
    assert ("restore", 7777, (500, 400)) in events

    # 即使当前没有脚本在运行，按下 F12 停止热键也会触发光标解锁并归位主屏
    hotkeys = ExecutionHotkeyManager(script_runner=runner)
    hotkeys._on_stop_triggered()
    assert ("escape", 7777, (500, 400)) in events


def test_move_to_monitor_step_and_auto_virtual_display(monkeypatch) -> None:
    from gamesight import windowing

    moved_calls = []
    monkeypatch.setattr(script_runner.sys, "platform", "win32")
    monkeypatch.setattr(script_runner, "_find_window_by_process", lambda *_: 424242)
    monkeypatch.setattr(script_runner, "_bring_to_foreground", lambda _hwnd: True)
    monkeypatch.setattr(
        windowing,
        "list_monitors",
        lambda: [
            windowing.MonitorInfo(0, 0, 0, 2512, 1232, True, r"\\.\DISPLAY15", "Zako Display Adapter"),
            windowing.MonitorInfo(1, 2512, 0, 1920, 1080, False, r"\\.\DISPLAY16", "Parsec Virtual Display Adapter"),
        ],
    )

    class RectUser32:
        def GetWindowRect(self, _hwnd, rect_ptr):
            rect = rect_ptr._obj
            rect.left, rect.top, rect.right, rect.bottom = 100, 100, 1380, 820
            return 1

    monkeypatch.setattr(script_runner.ctypes, "windll", SimpleNamespace(user32=RectUser32()))
    monkeypatch.setattr(
        windowing,
        "move_window_to_monitor",
        lambda hwnd, monitor_index=None, device_name="", hide_from_taskbar=False: (
            moved_calls.append((hwnd, monitor_index, device_name, hide_from_taskbar))
            or {"moved": True, "monitor": {"device_name": r"\\.\DISPLAY16", "index": 1}}
        ),
    )

    runner = ScriptRunner()
    runner._controller = FakeController()
    game = SimpleNamespace(process_name="vivaldi.exe", name="浏览器", virtual_display=True, window_size="")

    assert runner.execute_step("move_to_monitor(hide_from_taskbar=true)", game=game) is True
    assert moved_calls[-1] == (424242, None, "", True)

    moved_calls.clear()
    assert runner.execute_step("foreground_window", game=game) is True
    assert moved_calls[-1] == (424242, None, "", True)


def test_click_step_maps_frame_coords_to_virtual_monitor_desktop(monkeypatch) -> None:
    import numpy as np
    from gamesight.capture.sources import CaptureSource
    from gamesight.core.contracts import Rect

    monkeypatch.setattr(script_runner.sys, "platform", "win32")

    class VirtualScreenUser32:
        def IsWindow(self, hwnd):
            return 1 if hwnd == 9001 else 0

        def GetClientRect(self, _hwnd, rect_ptr):
            rect = rect_ptr._obj
            rect.left, rect.top, rect.right, rect.bottom = 0, 0, 1920, 1080
            return 1

    monkeypatch.setattr(script_runner.ctypes, "windll", SimpleNamespace(user32=VirtualScreenUser32()))
    monkeypatch.setattr(
        script_runner,
        "_capture_point_to_screen",
        lambda _hwnd, x, y, _fw, _fh: (2296 + x, 0 + y, (1920, 1080)),
    )

    class FakeCaptureMgr:
        selected = CaptureSource("window:9001", "window", "星铁", Rect(2296, 0, 1920, 1080), hwnd=9001, process_name="starrail.exe")

        def latest_frame(self):
            return np.zeros((1080, 1920, 3), dtype=np.uint8)

    ctrl = FakeController()
    runner = ScriptRunner(capture_manager=FakeCaptureMgr())
    runner._controller = ctrl

    # 帧内坐标 (846, 344) 必须自动映射成虚拟屏桌面坐标 (3142, 344)，而不是点到主屏
    assert runner.execute_step("click(x=846, y=344)") is True
    assert ("move_to", (3142, 344)) in ctrl.calls
    assert ("mouse_down", "left") in ctrl.calls

    # 若已传跨屏桌面绝对坐标 (3200, 400)，不重复叠加偏移
    ctrl.calls.clear()
    assert runner.execute_step("input_move(x=3200, y=400)") is True
    assert ("move_to", (3200, 400)) in ctrl.calls


def test_ensure_window_on_virtual_display_waits_for_pending_vdd_without_duplicating(monkeypatch) -> None:
    from gamesight import vdd, windowing

    monkeypatch.setattr(script_runner.sys, "platform", "win32")

    class FakeUser32:
        def GetWindowRect(self, _hwnd, rect_ptr):
            rect = rect_ptr._obj
            rect.left, rect.top, rect.right, rect.bottom = 0, 0, 1280, 720
            return 1

        def IsWindow(self, _hwnd):
            return 1

        def GetWindowThreadProcessId(self, _hwnd, pid_ptr):
            pid_ptr._obj.value = 777
            return 1

    monkeypatch.setattr(script_runner.ctypes, "windll", SimpleNamespace(user32=FakeUser32()))
    monkeypatch.setattr(vdd, "find_parsec_vdd_device_paths", lambda: [r"\\?\fake-vdd"])
    monkeypatch.setattr(vdd, "_close_vdd_handle", lambda _h: None)
    monkeypatch.setattr(vdd, "_attach_unattached_parsec_display", lambda *_a, **_k: None)

    add_calls = []
    monkeypatch.setattr(vdd.parsec_vdd_manager, "add_display", lambda *a, **k: add_calls.append(a))

    # 模拟此前已添加 index=0 但 Windows 刚刚还在枚举，第 2 次 list_monitors 才看到 DISPLAY16
    seq = iter([
        [windowing.MonitorInfo(0, 0, 0, 2296, 1080, True, r"\\.\DISPLAY42", "Zako Display Adapter")],
        [windowing.MonitorInfo(0, 0, 0, 2296, 1080, True, r"\\.\DISPLAY42", "Zako Display Adapter")],
        [
            windowing.MonitorInfo(0, 0, 0, 2296, 1080, True, r"\\.\DISPLAY42", "Zako Display Adapter"),
            windowing.MonitorInfo(1, 2296, 0, 1920, 1080, False, r"\\.\DISPLAY16", "Parsec Virtual Display Adapter"),
        ],
    ])
    monkeypatch.setattr(windowing, "list_monitors", lambda: next(seq))
    monkeypatch.setattr(
        windowing,
        "move_window_to_monitor",
        lambda hwnd, **_k: {"moved": True, "hwnd": hwnd, "monitor": {"device_name": r"\\.\DISPLAY16", "adapter_name": "Parsec Virtual Display Adapter", "index": 1}},
    )

    with vdd.parsec_vdd_manager._lock:
        vdd.parsec_vdd_manager._indices.append(0)
        vdd.parsec_vdd_manager._managed_devices[0] = {r"\\.\display16"}
    monkeypatch.setattr(vdd.parsec_vdd_manager, "_ensure_watchdog", lambda: None)

    try:
        runner = ScriptRunner()
        res = runner._ensure_window_on_virtual_display(8888, ensure_vdd=True)
        assert res and res["moved"] is True
        assert add_calls == []
    finally:
        with vdd.parsec_vdd_manager._lock:
            vdd.parsec_vdd_manager._indices.clear()
            vdd.parsec_vdd_manager._managed_devices.clear()
            vdd.parsec_vdd_manager._managed_windows.clear()
            vdd.parsec_vdd_manager._had_managed_windows = False


def _launcher_runner(monkeypatch, window: int | None):
    from gamesight.profiles import ScriptProfile

    helper = ScriptProfile("press_start", "g", "点开始", steps=('capture_and_verify(tag="pressed")',))
    runner = ScriptRunner()
    runner._controller = FakeController()
    runner._profile_registry = SimpleNamespace(scripts=lambda: [helper])
    launched: list[str] = []
    ran: list[str] = []
    monkeypatch.setattr(script_runner, "_find_window_by_process", lambda *_: window)
    monkeypatch.setattr(script_runner, "_bring_to_foreground", lambda _hwnd: True)
    monkeypatch.setattr(script_runner, "launch_executable", lambda exe, **_: launched.append(exe))
    monkeypatch.setattr(runner, "_sync_capture_and_overlay", lambda *_: None)
    original = runner.execute_step
    monkeypatch.setattr(runner, "execute_step", lambda expr, **kw: ran.append(expr) or original(expr, **kw))
    game = SimpleNamespace(process_name="endfield.exe", name="终末地", launch_path="C:/L/Launcher.exe", launch_args="",
                           launch_cwd="", launch_wait_seconds=8)
    original('launch_process(skip_if_running=true, then_script="press_start")', game=game)
    return launched, ran


def test_launch_process_runs_then_script_after_starting_the_launcher(monkeypatch) -> None:
    launched, ran = _launcher_runner(monkeypatch, None)
    assert launched == ["C:/L/Launcher.exe"]
    assert 'capture_and_verify(tag="pressed")' in ran


def test_launch_process_leaves_the_launcher_alone_when_game_is_running(monkeypatch) -> None:
    assert _launcher_runner(monkeypatch, 4242) == ([], [])


def test_launcher_window_is_not_treated_as_the_game(monkeypatch) -> None:
    game = SimpleNamespace(process_name="endfield.exe", name="终末地", window_size="1920x1080", virtual_display=False)
    assert script_runner._game_title_for(game, "games.exe") == ""
    assert script_runner._game_title_for(game, "Endfield.exe") == "终末地"
    runner = ScriptRunner()
    held: list[int] = []
    monkeypatch.setattr(script_runner.sys, "platform", "win32")
    monkeypatch.setattr(runner, "_hold_window_size", lambda _game, hwnd: held.append(hwnd))
    runner._capture_manager = None
    runner._overlay = None
    runner._sync_capture_and_overlay(1, "games.exe", game)
    runner._sync_capture_and_overlay(2, "endfield.exe", game)
    assert held == [2]


class _FocusUser32:
    """记录调用；hung 里的窗口算未响应。"""

    def __init__(self, hung: tuple[int, ...] = ()) -> None:
        self.hung = hung
        self.calls: list[tuple[str, tuple]] = []

    def GetForegroundWindow(self) -> int:
        return 11

    def GetWindowThreadProcessId(self, hwnd, _pid) -> int:
        return hwnd * 100

    def IsHungAppWindow(self, hwnd) -> bool:
        return hwnd in self.hung

    def SendMessageTimeoutW(self, hwnd, *_args) -> int:
        return int(hwnd not in self.hung)

    def IsIconic(self, _hwnd) -> bool:
        return False

    def GetAsyncKeyState(self, _key) -> int:
        return 0

    def __getattr__(self, name: str):
        return lambda *args: self.calls.append((name, args)) or True


def _use_user32(monkeypatch, user32) -> None:
    monkeypatch.setattr(script_runner.sys, "platform", "win32")
    monkeypatch.setattr(
        script_runner.ctypes,
        "windll",
        SimpleNamespace(user32=user32, kernel32=SimpleNamespace(GetCurrentThreadId=lambda: 7)),
    )


def test_foreground_never_shares_the_input_queue_of_the_game(monkeypatch) -> None:
    user32 = _FocusUser32()
    _use_user32(monkeypatch, user32)
    activated: list[int] = []
    monkeypatch.setattr(script_runner, "_wait_until_activated", activated.append)

    assert script_runner._bring_to_foreground(22) is True
    assert activated == [22]

    attached = {args[0] for name, args in user32.calls if name == "AttachThreadInput"}
    assert attached == {1100}
    assert ("SetForegroundWindow", (22,)) in user32.calls


def test_foreground_leaves_a_hung_window_alone(monkeypatch) -> None:
    user32 = _FocusUser32(hung=(22,))
    _use_user32(monkeypatch, user32)

    assert script_runner._bring_to_foreground(22) is False
    assert user32.calls == []


def test_matching_fails_once_the_window_stays_hung(monkeypatch) -> None:
    clock = [100.0]
    hung = [True]
    runner = ScriptRunner()
    monkeypatch.setattr(script_runner, "window_hung", lambda _hwnd: hung[0])
    monkeypatch.setattr(script_runner.time, "monotonic", lambda: clock[0])

    def look_after(seconds: float) -> None:
        clock[0] += seconds
        runner._raise_if_window_stuck(22)

    for _ in range(20):  # 启动时短暂未响应不算
        look_after(4)
    hung[0] = False
    look_after(1)
    hung[0] = True
    for _ in range(23):
        look_after(4)
    with pytest.raises(RuntimeError, match="没有响应"):
        look_after(4)


@pytest.mark.parametrize(("extra", "focused"), [("", [22]), (", foreground=false", [])])
def test_wait_window_can_bind_without_taking_focus(monkeypatch, extra, focused) -> None:
    runner = ScriptRunner()
    events: list[int] = []
    monkeypatch.setattr(script_runner, "_find_window_by_process", lambda *_: 22)
    monkeypatch.setattr(script_runner, "_bring_to_foreground", lambda hwnd: events.append(hwnd) or True)
    bound: list[int] = []
    monkeypatch.setattr(runner, "_sync_capture_and_overlay", lambda hwnd, *_: bound.append(hwnd))

    assert runner.execute_step(f'wait_window(process_name="g.exe", timeout_seconds=1{extra})') is True
    assert events == focused
    assert bound == [22]


@pytest.mark.parametrize("ending", ["ok", "fail"])
@pytest.mark.parametrize("on_main_screen", [True, False])
def test_focus_returns_to_the_main_screen_after_a_virtual_display_run(monkeypatch, ending, on_main_screen) -> None:
    from gamesight import windowing

    runner = ScriptRunner()
    game = SimpleNamespace(id="g", process_name="g.exe", name="G", virtual_display=True, window_size="")
    escapes: list[object] = []
    monkeypatch.setattr(script_runner.sys, "platform", "win32")
    monkeypatch.setattr(script_runner, "_find_window_by_process", lambda *_: 22)
    monkeypatch.setattr(windowing, "capture_focus_snapshot", lambda: (77, (5, 6)))
    monkeypatch.setattr(windowing, "focus_is_on_primary", lambda _hwnds: on_main_screen)
    monkeypatch.setattr(
        windowing, "escape_to_primary_monitor", lambda **kw: escapes.append(kw["preferred_hwnd"]) or {"ok": True}
    )

    def step(*_args, **_kwargs) -> bool:
        if ending == "fail":
            raise RuntimeError("x")
        return True

    monkeypatch.setattr(runner, "execute_step", step)
    script = script_runner.ScriptProfile("s", "g", "S", steps=("sleep(seconds=0)",))

    assert runner.run_script(script, game=game) is (ending == "ok")
    assert escapes == ([] if on_main_screen else [77])
