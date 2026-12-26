"""羁绊任务：认出哪些没做、挑能完成的攻略、后期阵容顾着它。"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from gamesight.autochess.engine import Planner
from gamesight.autochess.guides import rank_guides
from gamesight.autochess.links import LinkStore, LinkTask, guide_tasks, parse_links, read_total, title_counts
from gamesight.autochess.models import GameState, Unit
from gamesight.autochess.perception import Look
from gamesight.autochess.profile import load_profile
from gamesight.core.contracts import Rect
from gamesight.vision.ocr import TextLine

FOLDER = Path(__file__).parents[1] / "workspace" / "games" / "starrail" / "autochess"
WIDTH, HEIGHT = 1920, 1080


@pytest.fixture
def profile():
    return load_profile(FOLDER)


def _page(cards: list[tuple[float, str, list[tuple[float, str, bool]]]]) -> Look:
    """cards：中线、羁绊名、每行（高度、文字、做完没有）。位置照真机截图。"""

    frame = np.full((HEIGHT, WIDTH, 3), 90, np.uint8)
    lines = []

    def write(text: str, x: float, y: float) -> None:
        lines.append(TextLine(text, 0.99, Rect(round(x * WIDTH) - 40, round(y * HEIGHT) - 10, 80, 20), ()))

    for middle, name, rows in cards:
        write(name, middle, 0.456)
        for y, text, done in rows:
            write(text, middle - 0.053, y)
            if "激活" in text:
                x, top = round((middle + 0.018) * WIDTH), round((y - 0.025) * HEIGHT)
                frame[top : top + 45, x : x + 65] = 128 if done else 185
    write("已获取：340/1340", 0.12, 0.91)
    return Look(frame, lines, None, [line.text for line in lines])


def test_reads_what_is_left_and_skips_half_shown_cards(profile):
    look = _page([
        (0.145, "千星商会", [
            (0.519, "激活【2三星】千星", True), (0.543, "商会", False), (0.669, "标准博弈限定", False),
            (0.705, "投资大师及以上职级", False), (0.729, "激活【4三星】千星", False),
        ]),
        (0.361, "云上五骁", [(0.531, "激活3云上五骁", False), (0.607, "激活5云上五骁", False)]),
        (0.93, "梦境交织", [(0.531, "激活2梦境", True)]),
    ])  # fmt: skip
    assert parse_links(look, profile) == [
        LinkTask("千星商会", 2, False, True), LinkTask("千星商会", 4, True, False),
        LinkTask("云上五骁", 3), LinkTask("云上五骁", 5),
    ]  # fmt: skip
    assert read_total(look) == (340, 1340)


def test_store_keeps_progress_and_expires_with_the_season(tmp_path):
    path = tmp_path / "links.json"
    LinkStore(path, "4.7").replace([LinkTask("连击", 4, done=True), LinkTask("连击", 6), LinkTask("连击", 6, True)])
    store = LinkStore.load(path, "4.7")
    assert store.progress == "1/3"
    assert store.open(ranked=False) == [LinkTask("连击", 6)]
    assert store.open(ranked=True) == [LinkTask("连击", 6), LinkTask("连击", 6, True)]
    assert LinkStore.load(path, "4.8").tasks == []


def test_title_counts_when_a_unit_was_not_recognised(profile):
    guide = {"title": "【5云上五骁4反击】刃主C", "likes": 1, "units": [{"name": "未知", "cost": 0, "star": 2}]}
    tasks = [LinkTask("云上五骁", 3), LinkTask("云上五骁", 5, True), LinkTask("反击", 4), LinkTask("追击", 5)]
    assert title_counts(profile, guide["title"]) == {"云上五骁": 5, "反击": 4}
    assert guide_tasks(profile, guide, tasks) == tasks[:3]


def test_three_star_and_exact_bonds_are_counted_the_way_the_game_does(profile):
    guide = {"title": "", "units": [{"name": name, "star": 2 + (name == "真珠")} for name in ("真珠", "托帕", "爻光")]}
    assert guide_tasks(profile, guide, [LinkTask("千星商会", 1), LinkTask("千星商会", 2)]) == [LinkTask("千星商会", 1)]


def test_guide_that_finishes_more_tasks_wins_only_with_the_goal(profile):
    def guide(title, likes, *names):
        return {"title": title, "likes": likes, "units": [{"name": name, "cost": profile.units[name].cost, "star": 1} for name in names]}

    popular, useful = guide("【4连击】热门", 90000, "那刻夏", "刻律德菈"), guide("【4反击】冷门", 300, "万敌", "云璃")
    tasks = [LinkTask("反击", 2), LinkTask("反击", 4), LinkTask("反击", 4, True)]
    assert rank_guides(profile, GameState(), [popular, useful])[0].guide is popular
    best = rank_guides(profile, GameState(), [popular, useful], tasks)[0]
    assert best.guide is useful and "3 个羁绊任务" in best.why


def _late_game(profile, node: int) -> GameState:
    state = GameState(gold=0, level=6, hp=90, plane=3, node=node, capacity=6)
    for index, name in enumerate(("流萤", "镜流", "忘归人")):
        state.front[index] = Unit(profile.units[name], 2)
    for index, name in enumerate(("刻律德菈", "缇宝", "真珠")):
        state.back[index] = Unit(profile.units[name], 2)
    for index, name in enumerate(("符玄", "砂金")):
        state.bench[index] = Unit(profile.units[name], 1)
    return state


def test_last_fights_field_the_bond_even_when_two_swaps_are_needed(profile):
    state, planner = _late_game(profile, 7), Planner(profile)
    state.last_node_of_plane = True
    profile.strategy["link_worth"]["final"] = 6.0

    def guards(planner):
        planner.begin_phase()
        planner.decide(state)
        return sum("守护" in state.at(slot).info.bonds for slot in planner.best_lineup(state).slots)

    assert guards(planner) < 3
    planner.adopt({"title": "三守护", "units": [{"name": name, "star": 1} for name in ("符玄", "砂金", "真珠")]})
    alone = guards(planner)
    planner.links = [LinkTask("守护", 3), LinkTask("守护", 3, True)]
    assert guards(planner) == 3 and alone <= 3


def test_a_reward_waiting_to_be_collected_counts_as_done(profile):
    look = _page([(0.361, "群攻", [
        (0.531, "激活4群攻", False), (0.607, "激活6群攻", False), (0.669, "标准博弈限定", False),
        (0.717, "投资大师及以上职级", False), (0.741, "激活6群攻", False),
    ])])  # fmt: skip
    for y in (0.531, 0.729):  # 第二个是两行字，红点按两行中间算
        x, top = round((0.361 + 0.0469) * WIDTH), round((y - 0.0194) * HEIGHT)
        look.frame[top - 14 : top + 14, x - 14 : x + 14] = (40, 40, 220)
    tasks = parse_links(look, profile)
    assert [(task.need, task.ranked, task.done, task.waiting) for task in tasks] == [(4, False, True, True), (6, False, False, False), (6, True, True, True)]
