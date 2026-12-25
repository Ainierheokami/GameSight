"""读取 ``workspace/games/<游戏>/autochess/`` 里的数据文件。

- rules.json    金币、经验、概率等规则
- units.json    角色和羁绊
- strategy.json 取舍权重：阵容、升级节奏、投资选项
- ui.json       画面、区域、位置、按键；每一项都带 calibrated
"""

from __future__ import annotations

from dataclasses import dataclass, field
import difflib
import json
from pathlib import Path
import re
from typing import Any

from gamesight.autochess.models import BACK, BOTH, FRONT, UNKNOWN, UnitInfo
from gamesight.vision.ocr import normalize_text

FILES = ("rules", "units", "strategy", "ui")
_PUNCTUATION = re.compile(r"[·•・\.\-—_「」【】\[\]()（）:：|]")


@dataclass(frozen=True, slots=True)
class Bond:
    name: str
    tiers: tuple[int, ...]
    kind: str = ""
    weight: float = 1.0
    # 只在正好凑到这些人数时生效（多一个少一个都没有）
    exact: bool = False
    # 只数已经升到这个星级的角色
    min_star: int = 1


@dataclass(slots=True)
class ChessProfile:
    folder: Path
    rules: dict[str, Any]
    strategy: dict[str, Any]
    ui: dict[str, Any]
    units: dict[str, UnitInfo]
    bonds: dict[str, Bond]
    _lookup: dict[str, UnitInfo] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for info in self.units.values():
            for name in (info.name, *info.aliases):
                self._lookup[clean_name(name)] = info

    @property
    def interest_step(self) -> int:
        return int(self.rules["interest"]["per_gold"])

    @property
    def interest_cap(self) -> int:
        return int(self.rules["interest"]["max"])

    @property
    def refresh_cost(self) -> int:
        return int(self.rules["shop"]["refresh_cost"])

    @property
    def exp_cost(self) -> int:
        return int(self.rules["exp"]["buy_cost"])

    @property
    def exp_gain(self) -> int:
        return int(self.rules["exp"]["buy_gain"])

    @property
    def max_level(self) -> int:
        return int(self.rules["exp"]["max_level"])

    def interest(self, gold: int) -> int:
        return min(self.interest_cap, max(0, gold) // self.interest_step)

    def streak_bonus(self, streak: int) -> int:
        """连胜到这么多场时，这一场多拿多少金币。"""

        steps = self.rules["income"].get("streak", {})
        return max((int(gold) for least, gold in steps.items() if streak >= int(least)), default=0)

    def streak_at_stake(self, streak: int, fights: int = 5) -> int:
        """这一场输了会断掉连胜：和一直赢下去比，算上这一场的几场里一共少拿多少金币。"""

        kept = sum(self.streak_bonus(streak + n) for n in range(1, fights + 1))
        return kept - sum(self.streak_bonus(n) for n in range(fights))

    def sell_price(self, cost: int, star: int) -> int:
        value = cost * 3 ** (star - 1)
        if star >= 2 and cost >= 2:
            value -= int(self.rules["sell"]["merged_loss"])
        return value

    def star_from_price(self, cost: int, price: int) -> int | None:
        return next((star for star in (1, 2, 3, 4) if self.sell_price(cost, star) == price), None)

    def known_bonds(self, texts: list[str]) -> tuple[str, ...]:
        """从画面文字里挑出认识的羁绊名。"""

        found: list[str] = []
        for text in texts:
            value = clean_name(text)
            if len(value) < 2:
                continue
            exact = next((name for name in self.bonds if clean_name(name) == value), None)
            if exact is None and len(value) >= 3:
                exact = next(
                    (name for name in self.bonds if difflib.SequenceMatcher(None, clean_name(name), value).ratio() >= 0.75),
                    None,
                )
            if exact and exact not in found:
                found.append(exact)
        return tuple(found)

    def find_unit(self, text: str, *, cost: int = 0, bonds: tuple[str, ...] = ()) -> UnitInfo | None:
        """按画面上的名字找角色；认错一两个字也能对上，对不上再看费用和羁绊是不是只有一个角色符合。

        主角在游戏里显示的是玩家自己的昵称，只能靠后一种办法认出来。
        """

        value = clean_name(text)
        if value in self._lookup:
            return self._lookup[value]
        if len(value) >= 3:
            scored = sorted(
                ((difflib.SequenceMatcher(None, name, value).ratio(), name) for name in self._lookup), reverse=True
            )
            if scored and scored[0][0] >= 0.72 and (len(scored) < 2 or scored[0][0] - scored[1][0] >= 0.08):
                info = self._lookup[scored[0][1]]
                if not cost or info.cost == cost:
                    return info
        if cost and len(bonds) >= 2:
            same = [info for info in self.units.values() if info.cost == cost and set(info.bonds) == set(bonds)]
            if len(same) == 1:
                return same[0]
        return None


def clean_name(value: str) -> str:
    return _PUNCTUATION.sub("", normalize_text(value))


def parse_profile(folder: Path, raw: dict[str, dict[str, Any]]) -> ChessProfile:
    strategy = raw["strategy"]
    weights = strategy.get("bond_weights", {})
    bonds: dict[str, Bond] = {}
    for item in raw["units"]["bonds"]:
        name = str(item["name"])
        tiers = tuple(int(value) for value in item["tiers"])
        if not tiers or list(tiers) != sorted(set(tiers)):
            raise ValueError(f"羁绊「{name}」的档位要从小到大写")
        bonds[name] = Bond(
            name, tiers, str(item.get("kind", "")), float(weights.get(name, 1.0)),
            bool(item.get("exact")), int(item.get("min_star", 1)),
        )  # fmt: skip
    units: dict[str, UnitInfo] = {}
    for item in raw["units"]["units"]:
        name, position = str(item["name"]), str(item.get("position") or UNKNOWN)
        if position not in {FRONT, BACK, BOTH, UNKNOWN}:
            raise ValueError(f"角色「{name}」的 position 只能是 front / back / both 或留空")
        missing = [bond for bond in item["bonds"] if bond not in bonds]
        if missing:
            raise ValueError(f"角色「{name}」写了不存在的羁绊：{'、'.join(missing)}")
        if name in units:
            raise ValueError(f"角色「{name}」写了两次")
        units[name] = UnitInfo(name, int(item["cost"]), tuple(item["bonds"]), position, tuple(item.get("aliases", ())))
    return ChessProfile(folder, raw["rules"], strategy, raw["ui"], units, bonds)


def profile_dir(workspace_dir: Path, game_id: str, name: str = "") -> Path:
    """name 为空用 ``autochess/`` 本身；写了就用下面的同名子目录。"""

    if name and not re.fullmatch(r"[\w-]+", name):
        raise ValueError(f"自走棋档案名「{name}」只能用字母、数字、下划线和短横线")
    base = Path(workspace_dir) / "games" / game_id / "autochess"
    return base / name if name else base


def load_profile(folder: Path) -> ChessProfile:
    raw = {}
    for name in FILES:
        path = folder / f"{name}.json"
        if not path.is_file():
            raise FileNotFoundError(f"缺少自走棋数据文件 {path.name}（应在 {folder}）")
        raw[name] = json.loads(path.read_text(encoding="utf-8"))
    return parse_profile(folder, raw)
