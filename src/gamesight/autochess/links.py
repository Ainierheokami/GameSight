"""「羁绊链路」：通关时激活指定羁绊就给奖励的任务。读出哪些还没做，算一套阵容能完成几个。

页面上一个羁绊一张卡片，左右翻；每行写着「激活5幻月游戏」，做完的那行奖励图标变暗。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any

import numpy as np

from gamesight.autochess.profile import ChessProfile
from gamesight.storage import read_json, write_json

if TYPE_CHECKING:
    from gamesight.autochess.perception import Look

_NEED = re.compile(r"激活\D{0,2}(\d{1,2})")
_TITLE = (0.42, 0.49)  # 卡片上羁绊名所在的高度
_ROWS = (0.49, 0.78)
_HALF_CARD = 0.1  # 卡片一半的宽度；露不全的卡片不读，翻过去再读
_ICON = (0.034, 0.013, 0.02)  # 第一个奖励图标在卡片中线右边多远、取多宽、取多高
_BADGE = (0.0469, 0.0194, 0.0085, 0.015)  # 能领还没领时的红点：离卡片中线多远、比那行字高多少、半宽、半高
_BADGE_LEAST = 0.15  # 真机：有红点 0.27 以上，没有的是 0
_DONE_BELOW = 157.0  # 真机：做完的约 130，没做的约 184


@dataclass(frozen=True, slots=True)
class LinkTask:
    bond: str
    need: int
    ranked: bool = False  # 只在影响职级的模式里算
    done: bool = False
    waiting: bool = False  # 做完了，奖励还没领

    @property
    def key(self) -> tuple[str, int, bool]:
        return self.bond, self.need, self.ranked

    def __str__(self) -> str:
        return f"{self.need}{self.bond}" + ("（标准限定）" if self.ranked else "")


def parse_links(look: Look, profile: ChessProfile) -> list[LinkTask]:
    """这一屏上露全的卡片里的任务。"""

    width, height = look.size
    places = [(line, (line.box.x + line.box.width / 2) / width, (line.box.y + line.box.height / 2) / height) for line in look.lines]
    tasks = []
    for title, middle, title_y in places:
        if not _TITLE[0] < title_y < _TITLE[1] or not _HALF_CARD + 0.02 < middle < 0.98 - _HALF_CARD:
            continue
        bonds = profile.known_bonds([title.text])
        if not bonds:
            continue
        card = [(line.text, y) for line, x, y in places if abs(x - middle) < _HALF_CARD and _ROWS[0] < y < _ROWS[1]]
        limited = min((y for text, y in card if "限定" in text), default=1.0)
        for text, y in card:
            if found := _NEED.search(text):
                rows = [other for text2, other in card if text2 != text and "及以上" in text2 and 0 < y - other < 0.04]
                waiting = any(_badge(look.frame, middle, at) for at in (y, *((y + other) / 2 for other in rows)))
                tasks.append(LinkTask(bonds[0], int(found.group(1)), y > limited, waiting or _dim(look.frame, middle, y), waiting))
    return tasks


def _badge(frame: np.ndarray, middle: float, y: float) -> bool:
    height, width = frame.shape[:2]
    across, rise, half, tall = _BADGE
    patch = frame[
        max(0, round((y - rise - tall) * height)) : round((y - rise + tall) * height),
        round((middle + across - half) * width) : round((middle + across + half) * width), :3,
    ].astype(np.int16)  # fmt: skip
    red = (patch[..., 2] > 170) & (patch[..., 1] < 90) & (patch[..., 0] < 90)
    return bool(patch.size) and float(red.mean()) >= _BADGE_LEAST


def _dim(frame: np.ndarray, middle: float, y: float) -> bool:
    height, width = frame.shape[:2]
    across, half, tall = _ICON
    left, right = round((middle + across - half) * width), round((middle + across + half) * width)
    patch = frame[max(0, round((y - tall) * height)) : round((y + tall / 2) * height), left:right, :3]
    return bool(patch.size) and float(patch.max(axis=2).mean()) < _DONE_BELOW


def read_total(look: Look) -> tuple[int, int] | None:
    """左下角「已获取：340/1340」，用来核对读没读全。"""

    for line in look.lines:
        if found := re.search(r"已获取\D*(\d+)\s*/\s*(\d+)", line.text):
            return int(found.group(1)), int(found.group(2))
    return None


@dataclass(slots=True)
class LinkStore:
    """读过的任务存一份：从对局中途接着打时看不到那一页。"""

    path: Path | None = None
    season: str = ""
    tasks: list[LinkTask] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path | None, season: str) -> LinkStore:
        data = read_json(path, {}) if path else {}
        store = cls(path, season)
        if isinstance(data, dict) and data.get("season") == season:
            try:
                store.tasks = [LinkTask(**item) for item in data["tasks"]]
            except (KeyError, TypeError):
                store.tasks = []
        return store

    def replace(self, tasks: Iterable[LinkTask]) -> None:
        self.tasks = sorted(tasks, key=lambda task: task.key)
        if self.path:
            write_json(self.path, {"season": self.season, "tasks": [asdict(task) for task in self.tasks]})

    def open(self, *, ranked: bool) -> list[LinkTask]:
        """在这种模式里还能完成的。"""

        return [task for task in self.tasks if not task.done and (ranked or not task.ranked)]

    @property
    def progress(self) -> str:
        return f"{sum(task.done for task in self.tasks)}/{len(self.tasks)}"


def bond_counts(profile: ChessProfile, stars: dict[str, int]) -> Counter[str]:
    """角色名 → 星级的一套人里，每个羁绊算几个。"""

    counts: Counter[str] = Counter()
    for name, star in stars.items():
        info = profile.units.get(name)
        for bond in info.bonds if info else ():
            counts[bond] += star >= profile.bonds[bond].min_star
    return counts


def tasks_met(profile: ChessProfile, counts: dict[str, int], tasks: Iterable[LinkTask]) -> list[LinkTask]:
    return [
        task
        for task in tasks
        if (counts.get(task.bond, 0) == task.need if profile.bonds[task.bond].exact else counts.get(task.bond, 0) >= task.need)
    ]


def title_counts(profile: ChessProfile, title: str) -> Counter[str]:
    """攻略标题「【5云上五骁4反击】…」里写的人数。"""

    counts: Counter[str] = Counter()
    for number, name in re.findall(r"(\d{1,2})([^\d】\]]+)", title.split("】")[0]):
        for bond in profile.known_bonds([name]):
            counts[bond] = max(counts[bond], int(number))
    return counts


def guide_tasks(profile: ChessProfile, guide: dict[str, Any], tasks: Iterable[LinkTask]) -> list[LinkTask]:
    """照这套攻略凑齐能完成哪些；有人没认出来、或靠星徽凑的，以标题写的人数为准。"""

    counts = bond_counts(profile, {unit["name"]: unit["star"] for unit in guide["units"]})
    return tasks_met(profile, counts | title_counts(profile, guide["title"]), tasks)
