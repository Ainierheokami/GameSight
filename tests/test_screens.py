"""认画面、退回大世界、被弹窗挡住时的处理，以及中断后接着跑。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from gamesight import mcp_server
from gamesight.core import script_runner as runner_module
from gamesight.core.contracts import Rect
from gamesight.core.script_runner import ExecutionStatus, ScriptRunner
from gamesight.vision.ocr import TextLine, text_reader
from gamesight.vision.screens import load_rules, parse_rules, recognize

ROOT = Path(__file__).parents[1]
RULES = {
    "screens": [
        {"id": "kicked", "name": "被顶号", "kind": "stop", "all": ["认证已失效"], "reason": "别处在玩"},
        {"id": "reward", "name": "获得奖励", "kind": "popup", "all": ["获得奖励"], "leave": ["click(x=1, y=1)"]},
        {"id": "loading", "name": "加载", "kind": "wait", "all": ["加载中"]},
        {"id": "menu", "name": "菜单", "all": ["通行证"], "leave": ['press_scan_codes(scan_code="Esc")']},
        {"id": "world", "name": "大世界", "all": [["F8", "0.7 0 0.3 0.1"]]},
    ]
}


def _lines(*texts: str) -> list[TextLine]:
    return [TextLine(text=text, score=0.9, box=Rect(1700, 10, 40, 20)) for text in texts]


@pytest.fixture
def play(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """screens：画面上的文字；每做一次操作就换到下一个画面，等待也会换。"""

    folder = tmp_path / "games" / "game_02"
    folder.mkdir(parents=True)
    (folder / "screens.json").write_text(json.dumps(RULES, ensure_ascii=False), encoding="utf-8")

    def run(step: str, screens: list[list[str]], *, advance_on_sleep: bool = False):
        registry = SimpleNamespace(
            paths=SimpleNamespace(workspace_dir=tmp_path), scripts=lambda: [], games=lambda: [], ensure_defaults=lambda: None
        )
        runner = ScriptRunner(profile_registry=registry)
        runner._programs = None
        state = {"at": 0}
        clock = {"now": 0.0}
        done: list[str] = []

        def forward():
            state["at"] = min(state["at"] + 1, len(screens) - 1)

        def sleep(seconds):
            clock["now"] += max(seconds, 0.01)
            if advance_on_sleep and seconds >= 1:
                forward()

        monkeypatch.setattr(runner_module.time, "sleep", sleep)
        monkeypatch.setattr(runner_module.time, "monotonic", lambda: clock["now"])
        monkeypatch.setattr(runner, "_latest_match_frame", lambda: (np.zeros((1080, 1920, 3), np.uint8), None, (0, 0)))
        monkeypatch.setattr(runner, "_capture_error_snapshot", lambda: None)
        monkeypatch.setattr(text_reader, "read", lambda *_a, **_kw: _lines(*screens[state["at"]]))
        original = runner.execute_step

        def execute(expr, **kwargs):
            if expr.startswith(("press_scan_codes", "click")):
                done.append(expr.split("(")[0])
                forward()
                return True
            return original(expr, **kwargs)

        monkeypatch.setattr(runner, "execute_step", execute)
        monkeypatch.setattr(runner, "_act_on_box", lambda *_a, **_kw: done.append("hit"))
        return original(step, game=SimpleNamespace(id="game_02", ocr_lang=""), stop_event=runner._stop_event), done

    return run


def test_walks_back_through_popup_and_menu(play) -> None:
    assert play("ensure_screen()", [["获得奖励"], ["通行证"], ["F8"]]) == (True, ["click", "press_scan_codes"])


def test_loading_is_waited_out_without_pressing_anything(play) -> None:
    assert play("ensure_screen()", [["加载中"], ["加载中"], ["F8"]], advance_on_sleep=True) == (True, [])


def test_unknown_screen_waits_before_trying_esc(play) -> None:
    assert play("ensure_screen()", [["对话内容"], ["F8"]]) == (True, ["press_scan_codes"])


def test_unknown_screen_gives_up_and_says_so(play) -> None:
    with pytest.raises(RuntimeError, match="不认识的画面"):
        play("ensure_screen()", [["对话内容"]])


def test_stop_screen_is_left_alone_with_the_reason(play) -> None:
    with pytest.raises(RuntimeError, match="被顶号.*别处在玩"):
        play("ensure_screen()", [["登录认证已失效"], ["F8"]])


def test_popup_in_the_way_is_closed_and_the_text_is_found(play) -> None:
    assert play('find_text(text="日常", timeout_seconds=1)', [["获得奖励"], ["日常"]]) == (True, ["click", "hit"])


def test_missing_text_without_popup_still_fails(play) -> None:
    with pytest.raises(TimeoutError):
        play('find_text(text="日常", timeout_seconds=1)', [["通行证"]])


def test_bundled_rules_are_valid() -> None:
    ids = {rule.id for rule in load_rules(ROOT / "workspace", "game_02")}
    assert "world" in ids
    with pytest.raises(ValueError, match="缺少 all"):
        parse_rules({"screens": [{"id": "x"}]})


def _at(text: str, x: float, y: float) -> TextLine:
    return TextLine(text=text, score=0.9, box=Rect(int(x * 1920) - 10, int(y * 1080) - 5, 20, 10))


# 文字和位置都取自实机画面
@pytest.mark.parametrize(
    ("screen", "lines"),
    [
        ("world", [("探索", 0.07, 0.05), ("F8", 0.81, 0.02), ("F9", 0.85, 0.01), ("ESC", 0.97, 0.01)]),
        ("industry", [("工业", 0.06, 0.05), ("F8", 0.81, 0.01), ("ESC", 0.97, 0.01), ("收纳模式", 0.92, 0.87)]),
        ("placing", [("//建造状态", 0.06, 0.04), ("取消放置", 0.96, 0.57), ("ESC", 0.93, 0.57)]),
        ("storing", [("//收纳状态", 0.05, 0.04), ("结束收纳", 0.96, 0.53)]),
        ("dialogue", [("LOG", 0.03, 0.07), ("ESC", 0.97, 0.04), ("庄方宜", 0.50, 0.83)]),
        ("skip_story", [("是否跳过当前剧情？", 0.50, 0.50), ("确认", 0.62, 0.64), ("取消", 0.44, 0.65)]),
        ("loading", [("TIPS:", 0.05, 0.71), ("]NOW LOADING...", 0.93, 0.94)]),
        ("menu", [("通行证", 0.91, 0.27), ("行动手册", 0.84, 0.28), ("寻访", 0.11, 0.58), ("工业计划", 0.48, 0.83)]),
        ("backpack", [("背包", 0.64, 0.20), ("简易制作》", 0.83, 0.26), ("一键存放", 0.67, 0.72)]),
        ("page", [("//行动手册", 0.05, 0.04), ("索引", 0.45, 0.22)]),
        ("battle_pass", [("协议通行证", 0.10, 0.04), ("协议定制", 0.60, 0.90)]),
        ("stage", [("撤离", 0.06, 0.05), ("ESC", 0.05, 0.01), ("B", 0.93, 0.01)]),
        ("kicked", [("登录认证已失效，请重新登录", 0.50, 0.50), ("确认", 0.53, 0.67)]),
    ],
)
def test_endfield_screens_are_told_apart(screen: str, lines: list[tuple[str, float, float]]) -> None:
    rules = load_rules(ROOT / "workspace", "game_02")
    assert recognize(rules, [_at(*line) for line in lines], (1920, 1080)).id == screen


def test_task_can_resume_from_a_script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scripts = {name: SimpleNamespace(id=name, name=name, game_id="", steps=("sleep(seconds=0)",)) for name in "abc"}
    task = SimpleNamespace(id="t", name="t", game_id="", scripts=[{"script_id": name} for name in "abc"])
    runner = ScriptRunner()
    assert runner.run_task(task, scripts, from_script="b")
    assert [item["script_id"] for item in runner._current_status.script_outcomes] == ["b", "c"]


def test_failed_run_tells_where_it_is_stuck_and_how_to_resume() -> None:
    status = ExecutionStatus(status="failed", stuck_at={"screen": "菜单", "seen_text": ["通行证"]})
    hint = mcp_server._rescue_hint({"target_id": "daily", "kind": "task"}, status, [{"script_id": "b", "outcome": "failed"}])
    assert hint["stuck_at"]["screen"] == "菜单"
    assert hint["resume"] == {"tool": "start_run", "args": {"target_id": "daily", "from_script": "b"}}
