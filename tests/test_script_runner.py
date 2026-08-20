from types import SimpleNamespace

import pytest

from gamesight.core import script_runner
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
