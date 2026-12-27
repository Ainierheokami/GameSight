"""读游戏自带的攻略：列表里的标题、热度、节奏，详情页里每个角色是谁、站哪、几星、谁是主力。

详情页只有头像，点一下头像会弹出写着名字、费用、羁绊的卡片，所以认的是字，不比对头像。
名字要和数据里的费用、羁绊对得上才算认出来，对不上的记成「未知」。读过的按赛季版本存起来，下次不用再读。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
import difflib
import math
from pathlib import Path
import re
import time
from typing import TYPE_CHECKING, Any

from gamesight.autochess.links import LinkTask, guide_tasks, tasks_met, title_counts
from gamesight.autochess.models import GameState
from gamesight.autochess.perception import Look
from gamesight.autochess.profile import ChessProfile, clean_name
from gamesight.core.contracts import Rect
from gamesight.core.logging_service import log_service
from gamesight.storage import read_json, write_json

if TYPE_CHECKING:
    from gamesight.autochess.session import ChessSession

UNKNOWN_UNIT = "未知"
_PACE = re.compile(r"(\d{1,2})级搜牌|速升(\d{1,2})级")
_LIKES = re.compile(r"(\d+(?:\.\d+)?)([KkWw万]?)$")
_TIMES = {"": 1, "k": 1_000, "w": 10_000, "万": 10_000}
_SAME_TITLE = 0.9


@dataclass(slots=True)
class GuideRow:
    """攻略列表里的一条。"""

    title: str
    box: Rect
    pace: str = ""
    roll_level: int = 0
    likes: int = 0
    version: str = ""
    applied: bool = False
    apply: Rect | None = None


def same_title(left: str, right: str) -> bool:
    """同一个标题两次认出来会差一两个字；数据文件里存的只有【】里那半截。"""

    a, b = sorted((clean_name(left), clean_name(right)), key=len)
    return (len(a) >= 5 and b.startswith(a)) or difflib.SequenceMatcher(None, a, b).ratio() >= _SAME_TITLE


def parse_rows(look: Look) -> list[GuideRow]:
    """标题都以【羁绊】开头；同一行右边是节奏和热度，下面一点是版本和按钮。"""

    height = look.size[1]
    rows = []
    heads = [line for line in look.lines if "【" in line.text and 0.2 < line.box.y / height < 0.82]
    for head in sorted(heads, key=lambda line: line.box.y):
        middle = head.box.y + head.box.height / 2

        def offset(box: Rect, middle: float = middle) -> float:
            return (box.y + box.height / 2 - middle) / height

        level = [line for line in look.lines if line.box.x > head.box.x and abs(offset(line.box)) < 0.018]
        below = [line for line in look.lines if -0.018 < offset(line.box) < 0.16]
        pace = _PACE.search(" ".join([head.text, *(line.text for line in level)]))
        row = GuideRow(_PACE.sub("", head.text[head.text.index("【") :]).strip(" |｜丨"), head.box)
        if pace:
            row.pace, row.roll_level = pace.group(), int(pace.group(1) or pace.group(2))
        for line in level:
            if line.box.x > 0.8 * look.size[0] and (likes := _LIKES.search(line.text.replace(" ", ""))):
                row.likes = round(float(likes.group(1)) * _TIMES[likes.group(2).lower()])
        for line in below:
            if found := re.fullmatch(r"[Vv](\d+\.\d+)", line.text.strip()):
                row.version = found.group(1)
            if "应用中" in line.text or "取消应用" in line.text:
                row.applied = True
            elif "应用攻略" in line.text:
                row.apply = line.box
        rows.append(row)
    return rows


class GuideStore:
    """读过的攻略，按赛季版本存一份；换了版本就作废。"""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        data = read_json(path, {}) if path else {}
        data = data if isinstance(data, dict) else {}
        self.version = str(data.get("version", ""))
        self.guides: list[dict[str, Any]] = [item for item in data.get("guides", []) if isinstance(item, dict)]
        self.order: list[str] = [str(title) for title in data.get("order", [])]  # 列表里从上到下的标题
        self.popular = bool(data.get("popular"))  # 顺序记的是哪个标签：热门还是推荐
        self.listed_at = float(data.get("listed_at") or 0)  # 上次把列表翻一遍的时间

    def open(self, version: str) -> None:
        if version != self.version:
            self.version, self.guides, self.order, self.listed_at = version, [], [], 0.0

    def find(self, title: str) -> dict[str, Any] | None:
        return next((item for item in self.guides if same_title(item["title"], title)), None)

    def save(self, guide: dict[str, Any]) -> None:
        self.guides = [item for item in self.guides if not same_title(item["title"], guide["title"])] + [guide]
        self._write()

    def listed(self, titles: list[str]) -> None:
        self.order, self.listed_at = titles, time.time()
        self._write()

    def outdated(self) -> None:
        self.order, self.listed_at = [], 0.0
        self._write()

    def _write(self) -> None:
        if self._path:
            data = {"version": self.version, "listed_at": self.listed_at, "popular": self.popular, "order": self.order, "guides": self.guides}
            write_json(self._path, data)


def known_share(guide: dict[str, Any]) -> float:
    units = guide["units"]
    return sum(unit["name"] != UNKNOWN_UNIT for unit in units) / len(units) if units else 0.0


@dataclass(slots=True)
class Ranked:
    guide: dict[str, Any]
    score: float
    why: str


def rank_guides(
    profile: ChessProfile, state: GameState, guides: list[dict[str, Any]], tasks: list[LinkTask] | None = None
) -> list[Ranked]:
    """已有角色合不合、多少人用、要花多少钱凑齐，三样加权；要做羁绊任务时，再加上能完成几个。"""

    weights = profile.strategy["guide_choice"]
    owned = {unit.name: unit.info.cost * unit.star for unit in state.units()}

    def price(guide: dict[str, Any]) -> int:
        return sum(unit["cost"] * 3 ** (unit["star"] - 1) for unit in guide["units"]) or 1

    cheapest = min(map(price, guides), default=1)
    result = []
    for guide in guides:
        names = {unit["name"] for unit in guide["units"]}
        used = [name for name in owned if name in names]
        held = sum(owned[name] for name in used) / max(1, sum(owned.values()))
        popular = min(1.0, math.log10(guide["likes"] + 1) / 5)
        ease = cheapest / price(guide)
        score = float(weights["held"]) * held + float(weights["popularity"]) * popular + float(weights["ease"]) * ease
        why = f"已有 {len(used)} 个角色用得上，热度 {guide['likes']}，凑齐约 {price(guide)} 金币"
        if met := guide_tasks(profile, guide, tasks or []):
            score += float(weights["link_task"]) * len(met)
            why += f"，能完成 {len(met)} 个羁绊任务：{'、'.join(map(str, met))}"
        result.append(Ranked(guide, score, why))
    return sorted(result, key=lambda item: -item.score)


@dataclass(slots=True)
class GuideReader:
    """在攻略页里翻、读、应用。半路被打断时，已经看过的角色留着，回来接着读。"""

    session: ChessSession
    store: GuideStore = field(default_factory=GuideStore)
    _cards: dict[tuple[str, str, int], dict[str, Any]] = field(default_factory=dict)
    # 从一头翻到另一头见过的标题；翻过一整遍才有，找别的时先查它
    _swept: list[str] | None = None

    def choose(self, state: GameState) -> tuple[dict[str, Any] | None, str]:
        """选一套并在游戏里应用，返回（阵容，原因）；一套都没读够时返回 None。"""

        profile, settings = self.session.profile, self.session.profile.strategy["guide_choice"]
        goal = bool(self.session.link_tasks)
        if goal:
            self._show_popular()
        rows = parse_rows(self.look())
        season, versions = str(profile.rules.get("season") or ""), Counter(row.version for row in rows if row.version)
        if versions or not self.store.version.startswith(season):  # 这一眼没读到版本号时，存着的先留着
            self.store.open(" ".join([season, *(version for version, _count in versions.most_common(1))]).strip())
        if self.store.popular != goal:  # 两个标签里的攻略和顺序不一样
            self.store.popular = goal
            self.store.outdated()
        applied = next((row for row in rows if row.applied), None)  # 应用中的那套排在最上面
        if applied and (state.plane, state.node) > (1, 2) and self._usable(guide := self._read(applied)):
            return guide, "游戏里已经应用了这套，中途不换"
        good = [guide for guide in self.store.guides if self._usable(guide)]
        if len(good) < int(settings["read_limit"]) or time.time() - self.store.listed_at > float(settings["list_days"]) * 86400:
            good, rows = [], self._all_rows()
            self.store.listed([row.title for row in rows])
        else:  # 都读过了，不用再翻一遍
            rows = []
            good += self._read_for_tasks(good)
        limit, popular = int(settings["read_limit"]), sorted(rows, key=lambda row: (-self._worth(row.title), -row.likes))
        for start in (0, limit):  # 热门的一批都没读够，再看下一批
            batch = popular[start : start + limit]
            # 列表刚翻到底，从下往上读，不来回翻
            good += [guide for row in reversed(rows) if row in batch and self._usable(guide := self._read(row))]
            if good:
                break
        ranked = rank_guides(profile, state, good, self.session.link_tasks)
        for item in ranked:
            log_service.info("SCRIPT", f"♟️ 攻略「{item.guide['title']}」{item.score:.2f} 分：{item.why}")
        for item in ranked:
            if self.apply(item.guide["title"]):
                return item.guide, item.why
            if goal:  # 应用只是让游戏标出要买谁；为了做任务挑的，找不到按钮也照着凑
                return item.guide, item.why + "；游戏里没应用上，只照着凑"
        return None, ""

    def _show_popular(self) -> None:
        """切到「热门攻略」：推荐列表随局面变，能做任务的那几套常常不在里面；热门的是固定的一批。"""

        self.look()
        self.session._click_point("guide_popular", "看热门攻略")
        self.session._pause(1.5)

    def _worth(self, title: str) -> int:
        """只看标题，这套能完成几个羁绊任务。"""

        profile = self.session.profile
        return len(tasks_met(profile, title_counts(profile, title), self.session.link_tasks))

    def _read_for_tasks(self, good: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """列表不用重翻时，标题上看能完成任务、但还没读过的也读一下。"""

        fresh = []
        wanted = sorted((title for title in self.store.order if self._worth(title)), key=lambda title: -self._worth(title))
        for title in wanted[: int(self.session.profile.strategy["guide_choice"]["read_limit"])]:
            if any(same_title(guide["title"], title) for guide in good) or (row := self.find(title)) is None:
                continue
            if self._usable(guide := self._read(row)):
                fresh.append(guide)
        return fresh

    def _usable(self, guide: dict[str, Any]) -> bool:
        return known_share(guide) >= float(self.session.profile.strategy["guide_choice"]["min_known"])

    @staticmethod
    def _try(act: Callable[[], None]) -> bool:
        """这里的动作都只是翻看，被用户打断了重做一次就行，不用从头再来。"""

        from gamesight.autochess.session import LookAgain

        try:
            act()
        except LookAgain:
            return False
        return True

    # ---- 列表 ----

    def look(self) -> Look:
        """等攻略列表出现。"""

        from gamesight.autochess.session import LookAgain

        for _ in range(4):
            look = self.session._look()
            if look.screen_id == "guide":
                return look
            self.session._pause(float(self.session.timing["settle_seconds"]))
        raise LookAgain("攻略列表没有出现")

    def _flip(self, look: Look, *, down: bool = True) -> Look:
        width, height = look.size
        low, high = (round(width * 0.51), round(height * 0.78)), (round(width * 0.51), round(height * 0.28))
        start, end = (low, high) if down else (high, low)
        for _ in range(3):  # 被用户打断就再翻一次，翻多翻少都不要紧
            if self._try(lambda: self.session.device.drag(start, end, "翻攻略列表")):
                break
        self.session._pause(1.0)
        return self.look()

    def _all_rows(self) -> list[GuideRow]:
        rows: list[GuideRow] = []
        look = self.look()
        for _ in range(int(self.session.profile.strategy["guide_choice"]["pages"])):
            fresh = [row for row in parse_rows(look) if not any(same_title(row.title, old.title) for old in rows)]
            if not fresh:
                break
            rows += fresh
            look = self._flip(look)
        return rows

    def find(self, title: str) -> GuideRow | None:
        """翻到这一条：记得前后顺序就朝那边翻；不记得就先往下找到底，再往上找到头。

        推荐列表随局面变，记的顺序可能过时：照着翻到头还没有，就不再信它，翻完另一头为止。
        """

        if self._swept is not None and not any(same_title(title, name) for name in self._swept):
            return None

        def place(name: str) -> int | None:
            return next((index for index, old in enumerate(self.store.order) if same_title(old, name)), None)

        look, goal, down = self.look(), place(title), True
        before: list[str] = []
        passed: list[str] = []
        turned = 0
        for _ in range(3 * int(self.session.profile.strategy["guide_choice"]["pages"])):
            rows = parse_rows(look)
            if row := next((row for row in rows if same_title(row.title, title)), None):
                return row
            seen = [spot for row in rows if (spot := place(row.title)) is not None]
            shown = [clean_name(row.title) for row in rows]
            passed += [row.title for row in rows]
            if goal is not None:  # 一个都不记得，说明翻到了记过的后面
                down = bool(seen) and goal > max(seen)
            if shown == before:  # 到头了
                if turned:
                    self._swept = passed
                    if self.store.order:
                        log_service.info("SCRIPT", "♟️ 推荐列表变过了，记的顺序作废，下一局重新看一遍")
                        self.store.outdated()
                    return None
                down, turned, goal = not down, 1, None
            before = shown
            look = self._flip(look, down=down)
        return None

    def apply(self, title: str) -> bool:
        for _ in range(3):
            row = self.find(title)
            if row is None:
                return False
            if row.applied:
                return True
            if row.apply is None:  # 按钮在屏幕外，往下翻一点
                self._flip(self.look())
                continue
            box = row.apply
            self.session.device.click(box.x + box.width // 2, box.y + box.height // 2, f"应用攻略「{title}」")
            if self._applied(title):
                return True
        return False

    def _applied(self, title: str) -> bool:
        """点完「应用攻略」：弹一句「已应用当前攻略」，这一条随即挪到列表最上面。

        不能再往下翻着找它来核对：它已经不在原来的地方，翻到底也找不到。
        """

        def row(look: Look) -> GuideRow | None:
            return next((row for row in parse_rows(look) if same_title(row.title, title)), None)

        def done(image: Any) -> bool:
            look = self.session.see.look(image)
            return any("已应用" in line.text for line in look.lines) or bool((found := row(look)) and found.applied)

        if self.session._until(done, 4.0) is not None:
            return True
        return row(self.look()) is None  # 没赶上那句提示：原来的地方已经没有它，就是挪走了

    # ---- 详情 ----

    def _read(self, row: GuideRow) -> dict[str, Any]:
        """一套攻略的阵容；读过的直接用，热度换成最新的。"""

        if (known := self.store.find(row.title)) is not None and self._usable(known):
            known["likes"] = row.likes or known["likes"]
            return known
        guide = {"title": row.title, "pace": row.pace, "roll_level": row.roll_level, "likes": row.likes, "units": []}
        found = self.find(row.title)
        if found is None:
            return guide
        session = self.session
        began = time.monotonic()
        title = (found.box.x + found.box.width // 2, found.box.y + found.box.height // 2)
        page = None
        for _ in range(3):
            if self._try(lambda: session.device.click(*title, f"看攻略「{row.title}」")):
                page = session._until(lambda image: session.see.look(image).screen_id == "guide_detail")
            if page is not None:
                break
        if page is None:
            return guide
        session._pause(0.5)
        page = session.device.frame()
        for area in ("front", "back"):
            group = f"guide_{area}"
            for index in range(session.see.slot_count(group)):
                if not session.see.occupied(page, group, index):
                    continue
                key = (clean_name(row.title), area, index)
                if key not in self._cards:
                    names = {unit["name"] for unit in guide["units"]}
                    self._cards[key] = self._read_card(group, index, page, names)
                guide["units"].append({**self._cards[key], "area": area})
        if guide["units"] and not any(unit["carry"] for unit in guide["units"]):  # 没看到主力标记，看标题里点了谁的名
            for unit in guide["units"]:
                unit["carry"] = unit["name"] != UNKNOWN_UNIT and clean_name(unit["name"]) in clean_name(row.title)
        known = sum(unit["name"] != UNKNOWN_UNIT for unit in guide["units"])
        listed = "、".join(f"{unit['name']}{unit['star']}星{'(主C)' if unit['carry'] else ''}" for unit in guide["units"])
        log_service.info(
            "SCRIPT",
            f"♟️ 读完攻略「{row.title}」：认出 {known}/{len(guide['units'])} 个，用时 {time.monotonic() - began:.0f} 秒。{listed}",
        )
        if guide["units"]:
            self.store.save(guide)
        for _ in range(3):
            self._try(lambda: session._click_point("guide_back", "回到攻略列表"))
            if session._until(lambda image: session.see.look(image).screen_id == "guide") is not None:
                break
        return guide

    def _read_card(self, group: str, index: int, page: Any, taken: set[str]) -> dict[str, Any]:
        """点开头像认卡片；名字对不上数据、或和前面的重复（可能是上一张没关掉）都算没认出来。"""

        session = self.session
        see = session.see
        unit = {"name": UNKNOWN_UNIT, "cost": 0, "star": 2, "carry": see.carry_mark(page, group, index), "score": 0.0, "seen": ""}
        height, width = page.shape[:2]
        for _ in range(5):
            if not self._try(lambda: session.device.click(*see.slot_center(group, index, (width, height)), "看看这个角色是谁")):
                continue
            cards: list[Any] = []

            def opened(image: Any, cards: list[Any] = cards) -> bool:
                """卡片展开时字还没出全：认不出角色就多看两眼。"""

                if (found := see.read_card(image)) is not None:
                    cards.append(found)
                return bool(cards) and (cards[-1].info is not None or len(cards) >= 3)

            session._until(opened, 3.0)
            if not cards:
                continue
            card = cards[-1]
            for _ in range(3):
                self._try(lambda: session._click_point("guide_blank", "关掉角色卡片"))
                if session._until(lambda image: see.read_card(image) is None, 2.0) is not None:
                    break
            unit["seen"] = card.text
            if card.info is None or card.info.name in taken:
                continue
            unit |= {"name": card.info.name, "cost": card.info.cost, "score": round(card.score, 2)}
            unit["star"] = card.star or 2
            break
        return unit
