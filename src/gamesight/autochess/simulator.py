"""简化的对局模拟：只用来找死循环、非法操作，以及和简单打法比较。

战斗强弱、敌人成长、部分升级经验都是假设（写在 ``ASSUMED`` 里），胜率不代表真实游戏里的胜率。
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
import random

from gamesight.autochess.engine import MAX_ITEMS, Planner
from gamesight.autochess.models import BACK, FRONT, Action, GameState, Unit, UnitInfo, merge_units
from gamesight.autochess.profile import ChessProfile, load_profile

# 没有公开来源的数值，只在模拟里用
ASSUMED = {
    "exp_need": {1: 2, 2: 2, 3: 4, 4: 6, 5: 20, 6: 28, 7: 40, 8: 60, 9: 76},
    "nodes": {1: 9, 2: 8, 3: 7},
    "copies": {1: 24, 2: 20, 3: 16, 4: 12, 5: 9, 7: 9},
    "start_gold": 3,
    "start_level": 3,
    "enemy_base": 6.5,
    "enemy_growth": 1.155,
    "boss_factor": 1.25,
}
Policy = Callable[["Simulation"], Action]


class IllegalAction(RuntimeError):
    pass


@dataclass(slots=True)
class GameResult:
    won: bool
    plane: int
    node: int
    hp: int
    level: int
    actions: int
    longest_phase: int
    kinds: Counter = field(default_factory=Counter)


class Simulation:
    def __init__(self, profile: ChessProfile, seed: int, difficulty: float = 1.0) -> None:
        self.profile = profile
        self.rng = random.Random(seed)
        self.difficulty = difficulty
        self.state = GameState(gold=ASSUMED["start_gold"], level=ASSUMED["start_level"], hp=int(profile.rules["match"]["start_hp"]))
        self.pool = [info for info in profile.units.values() if 1 <= info.cost <= 5]
        # 站位没有公开资料的角色，每局随机给一个，考验引擎能不能应付
        self.pool = [
            UnitInfo(i.name, i.cost, i.bonds, i.position or self.rng.choice(("front", "back", "both")), i.aliases, self.rng.random() < 0.4)
            for i in self.pool
        ]
        self.taken: Counter[str] = Counter()
        self._sync()
        for info in self.rng.sample([i for i in self.pool if i.cost == 1], 3) + self.rng.sample([i for i in self.pool if i.cost == 3], 1):
            self._gain(info)
        self.roll()

    def _sync(self) -> None:
        self.state.capacity = min(self.state.level, len(self.state.front) + len(self.state.back))
        self.state.exp_need = ASSUMED["exp_need"].get(self.state.level)

    def _gain(self, info: UnitInfo) -> None:
        slot = self.state.free_slot("bench")
        if slot is None:
            if self.state.copies(info.name) < 2:
                raise IllegalAction("备战席满了还买")
            self.state.bench.append(Unit(info))
            merge_units(self.state)
            self.state.bench = [unit for unit in self.state.bench[:9]]
        else:
            self.state.put(slot, Unit(info))
            merge_units(self.state)
        self.taken[info.name] += 1

    def roll(self) -> None:
        odds = self.profile.rules["shop"]["odds"][str(self.state.level)]
        maxed = {unit.name for unit in self.state.units() if unit.star >= 3}
        shop: list[UnitInfo | None] = []
        for _ in range(int(self.profile.rules["shop"]["size"])):
            cost = self.rng.choices((1, 2, 3, 4, 5), weights=odds)[0]
            options = [i for i in self.pool if i.cost == cost and i.name not in maxed]
            weights = [max(0, ASSUMED["copies"][i.cost] - self.taken[i.name]) for i in options]
            shop.append(self.rng.choices(options, weights=weights)[0] if any(weights) else None)
        self.state.shop = shop

    def _add_exp(self, amount: int) -> None:
        state = self.state
        state.exp += amount
        while state.level < self.profile.max_level and state.exp >= ASSUMED["exp_need"][state.level]:
            state.exp -= ASSUMED["exp_need"][state.level]
            state.level += 1
        self._sync()

    def _pay(self, amount: int) -> None:
        if amount > self.state.gold:
            raise IllegalAction(f"只有 {self.state.gold} 金币，要花 {amount}")
        self.state.gold -= amount

    def apply(self, action: Action) -> None:
        state = self.state
        if action.kind == "buy":
            if not 0 <= action.index < len(state.shop) or (info := state.shop[action.index]) is None:
                raise IllegalAction("买了空的商店格子")
            self._pay(info.cost)
            state.shop[action.index] = None
            self._gain(info)
        elif action.kind == "refresh":
            if state.free_refresh > 0:
                state.free_refresh -= 1
            else:
                self._pay(state.refresh_cost or self.profile.refresh_cost)
            self.roll()
        elif action.kind == "buy_exp":
            if state.level >= self.profile.max_level:
                raise IllegalAction("满级了还买经验")
            self._pay(self.profile.exp_cost)
            self._add_exp(self.profile.exp_gain)
        elif action.kind == "sell":
            unit = state.at(action.source) if action.source else None
            if unit is None:
                raise IllegalAction("卖了空位")
            state.put(action.source, None)
            state.gold += self.profile.sell_price(unit.info.cost, unit.star)
            state.spare_items += unit.items
            self.taken[unit.name] -= 3 ** (unit.star - 1)
        elif action.kind == "move":
            if action.source is None or action.target is None or action.source == action.target:
                raise IllegalAction("移动没有起点或终点")
            moving, other = state.at(action.source), state.at(action.target)
            if moving is None:
                raise IllegalAction("移动了空位")
            if action.source.area == "bench" and action.target.area != "bench" and other is None and state.fielded >= state.capacity:
                raise IllegalAction("上场人数超了")
            state.put(action.target, moving)
            state.put(action.source, other)
        elif action.kind == "tool":
            raise IllegalAction("模拟里没有道具")
        elif action.kind == "equip":
            unit = state.at(action.target) if action.target else None
            if unit is None or state.spare_items <= 0 or unit.items >= MAX_ITEMS:
                raise IllegalAction("装备没法给")
            state.put(action.target, Unit(unit.info, unit.star, unit.items + 1))
            state.spare_items -= 1
        elif action.kind != "fight":
            raise IllegalAction(f"不认识的动作 {action.kind}")

    def _strength(self) -> float:
        """和引擎的打分故意不是同一个公式，免得自己给自己出题。"""

        state = self.state
        total, members = 0.0, Counter()
        seen: set[str] = set()
        for slot, unit in state.slots("front", "back"):
            value = unit.info.cost**0.7 * 2.1 ** (unit.star - 1) * (0.9 if unit.info.trial else 1.0) * (1 + 0.12 * unit.items)
            if unit.info.position == FRONT and slot.area == "back":
                value *= 0.1
            elif unit.info.position == BACK and slot.area == "front":
                value *= 0.55
            total += value
            if unit.name not in seen:
                seen.add(unit.name)
                members.update(unit.info.bonds)
        if not state.units("front"):
            return 0.0
        active = 0
        for name, count in members.items():
            tiers = self.profile.bonds[name].tiers
            active += sum(1 for tier in tiers if tier <= count and tier >= 2)
        return total * (1 + 0.08 * active)

    def fight(self, step: int, boss: bool) -> None:
        state = self.state
        enemy = ASSUMED["enemy_base"] * ASSUMED["enemy_growth"] ** step * (ASSUMED["boss_factor"] if boss else 1.0) * self.difficulty
        ratio = self._strength() * self.rng.uniform(0.85, 1.15) / enemy
        state.last_fight_lost = ratio < 1
        if ratio < 1:
            state.hp -= max(2, round((1 - ratio) * (45 if boss else 28)))
            state.streak = 0
        else:
            state.streak += 1
        # 利息按战斗结束时手里的钱算
        state.gold += int(self.profile.rules["income"]["base"]) + self.profile.interest(state.gold) + self.profile.streak_bonus(state.streak)
        self._add_exp(int(self.profile.rules["exp"]["per_battle"]))
        if step % 3 == 1:
            state.spare_items += 1

    def play(self, policy: Policy, begin_phase: Callable[[], None] = lambda: None, limit: int = 200) -> GameResult:
        state, step, kinds, longest = self.state, 0, Counter(), 0
        planes = int(self.profile.rules["match"]["planes"])
        for plane in range(1, planes + 1):
            for node in range(1, ASSUMED["nodes"][plane] + 1):
                state.plane, state.node = plane, node
                state.last_node_of_plane = node == ASSUMED["nodes"][plane]
                begin_phase()
                count = 0
                while (action := policy(self)).kind != "fight":
                    count += 1
                    if count > limit:
                        raise RuntimeError(f"{plane}-{node} 备战阶段做了 {limit} 个动作还没出战")
                    kinds[action.kind] += 1
                    self.apply(action)
                longest = max(longest, count)
                self.fight(step, state.last_node_of_plane)
                step += 1
                if state.hp <= 0:
                    return GameResult(False, plane, node, 0, state.level, sum(kinds.values()), longest, kinds)
                self.roll()
        return GameResult(True, planes, state.node, state.hp, state.level, sum(kinds.values()), longest, kinds)


def play_engine(profile: ChessProfile, seed: int, difficulty: float = 1.0) -> GameResult:
    planner = Planner(profile)
    return Simulation(profile, seed, difficulty).play(lambda sim: planner.decide(sim.state), planner.begin_phase)


def _deploy(sim: Simulation) -> Action | None:
    state = sim.state
    bench = state.slots("bench")
    if bench and state.fielded < state.capacity:
        target = state.free_slot("front") or state.free_slot("back")
        if target is not None:
            return Action("move", source=bench[0][0], target=target)
    return None


def play_greedy(profile: ChessProfile, seed: int, difficulty: float = 1.0) -> GameResult:
    """有钱就从左到右买，满了就上，剩下的钱升级：不看羁绊、站位、利息。"""

    def policy(sim: Simulation) -> Action:
        state = sim.state
        if state.free_slot("bench") is None:
            return Action("sell", source=state.slots("bench")[0][0])
        for index, info in enumerate(state.shop):
            if info is not None and info.cost <= state.gold and len(state.units("bench")) < 7:
                return Action("buy", index=index)
        if state.gold >= profile.exp_cost and state.level < profile.max_level:
            return Action("buy_exp")
        return _deploy(sim) or Action("fight")

    return Simulation(profile, seed, difficulty).play(policy)


def play_random(profile: ChessProfile, seed: int, difficulty: float = 1.0) -> GameResult:
    rng = random.Random(seed + 1)

    def policy(sim: Simulation) -> Action:
        state = sim.state
        options: list[Action] = [Action("fight")]
        if state.free_slot("bench"):
            options += [Action("buy", index=i) for i, info in enumerate(state.shop) if info and info.cost <= state.gold]
        else:
            options.append(Action("sell", source=rng.choice(state.slots("bench"))[0]))
        if state.gold >= profile.refresh_cost:
            options.append(Action("refresh"))
        return _deploy(sim) or rng.choice(options)

    return Simulation(profile, seed, difficulty).play(policy)


def compare(profile: ChessProfile, games: int, difficulty: float = 1.0, start: int = 0) -> dict[str, dict[str, float]]:
    table = {}
    for name, play in (("engine", play_engine), ("greedy", play_greedy), ("random", play_random)):
        results = [play(profile, seed, difficulty) for seed in range(start, start + games)]
        table[name] = {
            "games": games,
            "win_rate": sum(r.won for r in results) / games,
            "avg_hp": sum(r.hp for r in results) / games,
            "avg_reached": sum((r.plane - 1) * 9 + r.node for r in results) / games,
            "longest_phase": max(r.longest_phase for r in results),
        }
    return table


def main() -> None:
    parser = argparse.ArgumentParser(description="跑简化模拟，比较决策引擎和简单打法（不代表真实胜率）")
    parser.add_argument("folder", type=Path, help="自走棋数据目录，如 workspace/games/<游戏>/autochess")
    parser.add_argument("--games", type=int, default=200)
    parser.add_argument("--difficulty", type=float, default=1.0)
    args = parser.parse_args()
    print("模拟里的战斗强弱是假设值，下面的胜率不是真实游戏的胜率。")
    for name, row in compare(load_profile(args.folder), args.games, args.difficulty).items():
        print(name, " ".join(f"{key}={value:.2f}" for key, value in row.items()))


if __name__ == "__main__":
    main()
