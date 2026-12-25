"""从任意画面走到指定画面：用假画面图模拟，点一下换一个画面。"""

from __future__ import annotations

import json
import re
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from gamesight.core import script_runner as runner_module
from gamesight.core.screen_nav import Route, destinations, progress_text
from gamesight.core.script_runner import ScriptRunner
from gamesight.vision.ocr import text_reader
from gamesight.vision.screens import load_rules, parse_rules, recognize

ROOT = Path(__file__).parents[1]
STARRAIL = load_rules(ROOT / "workspace", "starrail")
BY_ID = {rule.id: rule for rule in STARRAIL}
TARGETS = [rule.id for rule in destinations(STARRAIL)]
# 登录、更新这些不归自己处理，和等着就会过去的，不当出发点
STARTS = [rule.id for rule in STARRAIL if rule.kind in {"page", "popup"}]


def _step(name: str) -> str:
    return f'press_scan_codes(scan_code="{name}")'


SMALL = parse_rules(
    {
        "screens": [
            {"id": "ask", "name": "确认框", "kind": "popup", "all": ["x"], "leave": [_step("cancel")]},
            {"id": "world", "name": "大世界", "all": ["x"], "go": {"menu": [_step("menu")], "book": [_step("book")]}},
            {"id": "menu", "name": "菜单", "all": ["x"], "leave": [_step("back")], "go": {"mail": [_step("mail")], "book": [_step("menubook")]}},
            {"id": "book", "name": "指南", "all": ["x"], "leave": [_step("back")]},
            {"id": "mail", "name": "邮件", "all": ["x"], "leave": [_step("back")]},
            {"id": "shop", "name": "商店", "all": ["x"], "leave": [_step("back")]},
            {"id": "load", "name": "下载", "kind": "wait", "all": ["x"], "progress": True},
            {"id": "slow", "name": "战斗中", "kind": "wait", "all": ["x"], "wait_seconds": 30, "reason": "还没打完"},
            {"id": "stop", "name": "被顶号", "kind": "stop", "all": ["x"], "reason": "别处在玩"},
        ]
    }
)


class World:
    """假游戏：moves 是（画面, 做的第一步）→ 新画面；没写的动作画面不变。"""

    def __init__(self, runner: ScriptRunner, monkeypatch: pytest.MonkeyPatch, rules, start: str | None, moves) -> None:
        self.at, self.moves, self.log = start, moves, []
        self.rules = {rule.id: rule for rule in rules}
        self.clock = 0.0
        self.script: list = []  # 每看一眼之前先做的事
        self.texts = ["字"]
        self.runner = runner
        monkeypatch.setattr(runner, "_screen_rules", lambda _game: rules)
        monkeypatch.setattr(runner, "_recognize_screen", self.look)
        monkeypatch.setattr(runner, "execute_step", self.act)
        monkeypatch.setattr(runner, "_capture_error_snapshot", lambda: "图")
        mine, real = threading.get_ident(), time.sleep

        def sleep(seconds: float) -> None:  # time 是全局的，别的测试留下的后台线程也会调到这里
            if threading.get_ident() == mine:
                self.clock += seconds
            else:
                real(seconds)

        monkeypatch.setattr(runner_module.time, "sleep", sleep)
        monkeypatch.setattr(runner_module.time, "monotonic", lambda: self.clock)

    def look(self, _rules, _game):
        self.clock += 0.1
        if self.script:
            self.script.pop(0)()
        return self.rules.get(self.at), self.texts

    def act(self, step: str, **_kwargs) -> bool:
        if step.startswith("sleep"):
            return True
        self.log.append((self.at, step))
        self.at = self.moves(self.at, step)
        return True

    def go(self, target: str, **params) -> bool:
        return self.runner._execute_ensure_screen(
            {"screen": target, **params}, game=SimpleNamespace(id="g"), stop_event=self.runner._stop_event, depth=0, max_depth=10
        )


SMALL_MOVES = {
    ("ask", "cancel"): "world", ("world", "menu"): "menu", ("world", "book"): "book", ("menu", "mail"): "mail",
    ("menu", "back"): "world", ("menu", "menubook"): "book", ("book", "back"): "world", ("mail", "back"): "menu", ("shop", "back"): "world",
}  # fmt: skip


@pytest.fixture
def small(monkeypatch):
    def build(start, **changes):
        table = {**SMALL_MOVES, **changes.pop("table", {})}

        def moves(at, step):
            return table.get((at, re.search(r'"(\w+)"', step).group(1)), at)

        return World(ScriptRunner(), monkeypatch, SMALL, start, moves)

    return build


def _pressed(world) -> list[str]:
    return [re.search(r'"(\w+)"', step).group(1) for _at, step in world.log]


def test_takes_the_shortest_way_and_backs_out_when_there_is_none(small) -> None:
    world = small("mail")
    assert world.go("book") and _pressed(world) == ["back", "menubook"]
    world = small("shop")
    assert world.go("mail") and _pressed(world) == ["back", "menu", "mail"]


def test_any_of_several_targets_will_do(small) -> None:
    world = small("menu")
    assert world.go("mail|menu") and world.log == []


def test_one_glimpse_of_the_target_is_not_arrival(small) -> None:
    world = small("menu")
    world.script = [lambda: None, lambda: setattr(world, "at", "book"), lambda: setattr(world, "at", "menu")]
    assert world.go("book")
    assert world.at == "book"


def test_missed_click_is_tried_again(small) -> None:
    world = small("menu")
    original, dropped = world.moves, []

    def moves(at, step):
        if "mail" in step and not dropped:
            dropped.append(step)
            return at
        return original(at, step)

    world.moves = moves
    assert world.go("mail") and _pressed(world) == ["mail", "mail"]


def test_wrong_click_recovers_from_wherever_it_landed(small) -> None:
    world = small("menu")
    original, wrong = world.moves, []

    def moves(at, step):
        if "mail" in step and not wrong:
            wrong.append(step)
            return "shop"
        return original(at, step)

    world.moves = moves
    assert world.go("mail") and _pressed(world) == ["mail", "back", "menu", "mail"]


def test_broken_way_is_swapped_for_another(small) -> None:
    world = small("world", table={("world", "book"): "world"})
    assert world.go("book")
    assert _pressed(world) == ["book", "menu", "menubook"]


def test_popup_on_the_way_is_closed_and_not_blamed_on_the_click(small) -> None:
    world = small("menu", table={("menu", "mail"): "ask", ("ask", "cancel"): "mail"})
    assert world.go("mail") and _pressed(world) == ["mail", "cancel"]


def test_going_round_in_circles_ends_with_the_whole_story(small) -> None:
    world = small("menu", table={("menu", "mail"): "shop"})
    with pytest.raises(RuntimeError) as caught:
        world.go("mail", timeout_seconds="600")
    text = str(caught.value)
    assert "菜单 → 商店 → 大世界" in text and "从「菜单」去「邮件」试了 3 次没到" in text
    assert len(world.log) < 40


def test_failure_carries_a_picture_and_the_way_walked(small, monkeypatch) -> None:
    world, details = small("menu", table={("menu", "mail"): "menu"}), []
    monkeypatch.setattr(world.runner, "_handle_step_failure", lambda _policy, _reason, detail, **_: details.append(detail) or True)
    world.go("mail")
    assert details[0]["error_screenshot"] == "图" and details[0]["trail"] == ["菜单", "大世界"] and "邮件" in details[0]["stuck_at_edge"]


def test_unknown_screen_waits_then_escapes_then_gives_up(small) -> None:
    world = small(None, table={(None, "Esc"): "world"})
    assert world.go("menu") and _pressed(world) == ["Esc", "menu"]
    world = small(None)
    with pytest.raises(RuntimeError, match="不认识的画面"):
        world.go("menu")
    assert _pressed(world) == ["Esc", "Esc"]


def test_stop_screen_is_never_touched(small) -> None:
    world = small("stop")
    with pytest.raises(RuntimeError, match="别处在玩"):
        world.go("world")
    assert world.log == []


def test_wait_screen_has_its_own_patience(small) -> None:
    world = small("slow")
    with pytest.raises(RuntimeError, match="还没打完"):
        world.go("world", timeout_seconds="600")
    assert world.log == [] and world.clock < 40


def test_slow_way_out_of_a_match_does_not_eat_the_deadline(monkeypatch) -> None:
    def moves(at, _step):
        world.clock += 400  # 等这一战打完再退出去
        return "cw_modes"

    world = World(ScriptRunner(), monkeypatch, STARRAIL, "cw_match", moves)
    assert world.go("cw_modes", timeout_seconds="60") and len(world.log) == 1


def test_moving_download_is_waited_for_past_the_deadline(small) -> None:
    world = small("load")

    def tick(percent):
        world.texts = [f"正在下载 {percent}%", "3.2MB/s"]
        world.clock += 50
        if percent == 60:
            world.at = "world"

    world.script = [lambda percent=percent: tick(percent) for percent in range(61)]
    assert world.go("world", timeout_seconds="60")

    world = small("load")
    world.texts = ["正在下载 10%", "3.2MB/s"]
    with pytest.raises(RuntimeError, match="下载"):
        world.go("world", timeout_seconds="60")
    assert world.clock < 70


def test_speed_is_not_progress() -> None:
    assert progress_text(["12.5 % 已完成", "1.2GB/8.4GB", "速度 3.4 MB/s", "4.7.0"]) == "12.5 % 1.2GB 8.4GB"


def test_unknown_target_lists_the_choices(small) -> None:
    with pytest.raises(ValueError, match="没有画面「nope」"):
        small("world").go("menu|nope")
    with pytest.raises(ValueError, match="不存在的画面"):
        parse_rules({"screens": [{"id": "a", "all": ["x"], "go": {"b": []}}]})


# ---- 星铁登记的画面 ----


def _starrail_moves(at, step):
    """按规则写的走：做 go 的第一步就到那里，做 leave 的第一步就退一层。"""
    rule = BY_ID[at]
    for there, steps in rule.go.items():
        if steps[0] == step:
            # 指南里的路要点两下，前一下只是选中
            return there if len([item for item in steps if not item.startswith("sleep")]) == 1 else ("_", there, 1)
    if rule.leave and rule.leave[0] == step:
        return PARENTS.get(at, "world")
    raise AssertionError(f"{at} 不该做 {step}")


PARENTS = {
    "cw_leave": "cw_modes", "cw_match": "cw_modes", "cw_detail": "cw_modes", "cw_boss": "cw_modes", "cw_odds": "cw_match", "cw_equip": "cw_match",
    "cw_side": "cw_match", "cw_aura": "cw_modes", "cw_battle_end": "cw_modes", "cw_difficulty": "cw_modes", "cw_modes": "cw_lobby",
    "cw_ranks": "cw_modes", "cw_guide": "cw_modes", "cw_rules": "cw_modes", "assignments": "menu", "honor": "menu", "mail": "menu",
    "stage_enter": "world", "stage_team": "stage_enter",
}  # fmt: skip


@pytest.mark.parametrize("start", STARTS)
def test_starrail_reaches_every_target_from_everywhere(start, monkeypatch) -> None:
    for target in TARGETS:
        half: list = []

        def moves(at, step, half=half):
            if half and at == half[0]:  # 走到一半的多步路
                _here, there, left = half
                half[2] = left - 1
                if half[2] == 0:
                    half.clear()
                    return there
                return at
            landed = _starrail_moves(at, step)
            if isinstance(landed, tuple):
                there = landed[1]
                rest = len([item for item in BY_ID[at].go[there] if not item.startswith("sleep")]) - 1
                half[:] = [at, there, rest]
                return at
            return landed

        world = World(ScriptRunner(), monkeypatch, STARRAIL, start, moves)
        assert world.go(target, timeout_seconds="300"), f"{start} → {target}"
        assert world.at == target


def test_starrail_can_be_asked_for_the_usual_pages() -> None:
    wanted = {"world", "menu", "guide_daily", "guide_survival", "guide_cosmos", "cw_lobby", "cw_modes", "mail", "assignments", "honor", "map", "backpack"}
    assert wanted <= set(TARGETS)
    assert not [rule.id for rule in destinations(STARRAIL) if rule.forbidden]


def test_unproven_screens_only_ever_press_esc() -> None:
    for rule in STARRAIL:
        if not rule.calibrated:
            assert not rule.go, rule.id
            assert all(step.startswith(("press_scan_codes(scan_code=\"Esc\")", "sleep(")) for step in rule.leave), rule.id
    raw = json.loads((ROOT / "workspace/games/starrail/screens.json").read_text(encoding="utf-8"))["screens"]
    assert not [item["id"] for item in raw if item.get("calibrated") is False and not item.get("source")]


def test_nothing_gives_up_progress_or_spends() -> None:
    steps = " ".join(step for rule in STARRAIL for step in (*rule.leave, *(item for steps in rule.go.values() for item in steps)))
    assert not re.search("放弃|结束并结算|充值|购买|跃迁|确认支付", steps)
    for name in ("kicked", "login", "banned", "maintenance", "download_ask", "battle_paused", "cw_pick", "sim_run"):
        assert BY_ID[name].kind == "stop" and BY_ID[name].reason and not BY_ID[name].leave
    for name in ("cw_match", "cw_aura", "cw_boss", "cw_battle_end", "cw_detail"):
        assert BY_ID[name].leave[0] == 'auto_chess(action="leave")', name  # 对局里只存进度退出
    assert BY_ID["cw_battle"].kind == BY_ID["battle"].kind == "wait"


def test_page_that_stays_put_never_blocks_other_routes() -> None:
    route = Route(STARRAIL, ["guide_cosmos"])
    assert route.next_hop("world") == "guide_daily"
    for _ in range(3):
        route.missed(("world", "guide_daily"))
    assert route.next_hop("world") is None


def _at(text: str, x: float, y: float):
    from gamesight.core.contracts import Rect
    from gamesight.vision.ocr import TextLine

    return TextLine(text=text, score=0.9, box=Rect(int(x * 1920) - 10, int(y * 1080) - 5, 20, 10))


# 文字和位置取自实机画面；official 的几条取自游戏公开文本
@pytest.mark.parametrize(
    ("screen", "lines"),
    [
        ("world", [("朝露公馆", 0.06, 0.02), ("27ms", 0.955, 0.09), ("货币战争", 0.66, 0.56)]),
        ("guide_daily", [("星际和平指南", 0.09, 0.04), ("每日实训", 0.08, 0.07), ("前往", 0.4, 0.76)]),
        ("guide_cosmos", [("星际和平指南", 0.09, 0.04), ("旷宇纷争", 0.08, 0.07), ("差分宇宙", 0.2, 0.43)]),
        ("cw_lobby", [("货币战争", 0.06, 0.09), ("开始「货币战争」", 0.82, 0.89), ("羁绊链路", 0.95, 0.41)]),
        ("cw_modes", [("货币战争", 0.08, 0.04), ("结束并结算", 0.72, 0.88), ("继续进度", 0.88, 0.88)]),
        ("cw_match", [("备战阶段", 0.15, 0.06), ("出战", 0.95, 0.68), ("收起", 0.85, 0.90), ("33ms", 0.96, 0.97)]),
        ("cw_aura", [("备战阶段", 0.25, 0.04), ("返回主角选择", 0.93, 0.05), ("商店", 0.85, 0.90)]),
        ("cw_side", [("补给阶段", 0.5, 0.14), ("返回备战界面", 0.93, 0.05), ("确认", 0.89, 0.90)]),
        ("cw_pick", [("投资环境", 0.5, 0.08), ("确认", 0.57, 0.90)]),
        ("cw_leave", [("提示", 0.40, 0.30), ("是否中断挑战并保存当前进度？", 0.50, 0.37), ("放弃并结算", 0.40, 0.68), ("暂时离开", 0.62, 0.68)]),
        ("menu", [("委托", 0.80, 0.40), ("无名勋礼", 0.80, 0.60)]),
        ("mail", [("邮件", 0.07, 0.04), ("全部领取", 0.2, 0.9)]),
        ("kicked", [("提示", 0.5, 0.3), ("账号已经在其它设备登录，此设备账号被强制下线", 0.5, 0.5), ("确认", 0.5, 0.65)]),
        ("offline", [("提示", 0.5, 0.3), ("与服务器断开连接，请重新登录", 0.5, 0.5), ("确认", 0.5, 0.65)]),
        ("quit_ask", [("是否退出关卡？", 0.5, 0.5)]),
        ("confirm", [("提示", 0.5, 0.3), ("取消", 0.4, 0.65), ("确认", 0.6, 0.65)]),
        ("payment", [("商店", 0.07, 0.04), ("确认支付", 0.6, 0.65)]),
    ],
)
def test_starrail_screens_are_told_apart(screen, lines) -> None:
    assert recognize(STARRAIL, [_at(*line) for line in lines], (1920, 1080)).id == screen


def test_click_can_use_a_share_of_the_window(monkeypatch) -> None:
    runner, clicks = ScriptRunner(), []
    monkeypatch.setattr(runner, "_latest_match_frame", lambda: (np.zeros((720, 1280, 3), np.uint8), None, (0, 0)))
    monkeypatch.setattr(runner, "_resolve_screen_point", lambda x, y, _game: clicks.append((x, y)) or (x, y))
    monkeypatch.setattr(runner, "_get_controller", lambda: None)
    monkeypatch.setattr(text_reader, "read", lambda *_a, **_kw: [])
    assert runner.execute_step('click(at="0.5 0.25")')
    assert clicks == [(640, 180)]


@pytest.mark.parametrize("screen", ["kicked", "banned", "login", "maintenance"])
def test_account_screens_stop_without_asking_anyone(monkeypatch, screen) -> None:
    world = World(ScriptRunner(), monkeypatch, STARRAIL, screen, lambda at, _step: at)
    with pytest.raises(RuntimeError) as caught:
        world.go("world")
    assert caught.value.expected and world.log == []  # expected 的失败不求助，什么也没点
    assert not world.runner._worth_asking("ensure_screen", caught.value)


def test_notice_mentioning_maintenance_is_not_maintenance() -> None:
    from gamesight.vision import ocr
    from gamesight.vision.ocr import Rect

    def seen(*texts):
        return [ocr.TextLine(text, 0.99, Rect(900, 100 + 60 * i, 200, 20)) for i, text in enumerate(texts)]

    rule = BY_ID["maintenance"]
    assert rule.matches(seen("服务器维护中"), (1920, 1080)) and not rule.matches(seen("游戏公告", "停服维护补偿"), (1920, 1080))


# ---- 跑完回到、网页上的「回到……」 ----


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    from gamesight.profiles import GameProfile, ProfileRegistry, ScriptProfile
    from gamesight.storage import AppPaths

    registry = ProfileRegistry(paths=AppPaths.for_project(tmp_path))
    registry.upsert_game(GameProfile("g", "游戏", process_name="g.exe"))
    folder = registry.paths.workspace_dir / "games" / "g"
    rules = [
        {"id": "world", "name": "大世界", "all": ["x"], "go": {"menu": [_step("m")]}},
        {"id": "menu", "name": "菜单", "all": ["y"], "leave": [_step("Esc")]},
        {"id": "ask", "name": "确认框", "kind": "popup", "all": ["z"], "leave": [_step("Esc")]},
    ]
    (folder / "screens.json").write_text(json.dumps({"screens": rules}, ensure_ascii=False), encoding="utf-8")
    registry.upsert_script(ScriptProfile("a", "g", "甲", steps=("sleep(seconds=0)",)))
    return registry


def _spy(monkeypatch, fail=False) -> list[str]:
    steps: list[str] = []

    def step(_self, expr, *_args, **_kwargs):
        steps.append(expr)
        if fail and expr.startswith("ensure_screen"):
            raise RuntimeError("走不回去")
        return True

    monkeypatch.setattr(ScriptRunner, "execute_step", step)
    return steps


def test_finish_at_only_takes_reachable_screens(workspace) -> None:
    from gamesight.profiles import ScriptProfile, TaskProfile

    for bad in ("ask", "nope"):
        with pytest.raises(ValueError, match="跑完回到"):
            workspace.upsert_script(ScriptProfile("a", "g", "甲", finish_at=bad))
    workspace.upsert_task(TaskProfile("t", "g", "任务", scripts=("a",), finish_at="menu"))
    assert workspace.tasks()[0].finish_at == "menu"
    assert "finish_at" not in workspace.scripts()[0].json()


def test_finish_at_runs_last_and_failing_it_does_not_undo_the_work(workspace, monkeypatch) -> None:
    from gamesight.profiles import ScriptProfile, TaskProfile

    script = workspace.upsert_script(ScriptProfile("a", "g", "甲", steps=("sleep(seconds=0)",), finish_at="world"))
    task = workspace.upsert_task(TaskProfile("t", "g", "任务", scripts=("a",), finish_at="menu"))
    steps, runner = _spy(monkeypatch), ScriptRunner(profile_registry=workspace)
    assert runner.run_script(script)
    assert steps == ["sleep(seconds=0)", 'ensure_screen(screen="world", on_failure="skip")']
    steps.clear()
    assert runner.run_task(task, {"a": script})  # 任务里只听任务的
    assert steps == ["sleep(seconds=0)", 'ensure_screen(screen="menu", on_failure="skip")']
    _spy(monkeypatch, fail=True)
    assert runner.run_task(task, {"a": script}) and runner.get_status().status == "completed"


def test_web_goto_goes_through_the_normal_run(workspace, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from gamesight.web import app as web

    started: list = []
    monkeypatch.setattr(web, "profile_registry", workspace)
    monkeypatch.setattr(web.script_runner, "run_script", lambda script, game, **kw: started.append((script, game, kw)))
    monkeypatch.setattr(web, "_process_is_running", lambda _name: True)
    client = TestClient(web.app, base_url="http://127.0.0.1:8787")
    listed = {item["id"]: item for item in client.get("/api/games/g/screens").json()["screens"]}
    assert listed["menu"]["destination"] and not listed["ask"]["destination"]
    assert client.post("/api/games/g/goto", json={"screen": "ask"}).status_code == 422
    reply = client.post("/api/games/g/goto", json={"screen": "menu"})
    assert reply.status_code == 200 and reply.json()["run_id"]
    script, game, _kw = started[0]
    assert script.steps[-1] == 'ensure_screen(screen="menu")' and game.id == "g"
    monkeypatch.setattr(web, "_process_is_running", lambda _name: False)
    assert client.post("/api/games/g/goto", json={"screen": "menu"}).status_code == 409


def test_web_save_keeps_finish_at_from_older_pages(workspace, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from gamesight.web import app as web

    monkeypatch.setattr(web, "profile_registry", workspace)
    client = TestClient(web.app, base_url="http://127.0.0.1:8787")
    body = {"id": "t", "game_id": "g", "name": "任务", "scripts": ["a"]}
    assert client.put("/api/tasks", json={**body, "finish_at": "menu"}).json()["task"]["finish_at"] == "menu"
    assert client.put("/api/tasks", json=body).json()["task"]["finish_at"] == "menu"
    assert "finish_at" not in client.put("/api/tasks", json={**body, "finish_at": ""}).json()["task"]
