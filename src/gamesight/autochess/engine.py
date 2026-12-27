"""备战阶段的决策：看一份状态，给出下一个动作。纯逻辑，不碰画面。

思路：先保证上场人数和站位，再凑羁绊、升星；钱平时留够利息，血量告急或最后一战才花光。
阵容不写死，每次都从手上和商店里的角色现算哪几个一起上最强。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from gamesight.autochess.links import LinkTask, bond_counts, tasks_met
from gamesight.autochess.models import BACK, BOTH, FRONT, Action, GameState, Slot, Unit, UnitInfo, merge_units
from gamesight.autochess.profile import ChessProfile

MAX_ITEMS = 3
_MOVE_TRIES = 3  # 拖动偶尔会没拖上，不能因此就少上一个人


@dataclass(frozen=True, slots=True)
class Lineup:
    score: float
    front: tuple[Slot, ...] = ()
    back: tuple[Slot, ...] = ()

    @property
    def slots(self) -> tuple[Slot, ...]:
        return self.front + self.back


@dataclass(frozen=True, slots=True)
class Target:
    """一套要凑的阵容，来自游戏里的攻略。"""

    title: str
    areas: dict[str, str]
    stars: dict[str, int]
    carries: frozenset[str]
    roll_level: int = 0


def _parse_target(item: dict[str, Any]) -> Target:
    units = item["units"]
    return Target(
        str(item["title"]),
        {unit["name"]: str(unit.get("area", "")) for unit in units},
        {unit["name"]: int(unit.get("star", 2)) for unit in units},
        frozenset(unit["name"] for unit in units if unit.get("carry")),
        int(item.get("roll_level", 0)),
    )


@dataclass(slots=True)
class _Phase:
    actions: int = 0
    refreshes: int = 0
    sold: set[str] = field(default_factory=set)
    bought: set[str] = field(default_factory=set)
    blocked: Counter = field(default_factory=Counter)


class Planner:
    def __init__(self, profile: ChessProfile) -> None:
        self.profile = profile
        self.settings = profile.strategy
        self._phase = _Phase()
        # 局里花选择堆在某个羁绊上的次数（奇美拉）：人数不够它就全失效，阵容里要算进去
        self.invested: dict[str, int] = {}
        # 还没完成的羁绊任务，和现在一个值多少分：越到后面越要紧，只看通关那一刻
        self.links: list[LinkTask] = []
        self._link_worth = 0.0
        self._link_pull: dict[str, tuple[float, int]] = {}  # 盯着凑的羁绊 → 每多一个人加多少分、最多要几个人
        self._link_needs: dict[str, list[int]] = {}  # 羁绊 → 各个任务要的人数；打分时按羁绊查，不逐个任务过
        self.targets = [_parse_target(item) for item in self.settings.get("lineups", [])]
        self.target: Target | None = None
        # 游戏里应用了哪套攻略就一直凑哪套
        self.followed: Target | None = None
        # 装备拖过去没穿上的人（多半满了）和次数：先给别人
        self.refused: Counter[str] = Counter()

    # ---- 每个备战阶段 ----

    def begin_phase(self) -> None:
        self._phase = _Phase()
        self.target = self.followed

    def follow(self, title: str) -> Target | None:
        """改凑某一套攻略；没有这套的数据时返回 None。"""

        found = next((target for target in self.targets if target.title == title), None)
        if found is not None:
            self.target = self.followed = found
        return found

    def adopt(self, item: dict[str, Any]) -> Target:
        """照刚从游戏里读到的这套凑。"""

        found = _parse_target({**item, "units": [unit for unit in item["units"] if unit.get("cost", 1)]})
        self.targets = [found, *(target for target in self.targets if target.title != found.title)]
        self.target = self.followed = found
        return found

    def closest(self, state: GameState, titles: Iterable[str] | None = None) -> Target | None:
        """手上的角色最接近哪一套；一样接近时取排在前面的。"""

        allowed = None if titles is None else set(titles)
        options = [target for target in self.targets if allowed is None or target.title in allowed]
        units = state.units()

        def held(target: Target) -> float:
            return sum(unit.info.cost * unit.star for unit in units if unit.name in target.areas)

        return max(options, key=held, default=None)

    def block(self, action: Action) -> None:
        """这个动作做了没有效果；这个备战阶段里不再试它（摆人的多试几次）。"""

        self._phase.blocked[action.key()] += 1

    def decide(self, state: GameState) -> Action:
        if self.target is None:  # 一个阶段里不换目标，否则站位和买卖会反复
            self.target = self.closest(state)
        self._link_worth = self._worth_of_link(state) if self.links else 0.0
        self._link_needs = {}
        for task in self.links if self._link_worth else ():
            self._link_needs.setdefault(task.bond, []).append(task.need)
        self._link_pull = self._aim(state) if self.links else {}
        action = self._choose(state)
        self._phase.actions += 1
        if action.kind == "refresh":
            self._phase.refreshes += 1
        elif action.kind == "sell" and action.source is not None and (unit := state.at(action.source)):
            self._phase.sold.add(unit.name)
        elif action.kind == "buy" and action.index < len(state.shop) and (info := state.shop[action.index]):
            self._phase.bought.add(info.name)
        return action

    def _worth_of_link(self, state: GameState) -> float:
        worth = self.settings["link_worth"]
        return float(worth["final"] if self.is_final(state) else worth.get(str(state.plane), 0.0))

    def _aim(self, state: GameState) -> dict[str, tuple[float, int]]:
        """盯着凑哪几个羁绊：手上的人和攻略里的人合起来最接近凑齐、做成了任务又多的。

        任务要凑满才算，只看凑没凑满的话，差两三个人时每一个都显得没用，永远攒不起来。
        """

        pull = float(self.settings.get("link_pull", {}).get("final" if self.is_final(state) else str(state.plane), 0.0))
        if not pull:
            return {}
        held = bond_counts(self.profile, {unit.name: 3 for unit in state.units()})
        guide = bond_counts(self.profile, {name: 3 for name in self.target.areas}) if self.target else {}
        limit = min(self.profile.max_level, len(state.front) + len(state.back))
        options = []
        for bond, needs in self._link_needs.items():
            needs = [need for need in needs if need <= min(limit, held.get(bond, 0) + self._reachable(state, bond))]
            if needs:
                close = sum((2 * min(held.get(bond, 0), need) + min(guide.get(bond, 0), need)) / need for need in needs)
                options.append((close, bond, max(needs)))
        options.sort(key=lambda option: (-option[0], option[1]))
        return {bond: (pull, need) for _close, bond, need in options[: int(self.settings["link_focus"])]}

    def _aimed(self, unit: Unit) -> bool:
        """正盯着凑的羁绊里的人：现在上不了场也留着，凑满那一刻才用得上。"""

        return any(bond in self._link_pull for bond in unit.info.bonds)

    def _reachable(self, state: GameState, bond: str) -> int:
        """这个羁绊里手上还没有、这几级的商店里又刷得出来的有几个。五费要到高等级才常见，差的是它就别盯着了。"""

        names, odds = {unit.name for unit in state.units()}, self.profile.rules["shop"]["odds"]
        ahead = odds.get(str(min(self.profile.max_level, state.level + 3 - state.plane)), [])
        least = float(self.settings["link_least_odds"])
        return sum(
            bond in info.bonds and name not in names and 1 <= info.cost <= len(ahead) and float(ahead[info.cost - 1]) >= least
            for name, info in self.profile.units.items()
        )

    def _choose(self, state: GameState) -> Action:
        over = self._phase.actions >= int(self.settings["max_actions_per_phase"])
        steps = (self._buy, self._level_up, self._refresh, self._cash_out, self._sell_surplus, self._arrange, self._use_tool, self._equip)
        if self.is_final(state):  # 最后一战钱没别的用处：升得上去就先升，多上一个人比多买一张牌有用
            steps = (self._level_up, *steps)
        # 动作次数用完时只把人摆好就开打，不再买卖
        for step in (self._arrange,) if over else steps:
            action = step(state)
            if action is not None and self._phase.blocked[action.key()] < (_MOVE_TRIES if action.kind == "move" else 1):
                return action
        return Action("fight", reason="准备好了")

    # ---- 阵容 ----

    def power(self, unit: Unit) -> float:
        info, table = unit.info, self.settings["power"]
        value = float(table["cost"].get(str(info.cost), info.cost)) * float(table["star"][str(min(4, unit.star))])
        if info.trial:
            value *= float(table["trial"])
        if self.target is not None and unit.name in self.target.areas:
            value *= float(table["in_lineup"])
            if unit.name in self.target.carries:
                value *= float(table["carry"])
        return value * (1 + float(table["item"]) * unit.items)

    def bond_score(self, units: Iterable[Unit]) -> float:
        total = 0.0
        best: dict[str, int] = {}
        infos: dict[str, UnitInfo] = {}
        for unit in units:
            best[unit.name] = max(best.get(unit.name, 0), unit.star)
            infos[unit.name] = unit.info
        members: Counter[str] = Counter()
        for name, info in infos.items():
            for bond_name in info.bonds:
                bond = self.profile.bonds.get(bond_name)
                if bond is not None and best[name] >= bond.min_star:
                    members[bond_name] += 1
        per_member = float(self.settings["power"]["bond_member"])
        for name, count in members.items():
            bond = self.profile.bonds[name]
            tier = max((value for value in bond.tiers if (value == count if bond.exact else value <= count)), default=0)
            total += bond.weight * per_member * tier
            if tier:
                total += float(self.settings.get("invested_bond", 1.5)) * self.invested.get(name, 0)
            if name in self._link_pull:
                pull, most = self._link_pull[name]
                total += pull * min(count, most)
            for need in self._link_needs.get(name, ()):
                if count == need if bond.exact else count >= need:
                    total += self._link_worth
        return total

    def _position(self, unit: Unit) -> str:
        """该站哪里：两边都能站的按攻略来。"""

        if unit.info.position in {BOTH, ""} and self.target is not None:
            return self.target.areas.get(unit.name) or unit.info.position
        return unit.info.position

    def _front_need(self, size: int) -> int:
        """上这么多人时前台至少站几个。"""

        steps = self.settings.get("front_by_capacity", {})
        return max((int(count) for least, count in steps.items() if size >= int(least)), default=1)

    def _place(self, chosen: list[tuple[Slot, Unit]], front_size: int, back_size: int) -> Lineup:
        """把选好的人分到前后台，并给整套阵容打分。"""

        table = self.settings["power"]
        front: list[tuple[Slot, Unit]] = []
        back: list[tuple[Slot, Unit]] = []
        flexible: list[tuple[Slot, Unit]] = []
        ranked = sorted(chosen, key=lambda item: (-self.power(item[1]), item[1].name))
        for item in ranked:
            position = self._position(item[1])
            if position == FRONT and len(front) < front_size:
                front.append(item)
            elif position == BACK and len(back) < back_size:
                back.append(item)
            else:
                flexible.append(item)
        # 前台才由自己出手，两边都行的先补前台。不看现在站在哪：看了的话每挪一步答案都会变，会来回换
        flexible.sort(key=lambda item: item[1].info.position not in {BOTH, ""})
        for item in flexible:
            if len(front) < front_size and item[1].info.position != BACK:
                front.append(item)
            elif len(back) < back_size:
                back.append(item)
            elif len(front) < front_size:
                front.append(item)
        # 前台太薄扛不住：不够时把两边都能站的挪上来，再不够就算缺口，让选人时偏向能站前台的
        need = min(self._front_need(len(chosen)), front_size)
        movable = [item for item in reversed(back) if item[1].info.position in {BOTH, ""}]
        for item in movable[: max(0, need - len(front))]:
            back.remove(item)
            front.append(item)
        if not front and back:
            front.append(back.pop())
        score = 0.0
        for item in front:
            score += self.power(item[1]) * (float(table["back_in_front"]) if item[1].info.position == BACK else 1.0)
        for item in back:
            score += self.power(item[1]) * (float(table["front_in_back"]) if item[1].info.position == FRONT else 1.0)
        score -= float(table["missing_front"]) * max(0, need - len(front))
        placed = [unit for _slot, unit in front + back]
        score += self.bond_score(placed)
        sustain = set(self.settings["sustain_bonds"])
        if any(sustain & set(unit.info.bonds) for unit in placed):
            score += float(table["sustain"])
        return Lineup(score, tuple(slot for slot, _ in front), tuple(slot for slot, _ in back))

    def best_lineup(self, state: GameState, capacity: int | None = None) -> Lineup:
        size = min(state.capacity if capacity is None else capacity, len(state.front) + len(state.back))
        copies: dict[str, tuple[Slot, Unit]] = {}
        for slot, unit in state.slots():
            old = copies.get(unit.name)
            if old is None or (unit.star, slot.area != "bench", unit.items) > (old[1].star, old[0].area != "bench", old[1].items):
                copies[unit.name] = (slot, unit)
        pool = [copies[name] for name in sorted(copies)]
        shape = (len(state.front), len(state.back))
        best = self._improve([], pool, size, shape)
        needs = {name: min(self.profile.bonds[name].tiers) for name in self.invested if name in self.profile.bonds}
        if self._link_worth:
            # 只替攻略本来就能凑到的这么找，别的碰巧凑到才算；全找一遍每一步要慢几倍
            stars = {unit.name: unit.star for _slot, unit in pool}
            aimed = tasks_met(self.profile, bond_counts(self.profile, self.target.stars), self.links) if self.target else []
            if state.plane >= int(self.profile.rules["match"]["planes"]):  # 快通关了，手上凑得到的都算，不只攻略里那几个
                aimed = self.links
            for task in tasks_met(self.profile, bond_counts(self.profile, stars), aimed):
                if task.need <= size:
                    needs[task.bond] = max(needs.get(task.bond, 0), task.need)
        seeds: list[tuple[str, list[tuple[Slot, Unit]]]] = []
        for name, need in needs.items():  # 一次换一个人凑不出差两个人的羁绊，所以再从「先凑够它」起头找一遍
            if seed := self._gather([], name, need, pool, size):
                seeds.append((name, seed))
        if self._link_worth and self.is_final(state) and capacity is None:  # 最后一战：两三个羁绊共用着人，常能一起凑齐
            doubles = [(f"{one}+{two}", more) for one, seed in seeds for two, need in needs.items() if one != two and (more := self._gather(seed, two, need, pool, size))]
            seeds += doubles
            seeds += [(f"{pair}+{name}", more) for pair, seed in doubles for name, need in needs.items() if name not in pair and (more := self._gather(seed, name, need, pool, size))]
        tried: set[frozenset[Slot]] = set()
        for _name, seed in seeds:
            if (key := frozenset(slot for slot, _unit in seed)) not in tried:
                tried.add(key)
                best = max(best, self._improve(seed, [item for item in pool if item not in seed], size, shape), key=lambda lineup: lineup.score)
        return best

    def _gather(
        self, seed: list[tuple[Slot, Unit]], name: str, need: int, pool: list[tuple[Slot, Unit]], size: int
    ) -> list[tuple[Slot, Unit]]:
        """在 seed 上再添人，凑够这个羁绊；凑不够或站不下返回空。"""

        bond = self.profile.bonds[name]
        members = [item for item in pool if name in item[1].info.bonds and item[1].star >= bond.min_star]
        missing = need - sum(item in seed for item in members)
        extra = sorted((item for item in members if item not in seed), key=lambda item: -self.power(item[1]))[: max(0, missing)]
        return [*seed, *extra] if need > 0 and len(extra) == max(0, missing) and len(seed) + len(extra) <= size else []

    def _improve(self, seed: list[tuple[Slot, Unit]], pool: list[tuple[Slot, Unit]], size: int, shape: tuple[int, int]) -> Lineup:
        """从 seed 起一个个加人，加满后逐个试着换，换到不能更好为止。"""

        chosen, pool = list(seed), list(pool)
        best = self._place(chosen, *shape) if chosen else Lineup(0.0)
        while pool and len(chosen) < size:
            options = [(self._place(chosen + [item], *shape), index) for index, item in enumerate(pool)]
            best, index = max(options, key=lambda option: (option[0].score, -option[1]))
            chosen.append(pool.pop(index))
        for _ in range(size):  # 逐个试着换人，换到不能更好为止
            improved = False
            for out in range(len(chosen)):
                for into in range(len(pool)):
                    trial = [*chosen[:out], pool[into], *chosen[out + 1 :]]
                    lineup = self._place(trial, *shape)
                    if lineup.score > best.score + 1e-6:
                        chosen[out], pool[into] = pool[into], chosen[out]
                        best, improved = lineup, True
            if not improved:
                break
        return best

    def _fielding(self, state: GameState) -> Lineup:
        """这一场该上谁。羁绊任务只看通关那一刻，前面的场次只按强弱排，凑任务的人先在备战席等着。"""

        if not self._link_worth or self.is_final(state):
            return self.best_lineup(state)
        worth, needs, pull = self._link_worth, self._link_needs, self._link_pull
        self._link_worth, self._link_needs, self._link_pull = 0.0, {}, {}
        try:
            return self.best_lineup(state)
        finally:
            self._link_worth, self._link_needs, self._link_pull = worth, needs, pull

    # ---- 钱 ----

    def in_danger(self, state: GameState) -> bool:
        return state.hp <= int(self.settings["danger_hp"])

    def is_final(self, state: GameState) -> bool:
        return state.last_node_of_plane and state.plane >= int(self.profile.rules["match"]["planes"])

    def reserve(self, state: GameState) -> int:
        """这时候手里至少留多少钱：平时留住整十的利息，危险时放宽，最后一战不留。"""

        if self.is_final(state):
            return 0
        step = self.profile.interest_step
        limit = int(self.settings["danger_reserve"]) if self.in_danger(state) else int(self.settings["closing_reserve"]) if self._closing(state) else int(
            self.settings["reserve_by_plane"].get(str(state.plane), step * self.profile.interest_cap)
        )  # fmt: skip
        if state.last_fight_lost:  # 刚输：先把战力补回来，再断一次连胜比少拿利息更亏
            limit = min(limit, int(self.settings["lost_reserve"]))
        if state.last_node_of_plane:  # 首领战前舍得花，输了比少拿利息亏
            limit = min(limit, int(self.settings["boss_reserve"]))
        return min(limit, state.gold // step * step)

    def _closing(self, state: GameState) -> float:
        """最后一个位面里，刷新一次平均能凑齐几个只差一张的角色（按商店概率和同费用的角色数估）。"""

        if state.plane < int(self.profile.rules["match"]["planes"]):
            return 0.0
        wanted = {state.at(slot).name for slot in self.best_lineup(state).slots} | set(self.target.areas if self.target else ())  # type: ignore[union-attr]
        odds, size = self.profile.rules["shop"]["odds"].get(str(state.level), []), int(self.profile.rules["shop"]["size"])
        same_cost = Counter(info.cost for info in self.profile.units.values())
        total = 0.0
        for name in wanted:
            if state.copies(name) == 2:
                cost = next(unit.info.cost for unit in state.units() if unit.name == name)
                if 1 <= cost <= len(odds):
                    total += size * float(odds[cost - 1]) / 100 / max(1, same_cost[cost])
        return total

    def wanted_level(self, state: GameState) -> int:
        level = 0
        for item in self.settings["level_plan"]:
            if (state.plane, state.node) >= (int(item["plane"]), int(item["node"])):
                level = int(item["level"])
        return min(level, self.profile.max_level)

    # ---- 单个动作 ----

    def item_value(self, state: GameState, info: UnitInfo, before: float | None = None, count: int = 1) -> float:
        """买下 count 张这个角色能让队伍强多少；还差几张才升星的按进度折算。"""

        if any(unit.name == info.name and unit.star >= 3 for unit in state.units()):
            return 0.0
        horizon = state.capacity + 1
        if before is None:
            before = self.best_lineup(state, horizon).score
        after = state.clone()
        same = after.copies(info.name)
        for _ in range(count):
            if (slot := after.free_slot("bench")) is not None:
                after.put(slot, Unit(info))
            else:
                after.bench.append(Unit(info))
        merge_units(after)
        gain = max(0.0, self.best_lineup(after, horizon).score - before)
        if same + count < 3:
            progress = float(self.settings["pair_progress" if same else "single_progress"])
            if not same and self.is_final(state):
                progress = 0.0  # 没有下一场了，单张攒着没用
            gain += progress * self.power(Unit(info))
        elif state.copies(info.name, 2) and not self.is_final(state):  # 再合出一个二星，是在攒三星
            gain += float(self.settings["pair_progress"]) * self.power(Unit(info, 2))
        return gain

    def _completing(self, state: GameState, info: UnitInfo) -> int:
        """商店里摆着的够不够这回就凑成升星：够就返回要买几张，不够返回 1。一张张看的话，头一张总显得不值。"""

        need = 3 - state.copies(info.name)
        shown = sum(1 for index, other in enumerate(state.shop) if other and other.name == info.name and not self._phase.blocked[Action("buy", index=index).key()])
        return need if 1 < need <= shown and need * info.cost <= state.gold else 1

    def _buy(self, state: GameState) -> Action | None:
        before = self.best_lineup(state, state.capacity + 1).score
        spendable = state.gold - self.reserve(state)
        short_handed = len({unit.name for unit in state.units()}) < state.capacity
        options: list[tuple[float, int, UnitInfo]] = []
        for index, info in enumerate(state.shop):
            if info is None or info.cost > state.gold or info.name in self._phase.sold:
                continue
            if self._phase.blocked[Action("buy", index=index).key()]:
                continue
            count = self._completing(state, info)
            value = self.item_value(state, info, before)
            if count > 1:
                value = max(value, self.item_value(state, info, before, count) / count)
            completes = state.copies(info.name) + count >= 3
            if info.cost > spendable and not (short_handed or completes):
                continue
            if value < float(self.settings["min_gain_per_gold"]) * info.cost:
                continue
            options.append((value / max(1, info.cost), index, info))
        if not options:
            return None
        _ratio, index, info = max(options, key=lambda option: (option[0], -option[1]))
        if state.free_slot("bench") is None and state.copies(info.name) < 2:
            # 备战席满了：先卖掉一个比它更没用的
            return self._sell_worst(state, below=self.item_value(state, info, before, self._completing(state, info)))
        return Action("buy", index=index, reason=f"买 {info.name}（{info.cost} 金币）")

    def _level_up(self, state: GameState) -> Action | None:
        cost = self.profile.exp_cost
        if state.level >= self.profile.max_level or state.gold - self.reserve(state) < cost:
            return None
        if self.is_final(state):
            missing = (state.exp_need or 0) - state.exp
            need = -(-missing // self.profile.exp_gain) * cost
            if missing <= 0 or need > state.gold:  # 不知道还差多少，或者升不上去：钱留给买角色
                return None
            if self.best_lineup(state, state.capacity + 1).score <= self.best_lineup(state).score + 1e-6:
                return None  # 没人可以多上
            return Action("buy_exp", reason=f"最后一战，升级到 {state.level + 1} 级，多上一个人")
        rich = state.gold - cost >= int(self.settings["rich_gold"])
        missing = max(0, (state.exp_need or 0) - state.exp)
        if self.settings["finish_level_in_trouble"] and (self.in_danger(state) or state.last_fight_lost):
            if missing and -(-missing // self.profile.exp_gain) * cost > state.gold:
                return None  # 这一场升不上去，经验帮不上忙，钱留给找角色
        if missing and (chance := self._closing(state)):
            # 同样的钱拿去刷商店，多半能凑齐一个升星，就先不升级
            rolls = -(-missing // self.profile.exp_gain) * cost / (state.refresh_cost or self.profile.refresh_cost)
            if chance * rolls >= float(self.settings["closing_worth"]):
                return None
        if missing:
            total = -(-missing // self.profile.exp_gain) * cost  # 升到下一级还要花多少
            left = state.gold - total
            # 首领战前升得上去才升；平时只差一次、又不伤利息就顺手升了
            rich = rich or (left >= self.reserve(state) if state.last_node_of_plane else total == cost and left >= 20)
        if state.level < self.wanted_level(state) or rich:
            return Action("buy_exp", reason=f"升级到 {state.level + 1} 级，多上一个人")
        return None

    def _refresh(self, state: GameState) -> Action | None:
        if not state.shop or state.free_slot("bench") is None:
            return None
        most = int(self.settings["final_refreshes" if self.is_final(state) else "max_refreshes_per_phase"])
        if state.free_refresh > 0 and self._phase.refreshes < 3 * most:
            return Action("refresh", reason="有免费刷新")
        if self._phase.refreshes >= most:
            return None
        cost, urgent = state.refresh_cost or self.profile.refresh_cost, self.in_danger(state) or state.last_node_of_plane or self._closing(state) > 0
        spendable = state.gold - self.reserve(state)
        roll_level = min(self.target.roll_level if self.target else 9, 7) or int(self.settings["refresh_from_level"])
        if not urgent and state.level < roll_level:
            return None
        # 刷出来还得买得起
        if spendable < cost + int(self.settings["refresh_spare_gold"]):
            return None
        return Action("refresh", reason="找升星和羁绊要用的角色")

    def _keep_value(self, state: GameState, slot: Slot, unit: Unit) -> float:
        same = state.copies(unit.name, unit.star)
        value = self.power(unit) * float(self.settings["single_progress"])
        if same >= 2 or any(other.name == unit.name and other.star > unit.star for other in state.units()):
            value = self.power(unit) * float(self.settings["pair_progress"])
        return value

    def _sell_worst(self, state: GameState, below: float = float("inf")) -> Action | None:
        needed = set(self.best_lineup(state, state.capacity + 1).slots)
        spare = [
            (self._keep_value(state, slot, unit), slot.index, unit)
            for slot, unit in state.slots("bench")
            # 这个阶段刚买的不回头就卖，来回一趟白亏钱
            if slot not in needed and unit.name not in self._phase.bought and not self._phase.blocked[Action("sell", source=slot).key()]
        ]
        singles = [item for item in spare if item[2].star < 2]
        wanted = set(self.target.areas if self.target else ()) | {unit.name for unit in state.units() if self._aimed(unit)}
        # 攻略要凑的先留着，除非别的都已经凑到两张；攻略只要一星的，有一张就算齐了，比别人的对子还要留
        done = {name for name in wanted if self.target and self.target.stars.get(name, 0) == 1}
        singles = (
            [item for item in singles if item[2].name not in wanted and state.copies(item[2].name, 1) < 2]
            # 攻略里没有、上场也轮不到的二星，不值得为它卖掉攻略要的单张
            or [item for item in spare if item[2].star == 2 and item[2].name not in wanted and state.copies(item[2].name, 2) < 2]
            or [item for item in singles if item[2].name not in done or state.copies(item[2].name) > 1]
            or singles
        )
        if not singles:  # 合成过的只在没有别的可卖、阵容里也不要它时才卖
            singles = [item for item in spare if item[2].name not in wanted]
        if not singles:
            return None
        value, index, unit = min(singles, key=lambda item: item[:2])
        if value >= below:
            return None
        return Action("sell", source=Slot("bench", index), reason=f"卖掉用不上的 {unit.name}")

    def _cash_out(self, state: GameState) -> Action | None:
        """最后一战：备战席上不上场、也凑不成升星的都换成钱，接着刷商店。"""

        if not self.is_final(state) or self._phase.refreshes >= int(self.settings["final_refreshes"]):
            return None
        needed = set(self.best_lineup(state).slots)
        fielded = {unit.name for slot in needed if (unit := state.at(slot))}
        spare = [
            (self.power(unit), slot.index, unit)
            for slot, unit in state.slots("bench")
            if slot not in needed
            # 没有下一场了：只差一张的一星还等得到，两个二星等不到第三个
            and (unit.star > 1 or state.copies(unit.name) < 2)
            and (not self._aimed(unit) or unit.name in fielded)
            and not self._phase.blocked[Action("sell", source=slot).key()]
        ]
        if not spare:
            return None
        _value, index, unit = min(spare, key=lambda item: item[:2])
        return Action("sell", source=Slot("bench", index), reason=f"最后一战，卖掉不上场的 {unit.name} 换钱刷商店")

    def _sell_surplus(self, state: GameState) -> Action | None:
        if len(state.units("bench")) <= int(self.settings["bench_keep"]):
            return None
        return self._sell_worst(state)

    def _arrange(self, state: GameState) -> Action | None:
        """每次只走一步，每一步都让「该上场的在场上」或「站对地方的」多一个，所以一定会停。"""

        lineup = self._fielding(state)
        wanted = {slot: "front" for slot in lineup.front} | {slot: "back" for slot in lineup.back}
        incoming = sorted((slot for slot in wanted if slot.area == "bench"), key=lambda slot: slot.index)
        outgoing = [slot for slot, _unit in state.slots("front", "back") if slot not in wanted]
        if incoming:
            source = incoming[0]
            name = state.at(source).name  # type: ignore[union-attr]
            target = None
            if state.fielded < state.capacity:
                target = state.free_slot(wanted[source]) or state.free_slot("back") or state.free_slot("front")
            if target is None and outgoing:
                target = next((slot for slot in outgoing if slot.area == wanted[source]), outgoing[0])
            if target is not None:
                return Action("move", source=source, target=target, reason=f"{name} 上场")
        for source, area in sorted(wanted.items(), key=lambda item: (item[0].area, item[0].index)):
            if source.area in {area, "bench"}:
                continue
            target = state.free_slot(area)
            if target is None:
                target = next((slot for slot, _u in state.slots(area) if wanted.get(slot) != area), None)
            if target is not None:
                name = state.at(source).name  # type: ignore[union-attr]
                return Action("move", source=source, target=target, reason=f"{name} 换到{'前台' if area == 'front' else '后台'}")
        return None

    def _use_tool(self, state: GameState) -> Action | None:
        """道具不留过夜：能挑装备的给主力，能换装备的用在谁都穿不上的那件上，能拆装备的拆不上场的人。"""

        rules = self.settings.get("tools", {})
        for index, name in enumerate(state.tools):
            use = rules.get(name)
            if use == "gift" and (gift := self._equip_target(state, "tool", index)) is not None:
                return Action("tool", index=index, target=gift[0], reason=f"{name}用在 {gift[1].name} 身上")
            if use == "strip" and any(unit.items < MAX_ITEMS for unit in state.units("front", "back")):
                idle = [
                    (unit.items, -slot.index, slot)
                    for slot, unit in state.slots("bench")
                    if unit.items and not self._phase.blocked[Action("tool", index=index, target=slot).key()]
                ]
                if idle:
                    slot = max(idle)[2]
                    return Action("tool", index=index, target=slot, reason=f"用{name}拆下 {state.at(slot).name} 的装备给场上的人")  # type: ignore[union-attr]
            if use == "reroll" and state.misfits and any(unit.items < MAX_ITEMS for unit in state.units("front", "back")):
                return Action("tool", index=index, target=Slot("items", state.misfits[0]), reason=f"用{name}把穿不上的装备换一件")
        return None

    def forget_item(self, index: int) -> None:
        """这一格换成了别的装备，之前谁穿不上都不算数。"""

        self.refused.clear()
        for key in [key for key in self._phase.blocked if key[0] == "equip" and key[1] == index]:
            del self._phase.blocked[key]

    def forget_items(self) -> None:
        """装备栏整个重排了，按格子记的都不算数。"""

        self.refused.clear()
        for key in [key for key in self._phase.blocked if key[0] == "equip"]:
            del self._phase.blocked[key]

    def _equip(self, state: GameState) -> Action | None:
        for index in range(state.item_at, state.spare_items):  # 这件没人能穿就看下一件
            if (found := self._equip_target(state, "equip", index)) is not None:
                return Action("equip", index=index, target=found[0], reason=f"装备给 {found[1].name}")
        return None

    def _equip_target(self, state: GameState, kind: str, index: int) -> tuple[Slot, Unit] | None:
        carries = self.target.carries if self.target is not None else frozenset()
        ready = [
            (slot, unit)
            for slot, unit in state.slots("front", "back")
            if unit.items < MAX_ITEMS
            and not (kind == "equip" and unit.name in state.no_fit.get(index, ()))
            and (unit.star >= 2 or state.plane >= 2 or unit.name in carries or state.last_node_of_plane or self.in_danger(state))
            and not self._phase.blocked[Action(kind, index=index, target=slot).key()]
        ]
        if not ready:
            return None
        # 集中给一个主力，比平摊有用
        return max(
            ready,
            key=lambda item: (
                -self.refused[item[1].name], item[0].area == "front", item[1].name in carries, item[1].items > 0,
                self.power(item[1]), -item[0].index,
            ),
        )  # fmt: skip
