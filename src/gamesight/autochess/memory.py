"""一局打到哪、照着哪套攻略打：落盘保存，断线或重启后接着用。只存画面上不好再看到的东西。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import time
from typing import Any

from gamesight.storage import read_json, write_json

_MAX_AGE_SECONDS = 48 * 3600.0
_RESTART_SECONDS = 1800.0  # 断开后这么久之内重新开始的，算同一次任务


@dataclass(slots=True)
class MatchMemory:
    """生命、金币、棋盘一律重新读，不从这里拿。"""

    path: Path | None = None
    season: str = ""
    mode: str = ""
    stage: tuple[int, int] | None = None
    guide: dict[str, Any] | None = None
    guide_text: str = ""
    fights: int = 0
    choices: int = 0
    minutes: float = 0.0
    resumes: int = 0
    breaks: list[tuple[int, int]] = field(default_factory=list)  # 每次断在哪个节点
    interrupted: bool = False
    tally: dict[str, int] = field(default_factory=dict)  # 断开前这次任务打完几局、用了几秒
    board: list[dict[str, Any]] = field(default_factory=list)  # 看过的格子；缩略图还对得上才用
    numbers: dict[str, int] = field(default_factory=dict)  # 备战做完时的生命、金币、等级、连胜；只在选主角途中接回、画面上看不到时用
    auras: list[str] = field(default_factory=list)  # 已经有主角光环的角色；每人只能有一个，再给会顶掉
    invested: dict[str, int] = field(default_factory=dict)  # 羁绊名 → 花了几次选择在上面
    picks: list[str] = field(default_factory=list)  # 选过的投资环境、投资策略，整局都有效

    @classmethod
    def load(cls, path: Path | None, season: str) -> MatchMemory:
        """读不出来、换了赛季或放太久的都当没有。"""

        data = read_json(path, {}) if path else {}
        fresh = cls(path, season)
        try:
            if data["season"] != season or not 0 <= time.time() - float(data["saved_at"]) < _MAX_AGE_SECONDS:
                return fresh
            guide = data["guide"]
            return cls(
                path, season, str(data["mode"]), _stage(data["stage"]), guide if isinstance(guide, dict) and guide.get("units") else None,
                str(data["guide_text"]), int(data["fights"]), int(data["choices"]), float(data["minutes"]), int(data["resumes"]),
                [stage for item in data["breaks"] if (stage := _stage(item))],
                bool(data["interrupted"]) and time.time() - float(data["saved_at"]) < _RESTART_SECONDS,
                {str(key): int(value) for key, value in data["tally"].items()},
                [item for item in data["board"] if isinstance(item, dict)],
                {str(key): int(value) for key, value in data.get("numbers", {}).items()},
                [str(name) for name in data.get("auras", [])],
                {str(key): int(value) for key, value in data.get("invested", {}).items()},
                [str(text) for text in data.get("picks", [])],
            )  # fmt: skip
        except (KeyError, TypeError, ValueError, AttributeError):
            return fresh

    def fits(self, mode: str, stage: tuple[int, int]) -> bool:
        """是不是同一局：模式一样，而且没有退回到更早的节点。"""

        return self.stage is not None and self.mode == mode and stage >= self.stage

    def forget_match(self) -> None:
        self.stage = self.guide = None
        self.mode = self.guide_text = ""
        self.fights = self.choices = self.resumes = 0
        self.minutes = 0.0
        self.breaks, self.board, self.auras, self.numbers, self.invested, self.picks = [], [], [], {}, {}, []

    def save(self) -> None:
        if self.path is None:
            return
        names = ("season", "mode", "stage", "guide", "guide_text", "fights", "choices", "minutes", "resumes", "breaks", "interrupted", "tally", "board", "numbers", "auras", "invested", "picks")
        write_json(self.path, {name: getattr(self, name) for name in names} | {"saved_at": time.time()})


def load_effects(path: Path | None, season: str) -> dict[str, str]:
    """装备名 → 效果说明。跨对局留着，换赛季作废。"""

    data = read_json(path, {}) if path else {}
    if not isinstance(data, dict) or data.get("season") != season or not isinstance(data.get("effects"), dict):
        return {}
    return {str(name): str(text) for name, text in data["effects"].items() if text}


def save_effects(path: Path | None, season: str, effects: dict[str, str]) -> None:
    if path is not None:
        write_json(path, {"season": season, "effects": effects})


def _stage(value: Any) -> tuple[int, int] | None:
    if value is None:
        return None
    plane, node = value
    return int(plane), int(node)
