from types import SimpleNamespace
from pathlib import Path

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
