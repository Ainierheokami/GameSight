"""跟着目标图标走：数字来自 2027-01-02 远程鸣潮无音区的真实画面（1920x1080）。"""

from __future__ import annotations

import math
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import numpy as np
import pytest

from gamesight.core.contracts import Rect
from gamesight.core.script_runner import ScriptRunner
from gamesight.vision import ocr, template
from gamesight.vision.marker import bearing


@pytest.mark.parametrize(
    "x, y, in_view, right",
    [(1106, 555, True, True), (1525, 580, False, True), (1262, 796, False, True), (836, 839, False, False), (632, 785, False, False), (1474, 659, False, True)],
)
def test_where_the_marker_points(x, y, in_view, right) -> None:
    seen, turn = bearing(x / 1920, y / 1080)
    assert seen is in_view and (turn > 0) is right


def test_a_turn_of_the_measured_size_centres_it() -> None:
    """转 300 之后图标从 1525 移到 1106，所以偏 146 像素大约要转 105。"""
    assert round(bearing(1106 / 1920, 555 / 1080)[1] * 4300) == pytest.approx(105, abs=12)


class World:
    """一个站着目标的平地：真的会转、会走，图标照游戏的画法画。"""

    def __init__(self, away: float, angle: float, speed: float, lag: int = 0) -> None:
        self.at, self.angle, self.speed = [away * math.sin(math.radians(angle)), away * math.cos(math.radians(angle))], 0.0, speed
        self.steps: list[str] = []

    @property
    def left(self) -> float:
        return math.hypot(*self.at)

    def marker(self) -> tuple[float, float]:
        off = (math.degrees(math.atan2(*self.at)) - self.angle + 180) % 360 - 180
        if abs(off) < 30:
            return 0.5 + off / 360 / 0.3, 0.52
        below = (180 - abs(off)) / 150 * 88  # 越在身后越靠正下方
        return 0.5 + math.copysign(0.29 * math.sin(math.radians(below)), off), 0.5 + 0.285 * math.cos(math.radians(below))

    def do(self, expr: str, **_kwargs) -> bool:
        self.steps.append(expr)
        if expr.startswith("input_move_rel"):
            self.angle += int(expr.split("dx=")[1].split(",")[0]) / 4300 * 360
        elif expr.startswith("hold_key"):
            far = float(expr.split("seconds=")[1].rstrip(")")) * self.speed
            self.at[0] -= far * math.sin(math.radians(self.angle))
            self.at[1] -= far * math.cos(math.radians(self.angle))
        return True


@pytest.mark.parametrize("speed", [5.0, 16.0])
@pytest.mark.parametrize("angle", [0, 20, 33, 75, 120, 170, -179, -140, -60])
def test_it_gets_there_from_any_direction(monkeypatch, angle, speed) -> None:
    world, runner = World(15, angle, speed), ScriptRunner()

    def find(_self, _frame, text, **_kwargs):
        said = "F 领取" if world.left < 3 else ""
        if text.startswith("\\d"):
            said = f"{world.left:.0f}米" if world.marker()[1] < 0.6 else ""
        return (SimpleNamespace(text=said) if said else None), []

    def locate(_self, _frame, _path, **_kwargs):
        x, y = world.marker()
        return template.MatchResult(True, 0.9, Rect(round(x * 1920) - 14, round(y * 1080) - 14, 28, 28), (0, 0))

    monkeypatch.setattr(runner, "execute_step", world.do)
    monkeypatch.setattr(runner, "_latest_match_frame", lambda: (np.zeros((1080, 1920, 3), np.uint8), None, (0, 0)))
    monkeypatch.setattr(runner, "_resolve_template_candidates", lambda *_: [Path("chest.png")])
    monkeypatch.setattr(type(ocr.text_reader), "find", find)
    monkeypatch.setattr(template.TemplateMatcher, "locate_best", locate)
    assert runner._execute_walk_to_marker({"path": "asset://chest", "text": "领取"}, game=None, stop_event=Event(), depth=0, max_depth=5)
    assert len(world.steps) < 45, world.steps


def test_it_says_when_the_picture_is_missing() -> None:
    with pytest.raises(ValueError, match="找不到图标素材"):
        ScriptRunner()._execute_walk_to_marker({"path": "", "text": "领取"}, game=None, stop_event=Event(), depth=0, max_depth=5)
