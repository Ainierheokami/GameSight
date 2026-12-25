"""从一帧画面里读出对局状态。区域、文字都来自 ui.json，这里没有任何写死的坐标。"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import re
from typing import Any

import numpy as np

from gamesight.autochess.models import BACK, BOTH, FRONT, UNKNOWN, UnitInfo
from gamesight.autochess.profile import ChessProfile, clean_name
from gamesight.core.contracts import Rect
from gamesight.vision.ocr import TextLine, find_in_lines, parse_region, text_reader
from gamesight.vision.screens import ScreenRule, parse_rules, recognize

_DIGITS = str.maketrans({"O": "0", "o": "0", "Q": "0", "l": "1", "I": "1", "|": "1", "S": "5", "B": "8", "Z": "2"})


@dataclass(frozen=True, slots=True)
class Reading:
    """一个区域读到的内容；value 为空表示没读出来或把握不够。"""

    text: str = ""
    score: float = 0.0
    value: int | tuple[int, ...] | None = None


@dataclass(slots=True)
class Look:
    """一次观察：帧、整屏文字、认出的画面。"""

    frame: np.ndarray
    lines: list[TextLine]
    screen: ScreenRule | None
    seen: list[str] = field(default_factory=list)

    @property
    def screen_id(self) -> str:
        return self.screen.id if self.screen else ""

    @property
    def size(self) -> tuple[int, int]:
        height, width = self.frame.shape[:2]
        return width, height


@dataclass(frozen=True, slots=True)
class UnitDetail:
    info: UnitInfo
    star: int | None
    price: int | None


class Uncalibrated(RuntimeError):
    """要用到的界面项还没在真机上核对过。"""


class Perception:
    def __init__(self, profile: ChessProfile, *, reader: Any = text_reader, lang: str = "", trial: bool = False) -> None:
        self.profile = profile
        self.ui = profile.ui
        self.reader = reader
        self.lang = lang
        # 试运行：靠文字对上的画面和按钮允许先用；只靠位置的仍然必须校准过
        self.trial = trial
        self.rules = parse_rules({"screens": self.ui["screens"]})
        self._screen_ready = {str(item["id"]): bool(item.get("calibrated")) for item in self.ui["screens"]}

    # ---- 校准状态 ----

    def screen_ready(self, screen_id: str) -> bool:
        return self.trial or self._screen_ready.get(screen_id, False)

    def item(self, group: str, name: str) -> dict[str, Any]:
        try:
            return self.ui[group][name]
        except KeyError:
            raise ValueError(f"ui.json 的 {group} 里没有「{name}」") from None

    def require(self, group: str, name: str, *, by_text: bool = False) -> dict[str, Any]:
        entry = self.item(group, name)
        if not entry.get("calibrated") and not (by_text and self.trial):
            raise Uncalibrated(f"界面项 {group}.{name} 还没在真机上校准，没有按位置操作")
        return entry

    # ---- 看画面 ----

    def read_lines(self, frame: np.ndarray, region: str = "") -> list[TextLine]:
        height, width = frame.shape[:2]
        return self.reader.read(frame, region=parse_region(region, (width, height)), lang=self.lang)

    def _read_tight(self, frame: np.ndarray, region: str) -> list[TextLine]:
        """框太贴着字时 OCR 可能什么都找不到；这时带上周围一圈再认，只留框里的字。"""

        lines = self.read_lines(frame, region)
        height, width = frame.shape[:2]
        box = parse_region(region, (width, height))
        if lines or box is None:
            return lines
        pad = box.height
        x, y = max(0, box.x - pad), max(0, box.y - pad)
        right, bottom = min(width, box.x + box.width + pad), min(height, box.y + box.height + pad)
        around = self.read_lines(frame, f"{x} {y} {right - x} {bottom - y}")
        return [line for line in around if _center_in(line.box, box)]

    def look(self, frame: np.ndarray) -> Look:
        lines = self.read_lines(frame)
        height, width = frame.shape[:2]
        confident = [line for line in lines if line.score >= float(self.ui["min_text_score"])]
        return Look(frame, lines, recognize(self.rules, confident, (width, height)), [line.text for line in lines])

    def read_region(self, frame: np.ndarray, name: str) -> Reading:
        entry = self.item("regions", name)
        lines = self._read_tight(frame, entry["box"])
        text = " ".join(line.text for line in lines).strip()
        if not text:
            return Reading()
        score = min(line.score for line in lines)
        if entry.get("read") == "number":
            found = re.search(r"\d+", text.translate(_DIGITS))
            value: Any = int(found.group(0)) if found else None
        elif pattern := entry.get("pattern"):
            found = re.search(pattern, text)
            groups = found.groups() if found else ()
            digits = [part for part in groups if part and part.isdigit()]
            value = (int(digits[0]) if len(digits) == 1 else tuple(int(part) for part in digits)) if digits else None
        else:
            return Reading(text, score)
        return Reading(text, score, value if score >= float(self.ui["min_number_score"]) else None)

    def find_button(self, look: Look, name: str) -> Rect | None:
        entry = self.require("buttons", name, by_text=True)
        area = parse_region(entry["region"], look.size)
        lines = [line for line in look.lines if _center_in(line.box, area)]
        return self._match_button(entry, lines) or self._match_button(entry, self._read_tight(look.frame, entry["region"]))

    def _match_button(self, entry: dict[str, Any], lines: list[TextLine]) -> Rect | None:
        banned = [clean_name(word) for word in self.ui.get("never_click", [])]
        lines = [line for line in lines if not any(word in clean_name(line.text) for word in banned)]
        for text in str(entry["text"]).split("|"):  # 前面的候选优先
            hits = find_in_lines(lines, text, min_score=float(self.ui["min_text_score"]))
            if hits:
                return hits[0].box
        return None

    # ---- 格子 ----

    def slot_count(self, group: str) -> int:
        return len(self.item("slots", group)["centers"])

    def slot_center(self, group: str, index: int, size: tuple[int, int]) -> tuple[int, int]:
        entry = self.item("slots", group)
        x, y = (float(value) for value in entry["centers"][index].split())
        return round(x * size[0]), round(y * size[1])

    def slot_box(self, group: str, index: int, size: tuple[int, int]) -> Rect:
        entry = self.item("slots", group)
        width, height = (float(value) for value in entry["size"].split())
        x, y = (float(value) for value in entry["centers"][index].split())
        top = float(entry["top"]) if "top" in entry else y - height / 2
        box = parse_region(f"{max(0.0, x - width / 2)} {max(0.0, top)} {width} {height}", size)
        assert box is not None
        return box

    def slot_crop(self, frame: np.ndarray, group: str, index: int) -> np.ndarray:
        height, width = frame.shape[:2]
        box = self.slot_box(group, index, (width, height))
        return frame[box.y : box.y + box.height, box.x : box.x + box.width]

    def occupied(self, frame: np.ndarray, group: str, index: int) -> bool:
        """空格子颜色很平；有头像或装备图标的地方明暗、颜色变化大。"""

        crop = self.slot_crop(frame, group, index)
        height, width = crop.shape[:2]
        inner = crop[height // 6 : height - height // 6, width // 6 : width - width // 6, :3].astype(np.float32)
        return float(inner.std(axis=(0, 1)).mean()) >= float(self.ui.get("occupied_std", 24.0))

    def signature(self, frame: np.ndarray, group: str, index: int) -> np.ndarray:
        """格子的小缩略图，用来判断里面的角色有没有变，不用素材库。"""

        crop = self.slot_crop(frame, group, index)[:, :, :3].astype(np.float32)
        rows = np.array_split(np.arange(crop.shape[0]), 12)
        columns = np.array_split(np.arange(crop.shape[1]), 10)
        return np.array([[crop[np.ix_(row, column)].mean(axis=(0, 1)) for column in columns] for row in rows])

    @staticmethod
    def same_signature(left: np.ndarray, right: np.ndarray, limit: float = 9.0) -> bool:
        return left.shape == right.shape and float(np.abs(left - right).mean()) <= limit

    # ---- 商店 ----

    def _inner(self, box: Rect, relative: str) -> str:
        x, y, w, h = (float(value) for value in relative.split())
        return f"{box.x + x * box.width:.0f} {box.y + y * box.height:.0f} {w * box.width:.0f} {h * box.height:.0f}"

    def read_shop(self, frame: np.ndarray) -> list[UnitInfo | None]:
        """每张牌的名字、费用、羁绊、站位都直接从画面读，数据文件只用来纠正认错的字。

        有牌但读不清时抛 ValueError，不拿猜的内容去花钱。
        """

        height, width = frame.shape[:2]
        entry = self.item("slots", "shop")
        cards: list[UnitInfo | None] = []
        for index in range(self.slot_count("shop")):
            box = self.slot_box("shop", index, (width, height))
            lines = self.read_lines(frame, f"{box.x} {box.y} {box.width} {box.height}")
            lines = [line for line in lines if line.score >= float(self.ui["min_text_score"])]
            if not lines:
                if self.occupied(frame, "shop", index):
                    raise ValueError(f"商店第 {index + 1} 张牌有内容，但一个字都没认出来")
                cards.append(None)
                continue
            texts = {
                key: [line for line in lines if _center_in(line.box, parse_region(self._inner(box, entry[key]), (width, height)))]
                for key in ("name", "cost", "bonds")
            }
            cost = self._cost(texts["cost"])
            bonds = self.profile.known_bonds([line.text for line in texts["bonds"]])
            name = "".join(line.text for line in texts["name"]).strip()
            if not name or cost is None:
                raise ValueError(f"商店第 {index + 1} 张牌读不清：名字「{name}」，费用「{cost if cost is not None else '？'}」")
            trial_word = clean_name(str(self.ui.get("trial_word", "")))
            trial = bool(trial_word) and any(trial_word in clean_name(line.text) for line in lines)
            cards.append(self.resolve_unit(name, cost, bonds, self._card_position(frame, box, entry), trial))
        return cards

    @staticmethod
    def _cost(lines: list[TextLine]) -> int | None:
        found = re.findall(r"\d", " ".join(line.text for line in lines).translate(_DIGITS))
        return int(found[-1]) if found else None

    def resolve_unit(self, name: str, cost: int, bonds: tuple[str, ...], position: str, trial: bool = False) -> UnitInfo:
        """画面和数据合在一起：画面读到的费用、羁绊、站位优先，数据里没有的角色照样能用。"""

        known = self.profile.find_unit(name, cost=cost, bonds=bonds)
        if known is None:
            return UnitInfo(name, cost, bonds, position, trial=trial)
        return replace(
            known,
            cost=cost or known.cost,
            bonds=bonds if len(bonds) >= len(known.bonds) else known.bonds,
            position=position or known.position,
            trial=trial,
        )

    def _card_position(self, frame: np.ndarray, box: Rect, entry: dict[str, Any]) -> str:
        """牌右上角上下两个小方块：实心的是能站的位置。"""

        if not entry.get("calibrated") or "position_top" not in entry:
            return UNKNOWN
        lit = []
        radius = max(2, box.width // 90)
        for key in ("position_top", "position_bottom"):
            x, y = (float(value) for value in entry[key].split())
            cx, cy = round(box.x + x * box.width), round(box.y + y * box.height)
            patch = frame[max(0, cy - radius) : cy + radius + 1, max(0, cx - radius) : cx + radius + 1, :3]
            lit.append(patch.size > 0 and float(patch.mean()) >= 170)
        return {(True, True): BOTH, (True, False): FRONT, (False, True): BACK}.get((lit[0], lit[1]), UNKNOWN)

    # ---- 角色详情 ----

    def read_detail(self, frame: np.ndarray) -> UnitDetail:
        name = self.read_region(frame, "detail_name").text
        cost = self.read_region(frame, "detail_cost").value
        if not name or not isinstance(cost, int):
            raise ValueError(f"角色详情读不清：名字「{name}」，费用「{cost}」")
        words = self.read_region(frame, "detail_position").text
        position = next((value for word, value in self.ui["position_words"].items() if word in words), UNKNOWN)
        bonds = self.profile.known_bonds(re.split(r"[\s|]+", self.read_region(frame, "detail_bonds").text))
        price = self.read_region(frame, "detail_sell").value
        info = self.resolve_unit(name, cost, bonds, position)
        amount = price if isinstance(price, int) else None
        return UnitDetail(info, self.profile.star_from_price(cost, amount) if amount is not None else None, amount)

    # ---- 几选一 ----

    def read_options(self, look: Look) -> list[tuple[str, Rect]]:
        """把选项区域里的文字按左右分成几栏，返回（整栏文字, 点击范围）。"""

        area = parse_region(self.item("regions", "options")["box"], look.size)
        lines = [line for line in look.lines if area is None or _center_in(line.box, area)]
        lines = [line for line in lines if line.score >= float(self.ui["min_text_score"])]
        columns: list[list[TextLine]] = []
        for line in sorted(lines, key=lambda item: item.box.x):
            for column in columns:
                left = min(item.box.x for item in column)
                right = max(item.box.x + item.box.width for item in column)
                overlap = min(right, line.box.x + line.box.width) - max(left, line.box.x)
                if overlap > 0:
                    column.append(line)
                    break
            else:
                columns.append([line])
        options = []
        for column in columns:
            column.sort(key=lambda item: (item.box.y, item.box.x))
            text = " ".join(item.text for item in column)
            if len(clean_name(text)) < 3:
                continue
            options.append((text, column[0].box))  # 点标题，不点到下面的角色、装备小图标
        return options


def _center_in(box: Rect, area: Rect | None) -> bool:
    if area is None:
        return True
    x, y = box.x + box.width / 2, box.y + box.height / 2
    return area.x <= x < area.x + area.width and area.y <= y < area.y + area.height
