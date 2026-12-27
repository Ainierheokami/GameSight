"""从一帧画面里读出对局状态。区域、文字都来自 ui.json，这里没有任何写死的坐标。"""

from __future__ import annotations

from collections import Counter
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

_READ_HEIGHT = 1440  # 小块文字放大到相当于这么高的画面再认
_READ_BORDER = 20
_STAR_STEP = 0.76  # 攻略卡片上相邻两颗星的间距，占星星那一条高度的比例
_LARGE_PART = 0.25  # 占画面高度超过这么多的区域按原图认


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


@dataclass(frozen=True, slots=True)
class GuideCard:
    """攻略里点开头像弹出的卡片；info 为空表示名字、费用、羁绊没能互相对上。"""

    text: str
    score: float
    info: UnitInfo | None
    star: int | None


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
        """小块文字（尤其单个数字）直接认常常什么都找不到：放大并在四周补一圈边再认，坐标换算回原图。"""

        import cv2

        height, width = frame.shape[:2]
        box = parse_region(region, (width, height))
        if box is None or box.height > height * _LARGE_PART:
            return self.read_lines(frame, region)
        crop = np.ascontiguousarray(frame[box.y : box.y + box.height, box.x : box.x + box.width, :3])
        scale = max(1.0, _READ_HEIGHT / height)
        crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        crop = cv2.copyMakeBorder(crop, _READ_BORDER, _READ_BORDER, _READ_BORDER, _READ_BORDER, cv2.BORDER_REPLICATE)
        lines = []
        for line in self.reader.read(crop, region=None, lang=self.lang):
            x, y = (line.box.x - _READ_BORDER) / scale, (line.box.y - _READ_BORDER) / scale
            place = Rect(
                box.x + round(x), box.y + round(y), max(1, round(line.box.width / scale)), max(1, round(line.box.height / scale))
            )
            lines.append(TextLine(line.text, line.score, place, ()))
        return lines or self.read_lines(frame, region)

    def look(self, frame: np.ndarray) -> Look:
        lines = self.read_lines(frame)
        height, width = frame.shape[:2]
        confident = [line for line in lines if line.score >= float(self.ui["min_text_score"])]
        return Look(frame, lines, recognize(self.rules, confident, (width, height)), [line.text for line in lines])

    def _box(self, frame: np.ndarray, entry: dict[str, Any]) -> str:
        """要读的那一块。「图标+数字」整体居中的，位数一多数字就往左挪：框放宽，从图标右边开始读，才不会切掉头一位。"""

        if not (tint := entry.get("after_icon")):
            return str(entry["box"])
        import cv2

        height, width = frame.shape[:2]
        area = parse_region(entry["box"], (width, height))
        assert area is not None
        hsv = cv2.cvtColor(np.ascontiguousarray(frame[area.y : area.y + area.height, area.x : area.x + area.width, :3]), cv2.COLOR_BGR2HSV)
        low, high = np.array([tint[0], 110, 60], np.uint8), np.array([tint[1], 255, 255], np.uint8)
        columns = np.flatnonzero((cv2.inRange(hsv, low, high) > 0).mean(axis=0) > 0.12)
        if not columns.size:
            return str(entry["box"])
        skip = int(columns[-1]) + 1
        return f"{(area.x + skip) / width:.5f} {area.y / height:.5f} {(area.width - skip) / width:.5f} {area.height / height:.5f}"

    def read_again(self, frame: np.ndarray, name: str, *, limit: int = 4) -> list[int]:
        """同一块数字换几种截法各读一遍，拿来互相核对。"""

        entry = self.item("regions", name)
        entry = {**entry, "box": self._box(frame, entry)}
        x, y, w, h = (float(value) for value in entry["box"].split())
        readings = [self._interpret(entry, self.read_lines(frame, entry["box"]))]
        for margin in (0.15, 0.3, 0.45)[: limit - 1]:
            dx, dy = margin * h * frame.shape[0] / frame.shape[1], margin * h
            readings.append(self._interpret(entry, self._read_tight(frame, f"{x - dx:.4f} {y - dy:.4f} {w + 2 * dx:.4f} {h + 2 * dy:.4f}")))
        return [reading.value for reading in readings if isinstance(reading.value, int)]

    def read_region(self, frame: np.ndarray, name: str, seen: list[TextLine] | None = None) -> Reading:
        """读一块区域。seen 是已经认过的大块里的文字，里面有就不用再认一遍。"""

        entry = self.item("regions", name)
        if seen:
            area = parse_region(entry["box"], (frame.shape[1], frame.shape[0]))
            reading = self._interpret(entry, [line for line in seen if _center_in(line.box, area)])
            if reading.value is not None or (reading.text and entry.get("read") != "number" and "pattern" not in entry):
                return reading
        entry = {**entry, "box": self._box(frame, entry)}
        reading = self._interpret(entry, self._read_tight(frame, entry["box"]))
        if entry.get("double_check") and isinstance(reading.value, int):  # 读错一次就会少花或多花一大笔，两种读法对上才算
            votes = Counter(self.read_again(frame, name, limit=1))
            if votes[reading.value] == 0:
                votes = Counter([reading.value, *self.read_again(frame, name)])
                value = max(votes, key=lambda number: (votes[number], number))
                return replace(reading, text=str(value), value=value)
        if reading.value is None and (entry.get("read") == "number" or "pattern" in entry):
            plain = self._interpret(entry, self.read_lines(frame, entry["box"]))  # 放大补边偶尔反而认坏（Lv.3 → E^7）
            if plain.value is not None:
                return plain
            for margin in entry.get("margins", ()):  # 字离边太近或太远都可能整行认不出，换几种边距
                x, y, w, h = (float(value) for value in entry["box"].split())
                pad = margin * h * frame.shape[0]
                dx, dy = pad / frame.shape[1], pad / frame.shape[0]
                wider = self._interpret(entry, self._read_tight(frame, f"{x - dx:.4f} {y - dy:.4f} {w + 2 * dx:.4f} {h + 2 * dy:.4f}"))
                if wider.value is not None:
                    return wider
            if entry.get("turns_red"):  # 备战席满了会变成红字，紫底上亮度太接近；红减蓝之后就分得开
                colours = frame.astype(np.int16)
                ink = 255 - np.clip(colours[:, :, 2] - colours[:, :, 0], 0, 255).astype(np.uint8)
                red = self._interpret(entry, self._read_tight(np.repeat(ink[:, :, None], 3, 2), entry["box"]))
                if red.value is not None:
                    return red
        return reading

    def lines_in(self, look: Look, name: str) -> list[TextLine]:
        area = parse_region(self.item("regions", name)["box"], look.size)
        good = float(self.ui["min_text_score"])
        return [line for line in look.lines if line.score >= good and _center_in(line.box, area)]

    def _interpret(self, entry: dict[str, Any], lines: list[TextLine]) -> Reading:
        text = " ".join(line.text for line in lines).strip()
        if not text:
            return Reading()
        wanted = [line for line in lines if re.search(r"\d", line.text.translate(_DIGITS))]  # 旁边的图标常被认成低分的怪字
        score = min(line.score for line in wanted or lines)
        if entry.get("read") == "number":
            found = re.search(r"\d+", text.translate(_DIGITS))
            value: Any = int(found.group(0)) if found else None
        elif pattern := entry.get("pattern"):
            single = next((line for line in lines if re.search(pattern, line.text)), None)
            found = re.search(pattern, single.text if single else text)
            score = single.score if single else score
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
        found = self._match_button(entry, lines) or self._match_button(entry, self._read_tight(look.frame, entry["region"]))
        if found is None and "at" in entry and look.screen_id in entry["screens"]:
            # 有的按钮字体 OCR 认不稳：画面已经确认了，就按核对过的位置点
            x, y = (float(value) for value in entry["at"].split())
            found = Rect(round(x * look.size[0]), round(y * look.size[1]), 1, 1)
        return found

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

    def slot_center(self, group: str, index: int, size: tuple[int, int], frame: np.ndarray | None = None) -> tuple[int, int]:
        x, y = (float(value) for value in self._centers(group, frame)[index].split())
        return round(x * size[0]), round(y * size[1])

    def _centers(self, group: str, frame: np.ndarray | None) -> list[str]:
        """有的羁绊会在这一排多召唤一个角色，整排跟着挪：探一下平时空着的那块有没有东西，就知道现在是哪种排法。"""

        entry = self.item("slots", group)
        moved = entry.get("moved")
        if not moved or frame is None:
            return entry["centers"]
        if guests := self.guests(frame, group):
            return moved["guests"][guests - 1]["centers"]
        return moved["centers"] if self._busy(frame, moved["probe"], float(moved["std"])) else entry["centers"]

    @staticmethod
    def _busy(frame: np.ndarray, region: str, least: float) -> bool:
        box = parse_region(region, (frame.shape[1], frame.shape[0]))
        assert box is not None
        crop = frame[box.y : box.y + box.height, box.x : box.x + box.width, :3].astype(np.float32)
        return float(crop.std(axis=(0, 1)).mean()) >= least

    def guests(self, frame: np.ndarray, group: str = "back") -> int:
        """多出来的格子在最右边、有东西却没有星星：不是角色（佩佩一类），占上场人数，但不能换也不能卖。返回有几只。"""

        layouts = (self.item("slots", group).get("moved") or {}).get("guests", [])
        for count, guest in reversed(list(enumerate(layouts, 1))):  # 越多整排越宽，先看最宽的那种
            if not self._busy(frame, guest["probe"], float(guest["std"])):
                continue
            box = parse_region(guest["box"], (frame.shape[1], frame.shape[0]))
            assert box is not None
            if self._stars_in(frame[box.y : box.y + box.height, box.x : box.x + box.width]) is None:
                return count
        return 0

    def slot_box(self, group: str, index: int, size: tuple[int, int], frame: np.ndarray | None = None) -> Rect:
        entry = self.item("slots", group)
        width, height = (float(value) for value in entry["size"].split())
        x, y = (float(value) for value in self._centers(group, frame)[index].split())
        top = float(entry["top"]) if "top" in entry else y - height / 2
        box = parse_region(f"{max(0.0, x - width / 2)} {max(0.0, top)} {width} {height}", size)
        assert box is not None
        return box

    def slot_crop(self, frame: np.ndarray, group: str, index: int) -> np.ndarray:
        height, width = frame.shape[:2]
        box = self.slot_box(group, index, (width, height), frame)
        return frame[box.y : box.y + box.height, box.x : box.x + box.width]

    def occupied(self, frame: np.ndarray, group: str, index: int) -> bool:
        """空格子颜色很平；有头像或装备图标的地方明暗、颜色变化大。

        背景本身就花的格子（装备栏压在幕布上）看外面有没有一圈方框，和图标是亮是暗无关。
        """

        if "framed" in self.item("slots", group):
            return self._framed(frame, group, index)
        crop = self.slot_crop(frame, group, index)
        height, width = crop.shape[:2]
        inner = crop[height // 6 : height - height // 6, width // 6 : width - width // 6, :3].astype(np.float32)
        return float(inner.std(axis=(0, 1)).mean()) >= float(self.ui.get("occupied_std", 24.0))

    def _framed(self, frame: np.ndarray, group: str, index: int) -> bool:
        """格子四边里至少三边是连着的直线，就算有框。``rise``：没有道具时整列会往上提一点。"""

        entry, height = self.item("slots", group), frame.shape[0]
        half, rise, slack = round(float(entry["framed"]) * height / 2), round(float(entry.get("rise", 0)) * height), 6
        x, y = self.slot_center(group, index, (frame.shape[1], height))
        top, left = max(0, y - half - rise - slack), max(0, x - half - slack)
        gray = frame[top : y + half + slack, left : x + half + slack, :3].astype(np.float32).mean(axis=2)
        across, down = np.zeros(gray.shape, bool), np.zeros(gray.shape, bool)
        across[:, 2:-2] = np.abs(gray[:, 4:] - gray[:, :-4]) > 14
        down[2:-2] = np.abs(gray[4:] - gray[:-4]) > 14
        # 线允许粗一点、偏一两个像素
        across[:, 1:-1] |= across[:, 2:] | across[:, :-2]
        down[1:-1] |= down[2:] | down[:-2]
        reach, x, y = round(half * 0.8), x - left, y - top
        best = 0.0
        for cy in range(max(half, y - rise - 4), min(gray.shape[0] - half, y + 5)):
            for cx in range(max(half, x - 4), min(gray.shape[1] - half, x + 5), 2):
                rows, columns = slice(cy - reach, cy + reach), slice(cx - reach, cx + reach)
                sides = (across[rows, cx - half], across[rows, cx + half], down[cy - half, columns], down[cy + half, columns])
                best = max(best, sorted(float(side.mean()) for side in sides)[1])
        return best >= float(entry.get("framed_level", 0.8))

    def worn(self, frame: np.ndarray, group: str, index: int) -> int | None:
        """头像下面排着几件装备；没校准返回 None。图标居中连着排，看有花纹的那一段有多宽。"""

        rule = self.ui.get("worn", {})
        if not rule.get("calibrated") or group not in rule["below"]:
            return None
        height = frame.shape[0]
        x, y = self.slot_center(group, index, (frame.shape[1], height), frame)
        top, tall, pitch = (round(float(value) * height) for value in (rule["below"][group], rule["height"], rule["pitch"]))
        band = frame[y + top : y + top + tall, max(0, x - round(1.38 * pitch)) : x + round(1.38 * pitch), :3].astype(np.float32)
        busy = np.flatnonzero(band.std(axis=0).max(axis=1) >= float(rule["std"]))
        return min(3, round((busy[-1] - busy[0] + 1) / pitch)) if busy.size else 0

    def signature(self, frame: np.ndarray, group: str, index: int) -> np.ndarray:
        """格子的小缩略图，用来判断里面的角色有没有变，不用素材库。"""

        crop = self.slot_crop(frame, group, index)[:, :, :3].astype(np.float32)
        rows = np.array_split(np.arange(crop.shape[0]), 12)
        columns = np.array_split(np.arange(crop.shape[1]), 10)
        return np.array([[crop[np.ix_(row, column)].mean(axis=(0, 1)) for column in columns] for row in rows])

    @staticmethod
    def same_signature(left: np.ndarray, right: np.ndarray, limit: float = 9.0) -> bool:
        return left.shape == right.shape and float(np.abs(left - right).mean()) <= limit

    def slot_stars(self, frame: np.ndarray, group: str, index: int) -> int | None:
        """头像底部中间排着的星星有几颗；看不准返回 None。"""

        return self._stars_in(self.slot_crop(frame, group, index))

    @staticmethod
    def _stars_in(crop: np.ndarray) -> int | None:
        import cv2

        if not crop.size:
            return None
        crop = cv2.resize(crop[..., :3], (140, 160), interpolation=cv2.INTER_CUBIC)
        gold = cv2.inRange(cv2.cvtColor(crop, cv2.COLOR_BGR2HSV), (8, 40, 225), (32, 200, 255)) > 0
        y, step = 137, 30

        def star(offset: float) -> bool:
            x = round(70 + offset * step)
            return float(gold[y - 9 : y + 10, x - 5 : x + 6].mean()) >= 0.3

        if star(-0.5) and star(0.5) and not star(0):
            return 4 if star(-1.5) and star(1.5) else 2
        if star(0):
            return 3 if star(-1) and star(1) else 1
        return None

    # ---- 商店 ----

    def _inner(self, box: Rect, relative: str) -> str:
        x, y, w, h = (float(value) for value in relative.split())
        return f"{box.x + x * box.width:.0f} {box.y + y * box.height:.0f} {w * box.width:.0f} {h * box.height:.0f}"

    def read_shop(self, frame: np.ndarray, *, strict: bool = True) -> list[UnitInfo | None]:
        """每张牌的名字、费用、羁绊、站位都直接从画面读，数据文件只用来纠正认错的字。

        有牌但读不清时抛 ValueError，不拿猜的内容去花钱；strict=False 时把它当空位，不买就是了。
        """

        height, width = frame.shape[:2]
        size = (width, height)
        entry = self.item("slots", "shop")
        boxes = [self.slot_box("shop", index, size) for index in range(self.slot_count("shop"))]
        left, right = min(box.x for box in boxes), max(box.x + box.width for box in boxes)
        seen = self.read_lines(frame, f"{left} {boxes[0].y} {right - left} {boxes[0].height}")
        seen = [line for line in seen if line.score >= float(self.ui["min_text_score"])]
        trial_word = clean_name(str(self.ui.get("trial_word", "")))
        cards: list[UnitInfo | None] = []
        for index, box in enumerate(boxes):
            lines = [line for line in seen if _center_in(line.box, box)]
            worded = any(re.search(r"[^\W\d_a-zA-Z]", line.text) for line in lines)  # 空牌位的花纹会被认成数字
            if not self.occupied(frame, "shop", index) and not worded:
                cards.append(None)
                continue

            def part(key: str, box: Rect = box, lines: list[TextLine] = lines) -> list[TextLine]:
                area = self._inner(box, entry[key])
                found = [line for line in lines if _center_in(line.box, parse_region(area, size))]
                return found or (self._read_tight(frame, area) if key in {"name", "cost"} else [])

            name = "".join(line.text for line in part("name")).strip()
            cost, bonds = self._cost(part("cost")), self.profile.known_bonds([line.text for line in part("bonds")])
            known = self.profile.find_unit(name, cost=cost or 0, bonds=bonds) if name else None
            if cost is None and known is not None:
                cost = known.cost  # 买完还会核对金币，价格不对会发现
            if (not name or cost is None) and not strict:
                cards.append(None)
                continue
            if not name or cost is None:
                raise ValueError(f"商店第 {index + 1} 张牌读不清：名字「{name}」，费用「{cost if cost is not None else '？'}」")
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

    def align_detail(self, frame: np.ndarray) -> np.ndarray:
        """最后一战时面板底下没有出售那排按钮，整体偏下，偏多少随内容变：按站位那行字把画面挪回平时的位置再读。"""

        if not (band := self.ui.get("detail_band")):
            return frame
        size = (frame.shape[1], frame.shape[0])
        words = [line for line in self.read_lines(frame, band) if line.text.strip() in self.ui["position_words"]]
        usual = parse_region(self.item("regions", "detail_position")["box"], size)
        sell = parse_region(self.item("regions", "detail_sell")["box"], size)
        assert usual is not None and sell is not None
        shift = round(words[0].box.y + words[0].box.height / 2 - usual.y - usual.height / 2) if words else 0
        if shift <= 3:  # 认字的框本来就会差一两个像素
            return frame
        moved = np.zeros_like(frame)
        moved[: sell.y] = frame[shift : shift + sell.y]  # 售价那一块不要，免得把露出来的商店金币当成售价
        return moved

    def read_detail(self, frame: np.ndarray) -> UnitDetail:
        """整块面板先认一遍，缺的再单独放大认。"""

        frame = self.align_detail(frame)
        names = ("detail_name", "detail_cost", "detail_position", "detail_bonds", "detail_sell")
        boxes = [parse_region(self.item("regions", key)["box"], (frame.shape[1], frame.shape[0])) for key in names]
        areas = [box for box in boxes if box is not None]
        left, top = min(box.x for box in areas), min(box.y for box in areas)
        right, bottom = max(box.x + box.width for box in areas), max(box.y + box.height for box in areas[:-1])
        seen = [
            line
            for line in self.read_lines(frame, f"{left} {top} {right - left} {bottom - top}")
            if line.score >= float(self.ui["min_text_score"])
        ]
        name = self.read_region(frame, "detail_name", seen).text
        cost = self.read_region(frame, "detail_cost", seen).value
        if not name or not isinstance(cost, int):
            raise ValueError(f"角色详情读不清：名字「{name}」，费用「{cost}」")
        words = self.read_region(frame, "detail_position", seen).text
        position = next((value for word, value in self.ui["position_words"].items() if word in words), UNKNOWN)
        bonds = self.profile.known_bonds(re.split(r"[\s|]+", self.read_region(frame, "detail_bonds", seen).text))
        price = self.read_region(frame, "detail_sell").value
        info = self.resolve_unit(name, cost, bonds, position)
        amount = price if isinstance(price, int) else None
        return UnitDetail(info, self.profile.star_from_price(cost, amount) if amount is not None else self._detail_stars(frame), amount)

    def _detail_stars(self, frame: np.ndarray) -> int | None:
        """面板顶上深色小牌里的星星：没有售价时靠它，试用角色的星是蓝色的，所以只看亮度不看颜色。"""

        import cv2

        area = parse_region(self.ui.get("detail_stars"), (frame.shape[1], frame.shape[0]))
        if area is None:
            return None
        bright = (frame[area.y : area.y + area.height, area.x : area.x + area.width, :3].max(2) > 200).astype(np.uint8)
        sizes = cv2.connectedComponentsWithStats(bright)[2][1:, cv2.CC_STAT_AREA]
        count = int((sizes >= 12 * (frame.shape[1] / 1280) ** 2).sum())
        return count if 1 <= count <= 4 else None

    # ---- 攻略里的角色卡片 ----

    def read_card(self, frame: np.ndarray, *, board: bool = False) -> GuideCard | None:
        """卡片贴着头像弹出，左右位置不固定，靠「前台 / 后台」那行字定位；没有卡片返回 None。

        board：棋盘上弹出的同一种卡片，上下位置也不固定，卡片上没有星级。
        """

        layout = self.ui["guide_card"] | (self.ui["board_card"] if board else {})
        height, width = frame.shape[:2]
        lines = [line for line in self.read_lines(frame, layout["band"]) if line.score >= float(self.ui["min_text_score"])]
        top, bottom = (float(value) for value in layout["position_y"].split())
        mark = None
        for line in lines:
            word = re.search(r"(前后台|前台|后台)$", line.text.strip())
            if word and top * height <= line.box.y + line.box.height / 2 <= bottom * height:
                mark = line, word.group()
        if mark is None:
            return None
        line, word = mark
        shift = (line.box.y + line.box.height / 2) / height - float(layout["position_at"]) if board else 0.0
        left = (line.box.x + line.box.width) / width - float(layout["position_right"]) - len(word) * float(layout["char_width"])

        def part(key: str) -> Rect:
            x, y, w, h = (float(value) for value in layout[key].split())
            return Rect(round((left + x) * width), round((y + shift) * height), round(w * width), round(h * height))

        def inside(key: str) -> list[TextLine]:
            return [item for item in lines if _center_in(item.box, part(key))]

        def alone(key: str) -> list[TextLine]:
            area = part(key)
            return self._read_tight(frame, f"{area.x} {area.y} {area.width} {area.height}")

        named = inside("name") or alone("name")  # 两个字的名字挨着头像，整条一起认时会漏
        name = "".join(item.text for item in named).strip()
        cost = self._cost(inside("cost"))
        if cost is None:
            cost = self._cost(alone("cost"))
        bonds = self.profile.known_bonds([word for item in inside("bonds") for word in re.split(r"[\s|]+", item.text)])
        info = self.profile.find_unit(name, cost=cost or 0, bonds=bonds) if name else None
        score = min((item.score for item in named), default=0.0)
        if info is not None:
            # 名字一字不差时，费用和羁绊里有一样对得上就行（或都没读到）；名字有出入时，两样都不能矛盾
            exact = score >= 0.9 and clean_name(name) in {clean_name(text) for text in (info.name, *info.aliases)}
            same = [cost == info.cost] if cost else []
            same += [bool(set(bonds) & set(info.bonds))] if bonds else []
            if not (any(same) or not same if exact else same and all(same)):
                info = None
        return GuideCard(name, score, info, None if board else self._count_stars(frame, part("stars")))

    @staticmethod
    def _count_stars(frame: np.ndarray, box: Rect) -> int | None:
        crop = frame[max(0, box.y) : box.y + box.height, max(0, box.x) : box.x + box.width, :3]
        if not crop.size:
            return None
        import cv2

        # 星星挨得很近，分辨率一高就连成一片，所以量总宽度，不数块数
        height = 60
        crop = cv2.resize(crop, (round(crop.shape[1] * height / crop.shape[0]), height), interpolation=cv2.INTER_CUBIC)
        gold = cv2.inRange(cv2.cvtColor(crop, cv2.COLOR_BGR2HSV), (12, 60, 190), (32, 255, 255))
        columns = np.flatnonzero((gold > 0).sum(axis=0) >= 5)
        if not columns.size:
            return None
        found = round(float(columns[-1] - columns[0] + 1) / (_STAR_STEP * height))
        return found if 1 <= found <= 4 else None

    def carry_mark(self, frame: np.ndarray, group: str, index: int) -> bool:
        """主力的头像左上角有个黑底金色的圆标。"""

        box = self.slot_box(group, index, (frame.shape[1], frame.shape[0]))
        x, y, w, h = (float(value) for value in self.ui["guide_card"]["carry"].split())
        crop = frame[
            box.y + round(y * box.height) : box.y + round((y + h) * box.height),
            box.x + round(x * box.width) : box.x + round((x + w) * box.width),
            :3,
        ]
        import cv2

        hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
        gold = float((cv2.inRange(hsv, (14, 110, 170), (34, 255, 255)) > 0).mean())
        dark = float((hsv[..., 2] < 60).mean())
        return gold > 0.05 and dark > 0.2

    # ---- 几选一 ----

    def read_options(self, look: Look) -> list[tuple[str, Rect]]:
        """把选项区域里的文字按左右分成几栏，返回（整栏文字, 点击范围）。"""

        name = f"options_{look.screen_id}"
        area = parse_region(self.item("regions", name if name in self.ui["regions"] else "options")["box"], look.size)
        lines = [line for line in look.lines if area is None or _center_in(line.box, area)]
        lines = [line for line in lines if line.score >= float(self.ui["min_text_score"])]
        if rows := (self.ui["regions"].get(name) or {}).get("rows"):
            return self._option_rows(look, lines, rows)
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
            if len(clean_name(text)) < int((self.ui["regions"].get(name) or {}).get("min_chars", 3)):
                continue
            options.append((text, column[0].box))  # 点标题，不点到下面的角色、装备小图标
        if (button := self.ui["buttons"].get(f"pick_{look.screen_id}")) and options:  # 点卡片没用、要点各自下面那个按钮的
            under = [line.box for line in look.lines if _center_in(line.box, parse_region(button["region"], look.size))]
            if under:
                options = [(text, min(under, key=lambda spot: abs(spot.x + spot.width / 2 - box.x - box.width / 2))) for text, box in options]
        return options

    @staticmethod
    def _option_rows(look: Look, lines: list[TextLine], rows: dict[str, Any]) -> list[tuple[str, Rect]]:
        """从上往下排的选项：遇到彩色标题条、或和上一行隔得远，就是新的一个。"""

        height, width = look.frame.shape[:2]
        least, most = (float(value) * width for value in rows["left"].split())
        groups: list[list[TextLine]] = []
        last = 0.0
        for line in sorted((item for item in lines if least <= item.box.x <= most), key=lambda item: item.box.y):
            middle = line.box.y + line.box.height / 2
            left = int(float(rows["bar_x"]) * width)
            blue, green, red = (float(value) for value in np.median(look.frame[int(middle) - 2 : int(middle) + 3, left : left + 6], axis=(0, 1))[:3])
            top, low = max(blue, green, red), min(blue, green, red)
            if not groups or (top > 90 and top - low > 0.3 * top) or middle - last > float(rows["gap"]) * height:
                groups.append([])
            groups[-1].append(line)
            last = middle
        return [(" ".join(line.text for line in group), group[0].box) for group in groups]


def _center_in(box: Rect, area: Rect | None) -> bool:
    if area is None:
        return True
    x, y = box.x + box.width / 2, box.y + box.height / 2
    return area.x <= x < area.x + area.width and area.y <= y < area.y + area.height
