"""对局状态和动作。纯数据，不碰画面，也不碰键鼠。"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

FRONT, BACK, BOTH, UNKNOWN = "front", "back", "both", ""


@dataclass(frozen=True, slots=True)
class UnitInfo:
    """一个角色的固定资料；position 为空表示还不知道该站前台还是后台。"""

    name: str
    cost: int
    bonds: tuple[str, ...] = ()
    position: str = UNKNOWN
    aliases: tuple[str, ...] = ()
    # 画面上标着「试用」：玩家没有这个角色，游戏给的是试用版
    trial: bool = False

    def fits(self, area: str) -> bool:
        return self.position in {area, BOTH, UNKNOWN}


@dataclass(frozen=True, slots=True)
class Unit:
    info: UnitInfo
    star: int = 1
    items: int = 0

    @property
    def name(self) -> str:
        return self.info.name


@dataclass(frozen=True, slots=True)
class Slot:
    area: str  # front / back / bench
    index: int


@dataclass(slots=True)
class GameState:
    plane: int = 1
    node: int = 1
    hp: int = 100
    gold: int = 0
    level: int = 3
    exp: int = 0
    exp_need: int | None = None
    capacity: int = 3
    guests: int = 0  # 场上不是角色的（佩佩一类），capacity 里已经扣掉
    streak: int = 0
    free_refresh: int = 0
    refresh_cost: int | None = None  # 按钮上写的价格；有的效果会让它涨价，没读到就按规则里的算
    shop: list[UnitInfo | None] = field(default_factory=list)
    front: list[Unit | None] = field(default_factory=lambda: [None] * 4)
    back: list[Unit | None] = field(default_factory=lambda: [None] * 6)
    bench: list[Unit | None] = field(default_factory=lambda: [None] * 9)
    # 装备栏里还没穿上的件数
    spare_items: int = 0
    # 从第几件开始给；前面的谁都穿不上，跳过
    item_at: int = 0
    # 哪几件是换过几个人都穿不上的
    misfits: list[int] = field(default_factory=list)
    # 哪一格的装备，谁试过穿不上
    no_fit: dict[int, frozenset[str]] = field(default_factory=dict)
    # 装备栏上面那排道具的名字，从右往左；没认出来的是空字
    tools: list[str] = field(default_factory=list)
    last_fight_lost: bool = False
    last_node_of_plane: bool = False

    def area(self, name: str) -> list[Unit | None]:
        return {"front": self.front, "back": self.back, "bench": self.bench}[name]

    def at(self, slot: Slot) -> Unit | None:
        return self.area(slot.area)[slot.index]

    def put(self, slot: Slot, unit: Unit | None) -> None:
        self.area(slot.area)[slot.index] = unit

    def slots(self, *areas: str) -> list[tuple[Slot, Unit]]:
        return [
            (Slot(area, index), unit)
            for area in (areas or ("front", "back", "bench"))
            for index, unit in enumerate(self.area(area))
            if unit is not None
        ]

    def units(self, *areas: str) -> list[Unit]:
        return [unit for _slot, unit in self.slots(*areas)]

    @property
    def fielded(self) -> int:
        return len(self.units("front", "back"))

    def free_slot(self, area: str) -> Slot | None:
        return next((Slot(area, i) for i, unit in enumerate(self.area(area)) if unit is None), None)

    def copies(self, name: str, star: int = 1) -> int:
        return sum(1 for unit in self.units() if unit.name == name and unit.star == star)

    def clone(self) -> GameState:
        return replace(self, shop=list(self.shop), front=list(self.front), back=list(self.back), bench=list(self.bench), misfits=list(self.misfits), no_fit=dict(self.no_fit), tools=list(self.tools))


@dataclass(frozen=True, slots=True)
class Action:
    """kind：buy / refresh / buy_exp / sell / move / tool / equip / fight。"""

    kind: str
    index: int = -1
    source: Slot | None = None
    target: Slot | None = None
    reason: str = ""

    def key(self) -> tuple:
        return (self.kind, self.index, self.source, self.target)


def merge_units(state: GameState, prefer: Slot | None = None) -> list[tuple[str, int]]:
    """三个同名同星合成一个高一星的，返回合成记录。

    合成后留在场上的那个位置（没有就留在第一个备战席），和游戏里自动升星一致。
    """

    merged: list[tuple[str, int]] = []
    while True:
        groups: dict[tuple[str, int], list[Slot]] = {}
        for slot, unit in state.slots():
            groups.setdefault((unit.name, unit.star), []).append(slot)
        ready = next(((key, slots) for key, slots in groups.items() if len(slots) >= 3 and key[1] < 4), None)
        if ready is None:
            return merged
        (name, star), slots = ready
        used = slots[:3]
        keep = prefer if prefer in used else used[0]
        first = state.at(keep)
        assert first is not None
        items = min(3, sum(unit.items for slot in used if (unit := state.at(slot)) is not None))
        for slot in used:
            state.put(slot, None)
        state.put(keep, Unit(first.info, star + 1, items))
        merged.append((name, star + 1))
