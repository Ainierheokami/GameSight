"""自走棋在画面偶尔认错、拖动偶尔丢失、数字晚一拍时也不能白输或停机；画面都是合成的。"""

from __future__ import annotations

import random

import pytest

from gamesight.autochess.engine import Planner
from gamesight.autochess.models import FRONT, GameState, Unit
from test_autochess_session import FakeGame, _profile, _session


@pytest.fixture(scope="module")
def profile():
    return _profile()


def _random_board(profile, seed: int) -> GameState:
    rng = random.Random(seed)
    level = rng.randint(3, 10)
    state = GameState(plane=rng.randint(1, 3), node=rng.randint(1, 9), level=level, capacity=min(10, level + rng.choice([0, 0, 1])))
    pool = rng.sample(list(profile.units.values()), rng.randint(2, 14))

    def unit() -> Unit:
        return Unit(rng.choice(pool), rng.choice([1, 1, 1, 2, 3]), rng.choice([0, 0, 1, 3]))

    for area in ("front", "back"):
        for index in range(len(state.area(area))):
            if state.fielded < state.capacity and rng.random() < 0.5:
                state.area(area)[index] = unit()
    state.bench = [unit() if rng.random() < 0.6 else None for _ in state.bench]
    return state


def test_random_boards_always_settle_with_every_place_filled(profile) -> None:
    for seed in range(120):
        state, planner = _random_board(profile, seed), Planner(profile)
        if not state.units():
            continue
        planner.target = planner.closest(state)
        for _ in range(40):
            action = planner._arrange(state)
            if action is None:
                break
            source, target = state.at(action.source), state.at(action.target)
            state.put(action.target, source)
            state.put(action.source, target)
        else:
            pytest.fail(f"第 {seed} 个棋盘一直在换位置")
        assert state.fielded >= min(state.capacity, len({unit.name for unit in state.units()})), seed
        assert state.units("front"), seed
        wanted = planner.best_lineup(state).slots
        stranded = [unit.name for slot, unit in state.slots("back") if unit.info.position == FRONT and slot in wanted]
        assert not stranded or len(state.units("front")) == len(state.front), (seed, stranded)


def test_never_fights_short_handed_when_some_drags_are_lost() -> None:
    for seed in range(2):
        game = FakeGame(_profile(), seed=seed, nodes=5)
        click, drag = game.click, game.drag
        short, tried = [], []

        def lossy(start, end, reason, game=game, drag=drag, tried=tried):
            if game.screen == "prep":
                tried.append(reason)
                if len(tried) % 3 == 2:  # 每三次丢一次
                    return
            drag(start, end, reason)

        def watched(x, y, reason, game=game, click=click, short=short):
            state = game.sim.state
            if reason == "出战" and state.fielded < min(state.capacity, len({unit.name for unit in state.units()})):
                short.append((state.plane, state.node))
            click(x, y, reason)

        game.drag, game.click = lossy, watched
        assert _session(game, choices="auto").run().games == 1
        assert len(tried) >= 2 and short == [] and game.asked == []


def test_a_card_name_missed_now_and_then_does_not_stop_the_game() -> None:
    game, rng = FakeGame(_profile(), nodes=5), random.Random(5)
    real, missed = game.frame, []

    def frame():
        shown = real()
        names = [line for line in game.lines if game.screen == "shop" and line.text in game.profile.units]
        if names and rng.random() < 0.15:
            missed.append(rng.choice(names))
            game.lines.remove(missed[-1])
        return shown

    game.frame = frame
    assert _session(game, choices="auto").run().games == 1
    assert missed and game.asked == []


def test_gold_that_changes_a_moment_after_selling_is_harmless() -> None:
    game = FakeGame(_profile(), seed=2, nodes=8)
    apply, write, box = game.sim.apply, game._write, game.profile.ui["regions"]["gold"]["box"]
    sold_at, before, sold = -99.0, 0, 0

    def slow_apply(action):
        nonlocal sold_at, before, sold
        if action.kind == "sell":
            sold_at, before, sold = game.now, game.sim.state.gold, sold + 1
        return apply(action)

    def slow_write(text, where):
        write(str(before) if where == box and game.now - sold_at < 1.0 else text, where)

    game.sim.apply, game._write = slow_apply, slow_write
    assert _session(game, choices="auto").run().games == 1
    assert sold and game.asked == []
