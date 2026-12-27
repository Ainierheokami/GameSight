"""把整局打完：认画面 → 读状态 → 决策 → 动手 → 核对结果。

每次都从当前画面重新认起，不依赖上次停在哪里，所以中断后再启动就能接着打。
认不出、读不清、动作没效果、同一画面反复处理都会停下求助，不盲点。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
import difflib
import math
import re
import time
from typing import Any, Protocol

import numpy as np

from gamesight.autochess.choices import aura_conditions, fits_aura, hp_loss, is_deadly, pick_encounter, score_options, unit_facts, unsure_why
from gamesight.autochess.engine import Planner
from gamesight.autochess.guides import UNKNOWN_UNIT, GuideReader, GuideStore
from gamesight.autochess.memory import MatchMemory, load_effects, save_effects
from gamesight.autochess.models import Action, GameState, Slot, Unit, UnitInfo, merge_units
from gamesight.autochess.links import LinkStore, LinkTask, bond_counts, parse_links, read_total, tasks_met
from gamesight.autochess.perception import Look, Perception, Uncalibrated
from gamesight.autochess.profile import ChessProfile, clean_name
from gamesight.core.logging_service import log_service
from gamesight.core.contracts import Rect
from gamesight.core.recovery import GameInterrupted
from gamesight.vision.ocr import find_in_lines, normalize_text, parse_region

# 没有这些就没法打，启动时先查
ESSENTIAL = {
    "screens": ("prep", "shop", "battle"),
    "regions": (
        "stage", "hp", "gold", "level", "team",
        "detail_name", "detail_cost", "detail_position", "detail_bonds", "detail_sell",
    ),
    "slots": ("shop", "bench", "front", "back"),
    "buttons": ("fight", "open_shop", "close_shop", "refresh", "buy_exp", "sell"),
    "points": ("board_blank",),
}  # fmt: skip
_CHOICES = {"armory", "recruit", "hack", "chimera", "environment", "strategy", "supply", "protagonist", "escapade", "tea", "tea_talk", "affix", "module", "bond_join", "luck_token"}
_TAKEN = {"armory", "recruit", "luck_token"}  # 点一下就拿走，不用确认
_BLANK_TEXT = "点击空白处|点击任意位置"
_MAX_VISITS = 4
_LOW_HP = 30  # 生命低到这样、或比上次少了这么多，就多读几遍核对
_BIG_LOSS = 15
_MAX_FAILURES = 4
_MAX_RELOOKS = 12
_MAX_ORBS = 14
_EQUIP_TRIES = 3  # 一件装备换过几个人都穿不上，就换下一件
_UNFIT_TIMES = 2  # 同一件给同一个人白拖过几次，这一局就不再试
_MAX_EQUIP_MISSES = 6  # 一个备战阶段里最多白拖几次
_MAX_GUIDE_TRIES = 6  # 读攻略要点几十下，用户一动键鼠就得重来，多给几次
_MAX_UNANSWERED = 2  # 连着这么多次没人回答，这次运行就不再问
_MAX_DIFFICULTY_STEPS = 60
_MAX_WAIT_SECONDS = 300  # 载入这类要等的画面最多等多久
_HOME = {"armory", "luck_token", "recruit", "hack", "chimera", "prep", "shop", "detail", "guide", "guide_detail", "partners", "shop_odds", "equip_track", "bond_shop", "bond_shop_card", "bond_tip", "market"}
_STANDING = {"rank": "职级", "promotion_level": "晋升等级", "promotion": "周额外晋升点"}
_OUTSIDE = {"lobby", "modes", "difficulty"}
_NOT_A_SIGN = {"links", "rank_up", "result", "result_sum", "reward", "loading", "network", "season", "mode_rules", "leave", *_OUTSIDE}  # 看到这些不能说明在打一局
_MAX_LINK_TRIES = 3  # 羁绊任务页被打断后最多重读几次
_MAX_LINK_PAGES = 6
_LINK_REWARD = 20  # 每个任务给的星琼，和页面上的总数对账用
_MAX_BREAKS = 3  # 一局里最多接回几次
_LEFT_LOOKS = 3  # 连着几眼都在局外才算断开
_AREA_NAMES = {"front": "前台", "back": "后台", "bench": "备战席"}


class ChessStuck(RuntimeError):
    """打不下去了。expected：求助也没用（还没校准、停在花钱的画面）；limit：到了用户设的上限，不算失败。"""

    def __init__(self, reason: str, *, expected: bool = False, aborted: bool = False, limit: bool = False) -> None:
        super().__init__(reason)
        self.expected = expected
        self.aborted = aborted
        self.limit = limit


class Stopped(Exception):
    """用户停止了运行。"""


class LookAgain(Exception):
    """用户动了键鼠，或动手前画面已经变了：这一步不算做过，重新看画面再决定。"""


class Device(Protocol):
    def frame(self) -> np.ndarray: ...
    def click(self, x: int, y: int, reason: str) -> None: ...
    def drag(self, start: tuple[int, int], end: tuple[int, int], reason: str) -> None: ...
    def key(self, name: str, reason: str) -> None: ...
    def steps(self, steps: Iterable[str]) -> None: ...
    def ask(self, reason: str) -> str: ...
    def ask_choice(self, reason: str, options: list[str], seconds: float) -> tuple[str, int, str, str]: ...
    def metric(self, key: str, label: str, value: Any, unit: str = "") -> None: ...
    def wait(self, seconds: float) -> bool: ...
    def clock(self) -> float: ...
    def forbidden(self, look: Look) -> str: ...
    def outside(self, look: Look) -> str: ...  # 在标题是 title，在大世界是 left，看不出来是空


@dataclass(slots=True)
class Options:
    runs: int = 1
    max_rounds: int = 0
    max_minutes: float = 0.0
    difficulty: int = 0  # 敌人难度最高多少；0 表示打已解锁的最高难度
    mode: str = ""  # ui.json 的 modes 里的一种；空就用它的 default_mode
    choices: str = "hybrid"  # hybrid 本地拿不准才问；auto 只用本地规则；agent 每次都问
    ask_seconds: float = 240.0  # 请人选时最多等多久；本地模型和游戏抢显卡，一轮就要一两分钟
    goal: str = ""  # links：挑能完成没做过的「羁绊链路」任务的阵容；空或 rank 只管打赢
    unfinished: str = "continue"  # 没打完的是另一种模式：continue 不影响职级的先打完它，stop 一律停下问人
    skip_if_full: bool | None = None  # None：只管不影响职级的模式，影响职级的积分满了也接着打


@dataclass(slots=True)
class Summary:
    games: int = 0
    wins: int = 0
    losses: int = 0
    fights: int = 0
    reached: tuple[int, int] = (0, 0)
    hp: int | None = None
    points: int | None = None
    note: str = ""


@dataclass(slots=True)
class _Known:
    signature: np.ndarray
    unit: Unit
    stars: int | None = None  # 升星后头像几乎不变，只有下面的星星多一颗


@dataclass(slots=True)
class _Watch:
    """一场战斗的计时。"""

    began: float
    changed_at: float
    last: str = ""
    nudged: bool = False


def _inside(box: Rect, area: Rect | None) -> bool:
    if area is None:
        return True
    x, y = box.x + box.width / 2, box.y + box.height / 2
    return area.x <= x < area.x + area.width and area.y <= y < area.y + area.height


def _new_text(look: Look, before: set[str], name: str) -> str:
    """点开后才出现的文字，按行接起来；太短的多半是图标，不算；和说明同一行的数字是效果的数值，要留着。"""

    fresh = [line for line in look.lines if clean_name(line.text) not in before and clean_name(line.text) != clean_name(name)]
    words = [line for line in fresh if re.search(r"[\u4e00-\u9fff]{2}", line.text) and not re.search("空白|确认选择", line.text)]
    rows = [line.box.y + line.box.height / 2 for line in words]
    fresh = words + [
        line
        for line in fresh
        if re.fullmatch(r"\s*[+-]?\d+(\.\d+)?\s*%?\s*", line.text)
        and any(abs(line.box.y + line.box.height / 2 - row) < line.box.height * 0.6 for row in rows)
    ]
    text = " ".join(line.text.strip() for line in sorted(fresh, key=lambda item: (item.box.y // 12, item.box.x)))
    return text[:240] if len(re.findall(r"[\u4e00-\u9fff]", text)) >= 6 else ""


def _remembered(info: UnitInfo | None, item: dict[str, Any]) -> UnitInfo | None:
    """存着的那个角色：站位和是不是试用，按当时从画面上读到的来。"""

    return info and replace(info, trial=bool(item["trial"]), position=item.get("position") or info.position)


class ChessSession:
    def __init__(
        self,
        profile: ChessProfile,
        device: Device,
        perception: Perception,
        options: Options,
        guides: GuideStore | None = None,
        memory: MatchMemory | None = None,
        links: LinkStore | None = None,
    ) -> None:
        self.profile = profile
        self.device = device
        self.see = perception
        self.options = options
        self.planner = Planner(profile)
        self.mode = options.mode or str(profile.ui["default_mode"])
        if self.mode not in profile.ui["modes"]:
            known = "、".join(f"{key}（{item['name']}）" for key, item in profile.ui["modes"].items())
            raise ValueError(f"没有「{self.mode}」这种模式，可选：{known}")
        self._mode_seen = self._left_to_check = False
        self._standing: dict[str, list[str]] = {}
        self.summary = Summary()
        self.timing = profile.ui["timing"]
        self.started = device.clock()
        self.memory = memory or MatchMemory(season=str(profile.rules.get("season") or ""))
        self._attached = self._leaving = False
        self._touched = True  # 这一局里做过事；一上来就停在上一局的结算上时不算
        self._detour = ""  # 先把没打完的另一种模式打完时，记着本来要打的
        self._extra = self._outside = 0
        self._carried = 0  # 这一局在接回之前已经打了几场
        self._own_match = False  # 存着的这一局就是这次运行里打的
        self._counted_at = self.started
        if self.memory.interrupted:  # 上次是断线停的，接着算
            tally = self.memory.tally
            self.summary.games, self.summary.wins = tally.get("games", 0), tally.get("wins", 0)
            self.summary.losses, self._extra = tally.get("losses", 0), tally.get("extra", 0)
            self.started -= tally.get("seconds", 0)
        else:
            self.memory.breaks = []
        self.memory.interrupted = False
        # 已经点开看过的格子；缩略图没变就不用再点一次
        self._board: dict[Slot, _Known] = {}
        # 备战做到一半被打断时的局面：回来对得上就接着做，不用收起商店从头读一遍
        self._halfway: GameState | None = None
        self._protagonist = ""  # 刚放上去当主角的人
        self._rerolls = 0  # 这一次选择里花钱换过几张
        self._no_reroll = False  # 点了「刷新」却没变，这一次就不再换
        self._partial = False  # 场上的人是选主角途中临时看的：星数可能不准，没看备战席
        self._stage: tuple[int, int] | None = None
        self._no_sell = False  # 见过没有出售按钮的角色详情
        self._locked: tuple[int, int] | None = None  # 这一关已经点过出战，回来后不能再买卖、换人
        self._last_hp: int | None = None
        self._hp: int | None = None  # 刚读到的生命；一出战就作废
        self._promoted = ""
        self._gift_for = ""  # 好运令牌用在了谁身上，几选一时写进材料
        self._tools: list[tuple[np.ndarray, str]] = []  # 见过的道具图标和名字
        self._unfit: list[tuple[np.ndarray, Counter[str]]] = []  # 装备图标，和谁试过几次都穿不上
        self._stubborn: list[np.ndarray] = []  # 换装备的道具对它没用的装备图标
        # 装备效果：点「查看详情」读来的，存在对局存档旁边，下次遇到同一件不用再点
        self._effects_path = self.memory.path.with_name("items.json") if self.memory.path else None
        self._effects = load_effects(self._effects_path, self.memory.season)
        self._item_open = False  # 详情还开着（读到一半被打断）
        self._unread: Counter[str] = Counter()  # 点过但没读出来的，别反复点
        self._won: bool | None = None  # 上一场结算页写的输赢；没看到是 None
        self._just_fought = False  # 打完了、还没回到备战：节点和金币还是打之前的
        self._lost = False
        self._watch: _Watch | None = None
        self._visits: Counter[str] = Counter()
        self._last_screen = ""
        self._failures = 0
        self._relooks = 0
        self._asked_choice = ""
        self._answer: tuple[str, int, str, str] = ("unavailable", 0, "", "")
        self._unanswered = self._choices_made = self._guide_tries = 0
        self._last_choice: tuple[Any, ...] = ()
        self._seen: GameState | None = None  # 最近一次读到的棋盘，几选一时拿来参考
        self.links = links or LinkStore(season=str(profile.rules.get("season") or ""))
        self._link_tries = 0
        self._links_from = ""  # 这次运行开始时做完了几个
        self._link_hopes: list[LinkTask] = []  # 最后一战的阵容能完成的
        self._guides = GuideReader(self, guides or GuideStore())
        self._guide_checked = self._equip_failed = False
        self._equip_misses = 0
        self._chose_difficulty = False
        self._fresh_node = True

    @property
    def link_tasks(self) -> list[LinkTask]:
        """这次要顾着的羁绊任务；没选这个目标就是空的。"""

        return self.links.open(ranked=bool(self._mode_entry().get("ranked"))) if self.options.goal == "links" else []

    # ---- 入口 ----

    def missing_calibration(self) -> list[str]:
        """启动前要先校准好的项；试运行时靠文字的画面和按钮可以先不校准。"""

        missing = []
        ready = {str(item["id"]): bool(item.get("calibrated")) for item in self.profile.ui["screens"]}
        for group, names in ESSENTIAL.items():
            if self.see.trial and group in {"screens", "buttons"}:
                continue
            for name in names:
                done = ready.get(name) if group == "screens" else self.profile.ui[group][name].get("calibrated")
                if not done:
                    missing.append(f"{group}.{name}")
        return missing

    def run(self) -> Summary:
        if missing := self.missing_calibration():
            raise ChessStuck(
                f"这些界面项还没在真机上校准，没有开始：{'、'.join(missing)}。先抓图用校准工具核对", expected=True
            )
        try:
            while self.summary.games < max(1, self.options.runs) + self._extra:
                if not self._play_one():
                    break
                if self._detour:
                    self.mode, self._detour = self._detour, ""
                    self._extra += 1
                    self._mode_seen = self._left_to_check = False
            self._recheck_links()
        finally:
            self._report()
            self._remember()
        return self.summary

    def leave(self) -> bool:
        """保留进度退到选模式的页面。战斗等它打完，停在几选一就停下说明；绝不结算、不放弃。"""

        self._leaving = True
        try:
            return not self._play_one()
        finally:
            self._remember()

    # ---- 断开后接回 ----

    def _remember(self) -> None:
        memory, done = self.memory, self.summary
        if self._attached and self._stage:
            memory.mode, memory.stage = self.mode, max(self._stage, memory.stage or self._stage)
            memory.board = [
                {
                    "area": slot.area, "index": slot.index, "name": item.unit.name, "star": item.unit.star, "items": item.unit.items,
                    "trial": item.unit.info.trial, "position": item.unit.info.position, "stars": item.stars, "signature": item.signature.round().astype(int).tolist(),
                }
                for slot, item in self._board.items()
            ]  # fmt: skip
        elapsed = round(self.device.clock() - self.started)
        memory.tally = {"games": done.games, "wins": done.wins, "losses": done.losses, "extra": self._extra, "seconds": elapsed}
        now = self.device.clock()
        memory.minutes += (now - self._counted_at) / 60 if self._attached else 0.0
        self._counted_at = now
        memory.save()

    def _attach(self, stage: tuple[int, int]) -> None:
        """第一次读到打到哪：和存着的是同一局就接着用，不是就作废。"""

        memory, self._attached = self.memory, True
        if not memory.fits(self.mode, stage):
            memory.forget_match()
            memory.choices, self._own_match = self._choices_made, True
            return
        memory.resumes += 1
        if not self._own_match:
            self._carried, self._own_match = memory.fights, True
            self._choices_made += memory.choices
        for item in memory.board:
            info = _remembered(self.profile.units.get(item["name"]), item)
            if info is not None and info.position:  # 不知道该站哪的不接着用，会重新点开看：站错了地方技能不生效
                unit = Unit(info, int(item["star"]), int(item["items"]))
                shot = np.array(item["signature"], dtype=np.float32)
                self._board.setdefault(Slot(item["area"], int(item["index"])), _Known(shot, unit, item["stars"]))
        if memory.guide and not self._guide_checked:
            self.planner.adopt(memory.guide)
            self._guide_checked = True
        note = f"，照着「{memory.guide['title']}」" if memory.guide else ""
        log_service.info("SCRIPT", f"♟️ 接回 {memory.stage[0]}-{memory.stage[1]} 的那一局{note}，第 {memory.resumes} 次接回")

    def _broke(self, where: str) -> None:
        """对局中途出来了：记下断在哪。反复断在同一个节点，或断得太多，就停下。"""

        breaks = self.memory.breaks
        if self._stage is None:
            return
        breaks.append(self._stage)
        node = f"{self._stage[0]}-{self._stage[1]}"
        log_service.warn("SCRIPT", f"♟️ 打到 {node} 时对局断了，现在在{where}，第 {len(breaks)} 次")
        if len(breaks) >= 2 and breaks[-1] == breaks[-2]:
            raise ChessStuck(f"连续两次断在 {node}，没有再接", expected=True)
        if len(breaks) > _MAX_BREAKS:
            raise ChessStuck(f"这一局已经断了 {len(breaks)} 次，没有再接", expected=True)

    def _check_outside(self, look: Look) -> None:
        """认不出的画面如果是标题或大世界，就是对局断了：交给上层重新登录、进来。"""

        kind = self.device.outside(look)
        self._outside = self._outside + 1 if kind else 0
        if self._outside < _LEFT_LOOKS:
            return
        self._outside = 0
        where = "标题界面" if kind == "title" else "对局外面"
        self._broke(where)
        self.memory.interrupted = True
        raise GameInterrupted(f"对局中断：现在在{where}", kind=kind)

    def _report(self) -> None:
        done, metric = self.summary, self.device.metric
        metric("chess_mode", "模式", self._mode_entry()["name"] + ("" if self._mode_seen else "（从对局中途接着打，没有核对）"))
        for key, label in _STANDING.items():
            if texts := self._standing.get(key):
                metric(f"chess_{key}", label, texts[0] if texts[0] == texts[-1] else f"{texts[0]} → {texts[-1]}")
        metric("chess_games", "打完的对局", done.games, "局")
        if done.wins + done.losses:
            metric("chess_wins", "通关", done.wins, "局")
            metric("chess_losses", "没通关", done.losses, "局")
        if fights := done.fights + self._carried:
            metric("chess_fights", "出战次数", fights, "次")
        self._report_match()
        if done.reached != (0, 0):
            metric("chess_reached", "最远到达", f"{done.reached[0]}-{done.reached[1]}")
        if done.hp is not None:
            metric("chess_hp", "最后看到的小队生命", done.hp)
        if done.points is not None:
            metric("chess_points", "本周期积分", done.points)
        minutes = (self.device.clock() - self.started) / 60
        metric("chess_minutes", "自走棋用时", round(minutes, 1), "分钟")

    def _report_match(self) -> None:
        if self.memory.resumes:
            whole = self.memory.minutes + (self.device.clock() - self._counted_at) / 60
            self.device.metric("chess_resumes", "接回次数", self.memory.resumes, "次")
            self.device.metric("chess_match_minutes", "这一局总用时（含接回前）", round(whole, 1), "分钟")

    # ---- 主循环 ----

    def _pause(self, seconds: float) -> None:
        if not self.device.wait(seconds):
            raise Stopped
        minutes = self.options.max_minutes
        if minutes and (self.device.clock() - self.started) / 60 >= minutes:
            raise ChessStuck(f"到了这次设的时间上限 {minutes:g} 分钟，对局留在当前画面，再启动会接着打", limit=True)

    def _look(self) -> Look:
        look = self.see.look(self.device.frame())
        if name := self.device.forbidden(look):
            raise ChessStuck(f"停在不能自动操作的「{name}」界面", expected=True)
        return look

    def _help(self, reason: str) -> None:
        """求助。处理好了就当什么都不知道，重新看画面。"""

        log_service.warn("SCRIPT", f"♟️ {reason}")
        answer = self.device.ask(reason)
        if answer == "stopped":
            raise Stopped
        if answer not in {"retry", "continue"}:
            raise ChessStuck(reason, aborted=answer == "abort")
        self._board.clear()
        self._visits.clear()
        self._failures = self._relooks = 0

    def _play_one(self) -> bool:
        """打完一局返回 True；不用打（奖励已满）返回 False。"""

        unknown_since: float | None = None
        came_from, waiting = "", 0.0
        self._stage, self._last_hp, self._hp, self._lost, self._won = None, None, None, False, None
        self._attached = self._touched = False
        self._outside, self._counted_at = 0, self.device.clock()
        self._chose_difficulty = self._guide_checked = False
        self._guide_tries, self._seen = 0, None
        self.planner.followed = None
        self._board.clear()
        self._halfway = None
        self._unfit.clear()
        self._stubborn.clear()
        while True:
            self._pause(0.0)
            look = self._look()
            screen, rule = look.screen_id, look.screen
            if screen != self._last_screen:
                log_service.info("SCRIPT", f"♟️ 现在是：{rule.name if rule else '不认识的画面'}", {"seen_text": look.seen[:40]})
                self._visits.clear()
                self._last_screen = screen
                if screen not in {"", "aura_swap", "protagonist"}:  # 换个人给光环时不用再问一遍
                    self._asked_choice = ""
            if self._item_open:  # 看装备详情时被打断，先关掉它
                self._close_item()
                continue
            if rule is None:
                self._check_outside(look)
                now = self.device.clock()
                unknown_since = now if unknown_since is None else unknown_since
                # 战斗里放大招、进出场时会有一阵认不出来
                patience = float(self.timing["screen_timeout_seconds"]) * (2 if came_from == "battle" else 1)
                if now - unknown_since >= patience:
                    self._help(f"停在不认识的画面，等了 {patience:.0f} 秒没有变化。看到的文字：{'、'.join(look.seen[:12]) or '无'}")
                    unknown_since = None
                self._pause(1.5)
                continue
            unknown_since, came_from, self._outside = None, screen, 0
            if screen not in {"prep", "shop", "detail"}:
                self._halfway = None
            self._touched = self._touched or screen not in _NOT_A_SIGN
            if screen in _OUTSIDE and self._attached:
                self._broke(f"「{rule.name}」")
                self._attached, self._stage, self._seen, self._last_hp, self._hp = False, None, None, None, None
                self._board.clear()
            if screen != "battle":
                self._watch = None
            if rule.kind == "wait" and screen != "battle":
                waiting = waiting or self.device.clock()
                if self.device.clock() - waiting >= _MAX_WAIT_SECONDS:
                    waiting = 0.0
                    self._help(f"「{rule.name}」过了 {_MAX_WAIT_SECONDS // 60} 分钟还没过去")
                    continue
            else:
                waiting = 0.0
            self._fresh_node = self._fresh_node or screen not in _HOME
            if rule.kind == "stop":
                raise ChessStuck(f"停在「{rule.name}」：{rule.reason or '需要人来处理'}", expected=True)
            try:
                if rule.kind != "wait":
                    self._visits[screen] += 1
                    if self._visits[screen] > _MAX_VISITS:
                        self._help(f"在「{rule.name}」反复处理了 {_MAX_VISITS} 次都没有离开")
                        continue
                    if not self.see.screen_ready(screen):
                        raise Uncalibrated(f"画面「{rule.name}」还没在真机上校准")
                finished = self._handle(screen, look)
            except LookAgain as reason:
                self._visits[screen] -= 1
                self._relooks += 1
                log_service.debug("SCRIPT", f"♟️ 重新看画面：{reason}")
                if self._relooks > _MAX_RELOOKS:
                    self._help("一直被打断或画面一直在变，没法接着操作")
                self._pause(0.5)
                continue
            except (Uncalibrated, ValueError) as error:
                self._halfway = None
                self._help(str(error))
                continue
            if finished is not None:
                return finished

    def _handle(self, screen: str, look: Look) -> bool | None:
        rule = look.screen
        assert rule is not None
        if self._leaving and screen in _OUTSIDE:
            return False
        if self._leaving and screen == "protagonist":
            if not self._press("back_to_prep", look, "先回到备战"):
                raise ValueError("没找到「返回备战界面」")
            return None
        if self._leaving and (screen in _CHOICES or screen in {"encounter", "partners"}):
            raise ChessStuck(f"停在「{rule.name}」，选了改不回来，没有替你选；选完再退出", expected=True)
        if self._leaving and screen in {"prep", "shop", "prep_aura"}:
            if screen == "shop":
                self._toggle_shop(look, want_open=False)
            self._click_point("exit", "先存进度退出去")
            return None
        if screen == "battle":
            self._battle()
        elif rule.kind == "wait":
            self._pause(1.5)
        elif screen == "leave":
            if not self._press("leave_for_now", look, "暂时离开，回去看是哪种模式"):
                raise ValueError("没找到「暂时离开」")
        elif screen in {"prep", "shop", "prep_aura"} and self._leave_to_check():
            self._left_to_check = True
            self._click_point("exit", "不知道这局是哪种模式，先退到选模式的页面看看")
        elif screen == "aura_swap":
            self._swap_aura(look)
        elif screen == "bond_tip":
            self._click_point("tip_blank", "关掉羁绊说明")
        elif screen == "bond_shop_card":
            self._click_point("bond_shop_blank", "关掉商店里的角色卡片")
        elif screen == "unit_card":
            self._click_point("board_blank", "关掉角色卡片")
        elif screen == "prep_aura":
            if self._seen is None:
                self._survey_fielded(look.frame)
                look = self._look()
            if not self._press("protagonist", look, "回去选主角"):
                raise ValueError("没找到「选择主角」")
        elif screen in {"prep", "shop"}:
            self._prepare(look)
        elif screen == "encounter" or screen in _CHOICES:
            self._choose(screen, look)
        elif screen == "partners":
            self._pick_partners(look)
        elif screen == "bond_shop":
            self._bond_shop(look)
        elif screen == "market":
            self._market(look)
        elif screen in {"guide", "guide_detail"}:
            self._pause(float(self.timing["settle_seconds"]))  # 上一下返回可能刚点过：退出去以后，同一个位置是别的按钮
            if self._look().screen_id == screen:
                self._click_point("guide_back", "离开攻略")
        elif screen == "boss_preview":
            if not self._press("next", look, "看完首领，下一步"):
                raise ValueError("首领预览里没找到「下一步」")
        elif screen == "battle_end":
            self._note_result(look)
            if not self._press("next_fight", look, "这一战结束，继续"):
                raise ValueError("战斗结束页里没找到继续的按钮")
        elif screen == "detail":
            self._close_detail()
        elif screen == "rank_up":
            names = [line.text for line in look.lines if not re.search(r"职级提升|下一步|UID", line.text)]
            if names and self._promoted != names[0]:
                self._promoted = names[0]
                log_service.info("SCRIPT", f"♟️ 职级提升：{names[0]}")
                self.device.metric("chess_promoted", "职级提升到", names[0])
            if not self._press("rank_up_next", look, "看完职级提升，下一步"):
                raise ValueError("职级提升里没找到「下一步」")
        elif screen in {"result", "result_sum"}:
            self._finish_game(look)
            return True
        elif screen == "lobby":
            if self._lobby(look):
                return False
        elif screen == "modes":
            if self._pick_mode(look):
                return True
        elif screen == "difficulty":
            self._start_game(look)
        elif rule.leave:
            self.device.steps(rule.leave)
        else:
            self._press_blank(look)
        self._pause(float(self.timing["settle_seconds"]))
        return None

    def _leave_to_check(self) -> bool:
        """从对局中途开始时看不出是哪种模式；进度会存着，出去看一眼再接着打。只出去一次。"""

        known = self.see.item("points", "exit").get("calibrated") and self.see.item("buttons", "leave_for_now").get("calibrated")
        return bool(known) and not (self._mode_seen or self._left_to_check)

    # ---- 小动作 ----

    def _until(self, check: Callable[[np.ndarray], Any], timeout: float | None = None) -> np.ndarray | None:
        """等到画面满足条件，返回那一帧；等不到返回 None。"""

        limit = self.device.clock() + float(self.timing["action_timeout_seconds"] if timeout is None else timeout)
        while True:
            self._pause(0.35)
            frame = self.device.frame()
            if check(frame):
                return frame
            if self.device.clock() >= limit:
                return None

    def _until_left(self, screen: str) -> None:
        """确认后窗口淡出要一会儿，没等它关完会再选一遍，把刚选好的点掉。"""

        self._until(lambda image: self.see.look(image).screen_id != screen, 5.0)

    def _press(self, name: str, look: Look, reason: str) -> bool:
        box = self.see.find_button(look, name)
        if box is None:
            return False
        self.device.click(box.x + box.width // 2, box.y + box.height // 2, reason)
        return True

    def _press_soon(self, name: str, reason: str) -> bool:
        """按钮上闪动画时字会认不出来：多看几眼，还没有才算没找到。"""

        for wait in (0.0, 0.5, 0.8, 1.2):
            if wait:
                self._pause(wait)
            if self._press(name, self._look(), reason):
                return True
        return False

    def _press_blank(self, look: Look) -> None:
        hits = find_in_lines(look.lines, _BLANK_TEXT)
        if not hits:
            raise ValueError("没找到「点击空白处继续」这类提示")
        self.device.click(*hits[0].center, "继续")

    def _click_point(self, name: str, reason: str) -> None:
        x, y = (float(value) for value in self.see.require("points", name)["at"].split())
        height, width = self.device.frame().shape[:2]
        self.device.click(round(x * width), round(y * height), reason)

    def _detail_shown(self, frame: np.ndarray) -> bool:
        """费用和站位都有字才算：没开详情时，费用那个位置可能是装备追踪的数量。"""

        frame = self.see.align_detail(frame)
        return self.see.read_region(frame, "detail_cost").value is not None and bool(
            self.see.read_region(frame, "detail_position").text
        )

    def _close_detail(self) -> None:
        """关掉详情并等它真的消失：面板没关时，备战席最后一格正压在它的按钮上。"""

        for _ in range(3):
            self._click_point("board_blank", "关掉角色详情")
            if self._until(lambda image: not self._detail_shown(image), 2.0) is not None:
                return
        raise LookAgain("角色详情没关掉")

    def _slot_point(self, slot: Slot, frame: np.ndarray) -> tuple[int, int]:
        self.see.require("slots", slot.area)
        return self.see.slot_center(slot.area, slot.index, (frame.shape[1], frame.shape[0]), frame)

    def _number(self, name: str, frame: np.ndarray, *, needed: bool = True) -> Any:
        """读一个数；读不清就换一帧再读，几次都不行：必须有的求助，可有可无的返回 None。"""

        if not needed and not self.see.item("regions", name).get("calibrated"):
            return None
        self.see.require("regions", name)
        reading = self.see.read_region(frame, name)
        for _ in range(5):  # 数字变化时有滚动和闪光
            if reading.value is not None or not needed:
                return reading.value
            self._pause(0.5)
            reading = self.see.read_region(self.device.frame(), name)
        if reading.value is None:
            screen = self._look().screen_id
            if screen not in self.see.item("regions", name)["screens"]:
                raise LookAgain("读数时换了画面")  # 选补给、选策略会突然弹出来
            raise ValueError(f"读不清「{name}」，画面上是「{reading.text or '没有文字'}」")
        return reading.value

    def _gold_becomes(self, amount: int) -> np.ndarray | None:
        return self._until(lambda image: self.see.read_region(image, "gold").value == amount)

    # ---- 备战 ----

    def _prepare(self, look: Look) -> None:
        if self._fresh_node:  # 刚进节点时商店、补给会自己弹出来，等它弹完再动手，免得点到别的按钮
            self._pause(float(self.timing["new_node_seconds"]))
            self._fresh_node = False
            look = self._look()
            if look.screen_id not in {"prep", "shop"}:
                raise LookAgain("进节点时弹出了别的画面")
        halfway, self._halfway = self._halfway, None
        if halfway is not None and self._same_state(halfway, look):
            if look.screen_id == "prep":
                self._sync_board(halfway)
            self._act(halfway, look, opened=look.screen_id == "shop")
            return
        if look.screen_id == "shop":
            look = self._toggle_shop(look, want_open=False)
        state = self._read_state(look.frame)
        self.planner.links = self.link_tasks
        if self._stage != (state.plane, state.node):
            self._stage = (state.plane, state.node)
            self.summary.reached = max(self.summary.reached, self._stage)
            # 赢了但打得慢也会扣一点生命，不能只看生命掉没掉
            self._lost = not self._won if self._won is not None else self._last_hp is not None and state.hp < self._last_hp
            self._won = None
            self._last_hp = state.hp
            self._failures = self._relooks = 0
            self._equip_failed, self._equip_misses = False, 0
            self.planner.begin_phase()
            if not self._attached:
                self._attach(self._stage)
            log_service.info(
                "SCRIPT", f"♟️ 备战 {state.plane}-{state.node}：生命 {state.hp}，金币 {state.gold}，等级 {state.level}"
            )
            self._collect_orbs(look.frame)
            self._open_bond_shop(look.frame)
        state.last_fight_lost = self._lost
        self._sync_board(state)
        self._seen, self._partial = state, False
        self._remember()
        if not self._guide_checked:
            self._follow_guide(state)
        self._act(state, look, opened=False)

    def _same_state(self, state: GameState, look: Look) -> bool:
        """打断前后局面是不是一样：钱、等级、连胜这些对得上，就没有哪一步是做了却没记上的。"""

        names = {"gold": state.gold, "level": state.level}
        if look.screen_id == "prep":
            names |= {"stage": (state.plane, state.node), "team": (state.fielded + state.guests, state.capacity + state.guests)}
        return all(self.see.read_region(look.frame, name).value == value for name, value in names.items())

    def _act(self, state: GameState, look: Look, *, opened: bool) -> None:
        """买、升级、摆人，直到出战。被打断时记下做到哪，回来接着做。"""

        if opened:
            state.shop = self._read_shop(look.frame)
            self._note_free_refresh(state, look.frame)
        self._halfway = state
        self._take_actions(state, look, opened)
        self._halfway = None

    def _take_actions(self, state: GameState, look: Look, opened: bool) -> None:
        if self._locked is not None and self._locked == self._stage:
            log_service.info("SCRIPT", "♟️ 阵容已经锁定，直接出战")
            self._fight(state)
            return
        for _ in range(3 * int(self.profile.strategy["max_actions_per_phase"])):
            if not opened and not state.shop:
                look = self._toggle_shop(self._look(), want_open=True)
                state.shop, opened = self._read_shop(look.frame), True
                self._note_free_refresh(state, look.frame)
            action = self.planner.decide(state)
            needs_shop = action.kind in {"buy", "refresh", "buy_exp"}
            if needs_shop != opened:
                look = self._toggle_shop(self._look(), want_open=needs_shop)
                opened = needs_shop
                if opened:
                    state.shop = self._read_shop(look.frame)
                    self._note_free_refresh(state, look.frame)
                else:
                    self._sync_board(state)
                continue  # 真实画面可能和推算的不一样，重新决定
            if action.kind == "fight" and state.free_slot("bench") is not None and self._collect_orbs(self.device.frame()):
                return  # 刚进来时备战席满着、没打开的，腾出位置后再开；开出来的东西要重新看一遍再决定
            log_service.info("SCRIPT", f"♟️ {action.reason or action.kind}")
            if action.kind == "fight":
                self._fight(state)
                return
            if self._execute(action, state):
                self._failures = self._relooks = 0
                self._visits[look.screen_id] = 0
                continue
            self.planner.block(action)
            self._failures += 1
            if self._failures >= _MAX_FAILURES:
                self._help(f"连续 {self._failures} 个动作都没有效果，最后一个是「{action.reason or action.kind}」")
            return  # 从头看一遍画面再决定
        self._help("这个备战阶段做了太多动作还没出战")

    def _follow_guide(self, state: GameState) -> None:
        """从游戏自带的攻略里挑一套应用；攻略读不出来就用数据文件里存的几套，再没有就按手上的角色自己凑。"""

        ready = self.see.item("points", "guide_book").get("calibrated")
        if not ready or self._guide_tries >= _MAX_GUIDE_TRIES:
            self._guide_checked = True
            return
        self._guide_tries += 1
        self._click_point("guide_book", "看攻略")
        self._pause(float(self.timing["settle_seconds"]))
        guide, why = self._guides.choose(state)
        if guide is not None:
            target = self.planner.adopt(guide)
            unknown = sum(unit["name"] == UNKNOWN_UNIT for unit in guide["units"])
            note = f"，{unknown} 个角色没认出来" if unknown else ""
        else:
            target, note = self._stored_guide(state), ""
            why = "攻略读不出来，用存着的这套" if target else ""
        self._guide_checked = True
        self.memory.guide = guide
        text = f"{target.title}（{'、'.join(target.carries) or '主力没认出'} 主C；{why}{note}）" if target else "按手上的角色凑"
        log_service.info("SCRIPT", f"♟️ 阵容：{text}")
        self.device.metric("chess_guide", "照着打的攻略", text)
        raise LookAgain("看完攻略，回到棋盘")

    def _stored_guide(self, state: GameState) -> Any:
        """数据文件里存的阵容，列表里还找得到的才算。"""

        known = [target.title for target in self.planner.targets if self._guides.find(target.title) is not None]
        target = self.planner.closest(state, known)
        if target is not None and self._guides.apply(target.title):
            return self.planner.follow(target.title)
        return None

    def _toggle_shop(self, look: Look, *, want_open: bool) -> Look:
        wanted, words = ("shop", "打开商店") if want_open else ("prep", "收起商店")
        for _ in range(3):
            if look.screen_id == wanted:
                return look
            if look.screen_id == "detail":
                self._close_detail()
            elif not look.screen_id and self._until(lambda image: self.see.look(image).screen_id in {"prep", "shop"}, 3.0) is not None:
                look = self._look()  # 收放到一半的样子认不出来，等它动完
                continue
            elif look.screen_id not in {"prep", "shop"}:
                raise LookAgain("不在备战画面了")
            elif not self._press("open_shop" if want_open else "close_shop", look, words):
                raise ValueError(f"没找到「{words}」的按钮")
            before = look.screen_id
            for _ in range(3):  # 收放有动画；没等它动完就再点，会又切回去
                self._pause(float(self.timing["settle_seconds"]))
                look = self._look()
                if look.screen_id != before:
                    break
        if look.screen_id == wanted:
            return look
        if want_open and self._no_sell and look.screen_id == "prep":
            self._locked = self._stage  # 点过出战后游戏闪退，再进来就是这样
            raise LookAgain("商店打不开、角色也不能卖，这一关的阵容已经锁定")
        raise ValueError(f"没能{words}")

    def _read_state(self, frame: np.ndarray) -> GameState:
        stage, team = self._number("stage", frame), self._number("team", frame)
        if not (isinstance(stage, tuple) and len(stage) == 2 and isinstance(team, tuple) and len(team) == 2):
            raise ValueError(f"节点或上场人数读出来不对：{stage} / {team}")
        hp, gold, level = (self._number(name, frame) for name in ("hp", "gold", "level"))
        hp = self._sure_hp(hp, frame)
        planes, (fielded, capacity) = int(self.profile.rules["match"]["planes"]), team
        spots = self.see.slot_count("front") + self.see.slot_count("back")
        guests = self.see.guests(frame)
        # 上限可能比等级多（财富宝钻一类），但不会比等级少
        if not (1 <= stage[0] <= planes and 1 <= level <= capacity <= level + 4 and fielded <= capacity):
            raise ValueError(f"读到的数不合理：节点 {stage}，等级 {level}，上场 {fielded}/{capacity}")
        state = GameState(plane=stage[0], node=stage[1], hp=hp, gold=gold, level=level, capacity=min(capacity - guests, spots), guests=guests)
        for area in ("front", "back", "bench"):
            setattr(state, area, [None] * self.see.slot_count(area))
        self._read_exp(state, frame)
        state.streak = self._number("streak", frame, needed=False) or 0
        state.free_refresh = self._number("free_refresh", frame, needed=False) or 0
        if self.see.item("regions", "node_kind").get("calibrated"):
            state.last_node_of_plane = str(self.profile.ui["boss_word"]) in self.see.read_region(frame, "node_kind").text
        if self.see.item("slots", "items").get("calibrated") and not self._equip_failed:
            self._read_bag(state, frame)
        if self.see.item("slots", "tools").get("calibrated"):
            state.tools = self._read_tools(frame)
        self.summary.hp = self._hp = hp
        self._just_fought = False
        self.planner.invested = self.memory.invested
        return state

    def _sure_hp(self, hp: int, frame: np.ndarray) -> int:
        """生命一下少了很多，可能是丢了一位（真机：90 读成 6）：换几种读法，多数说了算；一样多时信位数多的。"""

        if hp > _LOW_HP and (self._hp is None or self._hp - hp < _BIG_LOSS):
            return hp
        votes = Counter([hp, *self.see.read_again(frame, "hp")])
        sure = max(votes, key=lambda value: (votes[value], value))
        if sure != hp:
            log_service.info("SCRIPT", f"♟️ 生命先读成 {hp}，核对后是 {sure}（{dict(votes)}）")
        return sure

    def _read_bag(self, state: GameState, frame: np.ndarray) -> None:
        """装备栏有几件：从上往下连着排，遇到空的就到头了；顺便认出谁都试过穿不上的。"""

        count = self.see.slot_count("items")
        state.spare_items = next((i for i in range(count) if not self.see.occupied(frame, "items", i)), count)
        state.no_fit = {}
        for index in range(state.spare_items) if self._unfit else ():
            tried = self._tried(self.see.signature(frame, "items", index))
            if names := frozenset(name for name, times in tried.items() if times >= _UNFIT_TIMES):
                state.no_fit[index] = names

    def _tried(self, mark: np.ndarray) -> Counter[str]:
        return next((names for seen, names in self._unfit if self.see.same_signature(seen, mark, 14.0)), Counter())

    def _count_worn(self, frame: np.ndarray, slot: Slot, unit: Unit) -> Unit:
        """穿了几件以画面为准；两件简易的会合成一件，光靠记会越记越多。"""

        worn = self.see.worn(frame, slot.area, slot.index)
        return unit if worn is None or worn == unit.items else replace(unit, items=worn)

    def _read_tools(self, frame: np.ndarray) -> list[str]:
        """道具只有图标：没见过的点开读名字，记住图标，下次不用再点。读不出来的不用。"""

        names = []
        for index in range(self.see.slot_count("tools")):
            if not self.see.occupied(frame, "tools", index):
                break
            mark = self.see.signature(frame, "tools", index)
            name = next((name for seen, name in self._tools if self.see.same_signature(seen, mark, 14.0)), None)
            if name is None:
                self.device.click(*self.see.slot_center("tools", index, (frame.shape[1], frame.shape[0])), "看看这个道具是什么")
                shown = self._until(lambda image: len(self.see.read_region(image, "tool_name").text) >= 2, 2.0)
                name = clean_name(self.see.read_region(shown, "tool_name").text) if shown is not None else ""
                self._click_point("board_blank", "关掉道具说明")
                self._until(lambda image: not self.see.read_region(image, "tool_name").text, 2.0)
                self._tools.append((mark, name))
                known = name in self.profile.strategy.get("tools", {})
                log_service.info("SCRIPT", f"♟️ 道具：{name or '没读出名字'}{'' if known else '（不会用，留着）'}")
            names.append(name)
        return names

    def _note_free_refresh(self, state: GameState, frame: np.ndarray) -> None:
        """刷新按钮上写着 0 就是免费的；还剩几次看不出来，用一次再看一次。"""

        cost = self._number("refresh_cost", frame, needed=False)
        if cost is not None:
            state.free_refresh = max(1, state.free_refresh) if cost == 0 else 0
            state.refresh_cost = cost if 0 < cost < 10 else None

    def _read_shop(self, frame: np.ndarray) -> list[UnitInfo | None]:
        """牌还在翻、偶尔漏认一个字都会读不清：换几帧再看，还不行就当那张买不了。"""

        for _ in range(4):
            try:
                return self.see.read_shop(frame)
            except ValueError as error:
                log_service.debug("SCRIPT", f"♟️ {error}，再看一眼")
            self._pause(0.5)
            frame = self.device.frame()
        if self._look().screen_id != "shop":
            raise LookAgain("看商店时换了画面")
        return self.see.read_shop(frame, strict=False)

    def _read_exp(self, state: GameState, frame: np.ndarray) -> None:
        reading = self.see.read_region(frame, "exp") if self.see.item("regions", "exp").get("calibrated") else None
        exp = reading.value or split_exp(reading.text, self.profile.rules["exp"]["need"].get(str(state.level))) if reading else None
        if isinstance(exp, tuple) and len(exp) == 2:
            state.exp, state.exp_need = exp

    def _sync_board(self, state: GameState) -> None:
        """把每个格子和记住的对一遍；没见过的点开看名字、费用、羁绊、站位和星级。

        位置只会因为自己的操作变：哪些格子有人和推算的完全一样时，推算出来的（刚买的、刚合成的）直接算数。
        """

        frame = self.device.frame()
        expected = dict(state.slots())
        areas = ("front", "back", "bench")
        there = {Slot(area, i) for area in areas for i in range(len(state.area(area))) if self.see.occupied(frame, area, i)}
        as_expected = there == set(expected)
        for area in ("front", "back", "bench"):
            self.see.require("slots", area)
            for index in range(len(state.area(area))):
                slot = Slot(area, index)
                if not self.see.occupied(frame, area, index):
                    state.put(slot, None)
                    self._board.pop(slot, None)
                    continue
                unit, seen = self._recall(frame, slot), frame
                if unit is None and as_expected and self.see.slot_stars(frame, area, index) == expected[slot].star:
                    unit = expected[slot]
                if unit is None:
                    unit = self._inspect(slot, seen)
                    frame = self.device.frame()
                unit = self._count_worn(seen, slot, unit)
                self._board[slot] = self._known(seen, slot, unit)
                state.put(slot, unit)

    def _survey_fielded(self, frame: np.ndarray) -> None:
        """选主角途中看看场上有谁。这时商店和经验锁着、点角色弹出的是小卡片，没法按平常的备战来读。"""

        if self._recall_fielded(frame):
            return
        state = GameState(level=0)
        for name in ("hp", "gold", "level"):
            if isinstance(value := self.see.read_region(frame, name).value, int):
                setattr(state, name, value)
        self._partial = True
        if isinstance(value := self.see.read_region(frame, "stage").value, tuple):
            state.plane, state.node = value
        for area in ("front", "back"):
            self.see.require("slots", area)
            for index in range(len(state.area(area))):
                slot = Slot(area, index)
                if not self.see.occupied(frame, area, index):
                    continue
                self.device.click(*self._slot_point(slot, frame), f"看看{_slot_name(slot)}是谁")
                cards: list[Any] = []

                def opened(image: np.ndarray, cards: list[Any] = cards) -> bool:
                    if (card := self.see.read_card(image, board=True)) is not None and card.info is not None:
                        cards.append(card)
                    return bool(cards)

                self._until(opened, 3.0)
                self._click_point("board_blank", "关掉角色卡片")
                self._until(lambda image: self.see.read_card(image, board=True) is None, 2.0)
                if cards:
                    state.put(slot, Unit(cards[-1].info, self.see.slot_stars(frame, area, index) or 1, 0))
        if not state.units():
            raise ValueError("场上的角色一个都没认出来")
        self._seen = state

    def _recall_fielded(self, frame: np.ndarray) -> bool:
        """存着的就是这个节点备战做完的样子，场上有人的格子也一样：直接用，不用一个个点开。"""

        memory = self.memory
        stage = self.see.read_region(frame, "stage").value
        if not memory.numbers or stage is None or stage != memory.stage or memory.mode != self.mode:
            return False
        state = GameState(plane=stage[0], node=stage[1], last_node_of_plane=True, **memory.numbers)
        for item in memory.board:
            if (info := _remembered(self.profile.units.get(item["name"]), item)) is None:
                return False
            slot = Slot(item["area"], int(item["index"]))
            state.put(slot, Unit(info, int(item["star"]), int(item["items"])))
        areas = ("front", "back")
        there = {Slot(area, i) for area in areas for i in range(len(state.area(area))) if self.see.occupied(frame, area, i)}
        if not there or there != {slot for slot, _unit in state.slots(*areas)}:
            return False
        self._seen, self._hp = state, state.hp
        log_service.info("SCRIPT", "♟️ 场上和存着的一样，不用再一个个看")
        return True

    def _known(self, frame: np.ndarray, slot: Slot, unit: Unit) -> _Known:
        place = (frame, slot.area, slot.index)
        return _Known(self.see.signature(*place), unit, self.see.slot_stars(*place))

    def _recall(self, frame: np.ndarray, slot: Slot) -> Unit | None:
        """缩略图和星数都没变，就还是原来那个角色。"""

        signature = self.see.signature(frame, slot.area, slot.index)
        stars = self.see.slot_stars(frame, slot.area, slot.index)

        def same(item: _Known) -> bool:
            return item.stars == stars and self.see.same_signature(item.signature, signature)

        known = self._board.get(slot)
        if known is not None and same(known):
            return known.unit
        # 同一排里挪了位置、或又来一个一样的，缩略图也一样；穿了装备的不能照抄
        for other, item in self._board.items():
            if other.area == slot.area and not item.unit.items and same(item):
                return item.unit
        return None

    def _open_detail(self, slot: Slot, reason: str) -> Any:
        """点开一个角色读详情。售价读不出来时，星级按头像下面的星星数。"""

        for _ in range(3):
            before = self.device.frame()
            self.device.click(*self._slot_point(slot, before), reason)
            shown = self._until(self._detail_shown)
            if shown is not None:
                break
            screen = self._look().screen_id
            if screen != "prep":  # 还在棋盘上就是没点上，再点一次
                raise LookAgain("点开后弹出了别的画面")
            if not self.see.occupied(self.device.frame(), slot.area, slot.index):
                raise LookAgain("刚才画面还在动，这一格其实是空的")
        else:
            raise ValueError(f"点开{_slot_name(slot)}后没看到角色详情")
        for _ in range(3):  # 面板展开时字还没出全
            try:
                detail = self.see.read_detail(shown)
                if detail.star is not None:
                    self._no_sell = detail.price is None
                    return detail
            except ValueError:
                pass
            self._pause(0.4)
            shown = self.device.frame()
        if self._look().screen_id != "detail":  # 备战席上也会放武装箱，点开是选装备
            raise LookAgain("点开的不是角色")
        detail = self.see.read_detail(shown)
        return replace(detail, star=detail.star or self.see.slot_stars(before, slot.area, slot.index))

    def _inspect(self, slot: Slot, frame: np.ndarray) -> Unit:
        """frame 是点开之前那一帧，记缩略图用。"""

        detail = self._open_detail(slot, f"看看{_slot_name(slot)}是谁")
        if detail.star is None:
            raise ValueError(f"{_slot_name(slot)}的 {detail.info.name} 星级对不上：费用 {detail.info.cost}，售价 {detail.price}")
        known = self._board.get(slot)
        unit = Unit(detail.info, detail.star, known.unit.items if known and known.unit.name == detail.info.name else 0)
        self._board[slot] = self._known(frame, slot, unit)  # 先记下，关面板时被打断也不用再点开
        self._close_detail()
        self._pause(0.4)
        return unit

    def _collect_orbs(self, frame: np.ndarray) -> bool:
        """把掉落的战利品一颗颗打开；返回有没有打开过。"""

        opened = False
        if not self.see.item("regions", "orbs").get("calibrated"):
            return opened
        for _ in range(_MAX_ORBS):
            orbs = find_orbs(self.see, frame)
            if not orbs:
                return opened
            self.device.click(*orbs[0], "打开战利品")
            self._pause(0.7)
            look = self._look()
            if look.screen_id == "reward":
                self._press_blank(look)
                self._pause(0.7)
                look = self._look()
            if look.screen_id != "prep":
                raise LookAgain("打开战利品后换了画面")
            left = find_orbs(self.see, look.frame)
            if len(left) >= len(orbs) and any(math.dist(orbs[0], spot) < look.frame.shape[0] * 0.02 for spot in left):
                return opened  # 点了没反应：备战席满了打不开，或不是能开的东西；光球会微微晃，位置不会完全一样
            opened, frame = True, look.frame
        return opened

    # ---- 执行一个动作并核对 ----

    def _execute(self, action: Action, state: GameState) -> bool:
        return getattr(self, f"_do_{action.kind}")(action, state)

    def _do_buy(self, action: Action, state: GameState) -> bool:
        info = state.shop[action.index]
        assert info is not None
        frame = self.device.frame()
        now = self._read_shop(frame)[action.index]
        if now is None or now.name != info.name:
            raise LookAgain("商店变了")
        self.see.require("slots", "shop")
        self.device.click(*self.see.slot_center("shop", action.index, (frame.shape[1], frame.shape[0])), action.reason)
        if self._gold_becomes(state.gold - info.cost) is None:
            return False
        state.gold -= info.cost
        state.shop[action.index] = None
        self._add_unit(state, info)
        return True

    @staticmethod
    def _add_unit(state: GameState, info: UnitInfo) -> None:
        """先按规则推算买完的样子；收起商店后会对着画面重新核一遍。"""

        size, slot = len(state.bench), state.free_slot("bench")
        if slot is None:
            state.bench.append(Unit(info))
        else:
            state.put(slot, Unit(info))
        merge_units(state)
        state.bench = state.bench[:size]

    def _do_refresh(self, action: Action, state: GameState) -> bool:
        before, free = [info.name if info else "" for info in state.shop], state.free_refresh
        if not self._press_soon("refresh", action.reason):
            raise ValueError("没找到刷新按钮")
        gold = state.gold if free else state.gold - (state.refresh_cost or self.profile.refresh_cost)
        if self._gold_becomes(gold) is None:
            return False
        self._pause(float(self.timing["settle_seconds"]))
        shop = self._read_shop(self.device.frame())
        state.gold, state.shop = gold, shop
        state.free_refresh = max(0, free - 1)
        self._note_free_refresh(state, self.device.frame())
        return not free or [info.name if info else "" for info in shop] != before

    def _do_buy_exp(self, action: Action, state: GameState) -> bool:
        if not self._press_soon("buy_exp", action.reason):
            raise ValueError("没找到购买经验的按钮")
        frame = self._gold_becomes(state.gold - self.profile.exp_cost)
        if frame is None:
            return False
        state.gold -= self.profile.exp_cost
        level = self._number("level", frame)
        state.capacity = min(state.capacity + max(0, level - state.level), len(state.front) + len(state.back))
        state.level = level
        self._read_exp(state, frame)
        return True

    def _do_sell(self, action: Action, state: GameState) -> bool:
        slot = action.source
        assert slot is not None
        unit = state.at(slot)
        assert unit is not None
        detail = self._open_detail(slot, f"选中 {unit.name}")
        if (detail.info.name, detail.star) != (unit.name, unit.star):  # 点到的不是要卖的，绝不卖
            self._board.pop(slot, None)
            self._close_detail()
            raise LookAgain(f"要卖 {unit.name}，点开的是 {detail.info.name}")
        if not self._press_soon("sell", action.reason):
            raise ValueError("没找到出售按钮")
        frame = self._until(lambda image: not self.see.occupied(image, slot.area, slot.index))
        if frame is None:
            return False
        state.put(slot, None)
        self._board.pop(slot, None)
        state.gold = self._number("gold", frame)
        return True

    def _do_move(self, action: Action, state: GameState) -> bool:
        source, target = action.source, action.target
        assert source is not None and target is not None
        frame = self.device.frame()
        moving, other = state.at(source), state.at(target)
        before = self.see.signature(frame, target.area, target.index)
        self.device.drag(self._slot_point(source, frame), self._slot_point(target, frame), action.reason)

        def moved(image: np.ndarray) -> bool:
            if self.see.occupied(image, source.area, source.index) != (other is not None):
                return False
            now = self.see.signature(image, target.area, target.index)
            return self.see.occupied(image, target.area, target.index) and not self.see.same_signature(before, now)

        after = self._until(moved)
        if after is None:
            return False
        for slot, unit in ((target, moving), (source, other)):
            state.put(slot, unit)
            self._board.pop(slot, None)
            if unit is not None:
                self._board[slot] = self._known(after, slot, unit)
        if self._number("team", after, needed=False) is None and self._look().screen_id != "prep":
            raise LookAgain("上阵后弹出了别的画面")  # 羁绊凑够人数时会让选角色
        return True

    def _do_equip(self, action: Action, state: GameState) -> bool:
        slot = action.target
        assert slot is not None
        self.see.require("slots", "items")
        frame, count = self.device.frame(), self.see.slot_count("items")
        before = [self.see.signature(frame, "items", i) for i in range(count)]
        start = self.see.slot_center("items", action.index, (frame.shape[1], frame.shape[0]))
        self.device.drag(start, self._slot_point(slot, frame), action.reason)
        after = self._until(
            lambda image: any(not self.see.same_signature(before[i], self.see.signature(image, "items", i)) for i in range(count))
        )
        unit = state.at(slot)
        assert unit is not None
        if after is None:
            self._still_prep("装备没给上，是弹出了别的画面")
            # 多半是这个人穿满了，换个人；换了人还不行就是这件不能穿，换下一件
            self.planner.block(action)
            self.planner.refused[unit.name] += 1
            if not (tried := self._tried(before[action.index])):
                self._unfit.append((before[action.index], tried))
            tried[unit.name] += 1
            self._equip_misses += 1
            log_service.info("SCRIPT", f"♟️ {unit.name} 穿不上这件")
            if self._equip_misses % _EQUIP_TRIES == 0:
                if not any(self.see.same_signature(mark, before[action.index], 14.0) for mark in self._stubborn):
                    state.misfits.append(action.index)
                state.item_at = action.index + 1
            if self._equip_misses >= _MAX_EQUIP_MISSES:
                state.spare_items, self._equip_failed = 0, True
            return True
        self.planner.refused.pop(unit.name, None)
        unit = self._count_worn(self._settled(), slot, replace(unit, items=min(3, unit.items + 1)))
        state.put(slot, unit)
        self._read_bag(state, self.device.frame())
        self._board[slot] = self._known(after, slot, unit)
        return True

    def _still_prep(self, reason: str) -> None:
        """拖了没反应：上阵凑够羁绊后，选奇美拉这类窗口会晚一步弹出来挡住棋盘，那不能怪装备。"""

        if self._look().screen_id != "prep":
            raise LookAgain(reason)

    def _do_tool(self, action: Action, state: GameState) -> bool:
        target = action.target
        assert target is not None
        frame = self.device.frame()
        size = (frame.shape[1], frame.shape[0])
        marks = [(group, i) for group in ("items", "tools") for i in range(self.see.slot_count(group))]
        before = [self.see.signature(frame, *mark) for mark in marks]
        self.device.drag(self.see.slot_center("tools", action.index, size), self._slot_point(target, frame), action.reason)

        def used(image: np.ndarray) -> bool:
            return any(not self.see.same_signature(old, self.see.signature(image, *mark)) for old, mark in zip(before, marks, strict=True))

        if self._until(used) is None:
            self._still_prep("道具没用上，是弹出了别的画面")
            if target.area != "items":
                return False
            log_service.info("SCRIPT", f"♟️ {action.reason}：这件换不了，以后不再试")
            self._stubborn.append(before[target.index])
            state.misfits.remove(target.index)
            return True
        self._pause(0.8)
        if self._look().screen_id != "prep":
            self._gift_for = _slot_name(target)
            if (unit := state.at(target)) is not None:
                where = _AREA_NAMES[target.area]
                self._gift_for = f"{unit.name}（{unit.star} 星，在{where}，已穿 {unit.items} 件）"
            raise LookAgain("用道具后弹出了选择")
        name = state.tools[action.index]
        frame = self._settled()
        state.tools = self._read_tools(frame)  # 同一种能叠好几个，用掉一个不一定就没了
        if target.area == "items":
            log_service.info("SCRIPT", f"♟️ {name}换出了一件新装备")
            state.misfits.remove(target.index)
            state.item_at = min(state.item_at, target.index)
            self._equip_misses = 0
            self.planner.forget_item(target.index)
        else:
            unit = state.at(target)
            assert unit is not None
            state.put(target, replace(unit, items=0))
            self._board[target] = self._known(frame, target, replace(unit, items=0))
            self._read_bag(state, frame)
            state.item_at, state.misfits = 0, []
            self.planner.forget_items()
        return True

    def _settled(self) -> np.ndarray:
        self._pause(0.4)
        return self.device.frame()

    def _fight(self, state: GameState) -> None:
        if not state.units("front"):
            raise ValueError("前台一个人都没有，没有出战")
        full = min(state.capacity, len({unit.name for unit in state.units()}))
        if state.fielded < full and self._locked != self._stage:
            raise ValueError(f"还能再上 {full - state.fielded} 个人，但一直没摆上去，没有出战")
        look = self._look()
        if self._press("protagonist", look, "首领战前先选主角"):
            self._seen = state
            self.memory.numbers = {"hp": state.hp, "gold": state.gold, "level": state.level, "streak": state.streak}
            self._remember()
            return
        limit = self.options.max_rounds
        if limit and self.summary.fights >= limit:
            raise ChessStuck(f"到了这次设的出战次数上限 {limit} 次，对局留在备战画面，再启动会接着打", limit=True)
        if not self._press("fight", look, "出战"):
            raise ValueError("没找到出战按钮")
        for seconds in (1.5, 2.0):
            self._pause(seconds)
            if self._look().screen_id not in {"prep", "shop"}:
                if self._look().screen_id == "tea":  # 不打仗的节点
                    self._remember()
                    return
                self.summary.fights += 1
                self.memory.fights += 1
                if self.planner.is_final(state):
                    stars = {unit.name: unit.star for unit in state.units("front", "back")}
                    self._link_hopes = tasks_met(self.profile, bond_counts(self.profile, stars), self.link_tasks)
                self._hp = None
                self._remember()
                return
        # 没点上，主循环会再来；次数由反复处理的上限管着

    # ---- 战斗 ----

    def _note_result(self, look: Look) -> None:
        """结算页上写着打完后的生命和连胜；接着弹出来的几选一上没有，先记下来。"""

        text = " ".join(look.seen)
        hp, streak = re.search(r"小队生命值\D{0,3}(\d{1,3})(?!\d)", text), re.search(r"火热连胜\s*[×xX]\s*(\d{1,2})(?!\d)", text)
        if hp:
            self.summary.hp = self._hp = int(hp[1])
        if verdict := re.search(r"挑战(成功|失败|结束)", text):
            self._won = verdict[1] == "成功"
        if self._seen is not None:
            self._just_fought = True
            if streak:
                self._seen.streak = int(streak[1])

    def _battle(self) -> None:
        """自动战斗，只看不动；很久没变化先按一次自动战斗，还不动就求助。"""

        # 画面一时认不清会退出去再进来，计时不能跟着清零
        watch = self._watch = self._watch or _Watch(self.device.clock(), self.device.clock())
        by_region = all(self.see.item("regions", name).get("calibrated") for name in ("battle_top", "battle_side"))
        while True:
            self._pause(float(self.timing["battle_poll_seconds"]))
            frame = self.device.frame()
            if by_region:
                top = self.see.read_region(frame, "battle_top")
                if top.value is None:
                    if self.device.clock() - watch.began >= float(self.timing["battle_minutes"]) * 60:
                        self._watch = None
                        self._help("战斗画面一直读不出是第几个节点，看看是不是卡住了")
                    return
                now = top.text + self.see.read_region(frame, "battle_side").text
            else:
                look = self.see.look(frame)
                if look.screen_id != "battle":
                    return
                now = "".join(look.seen)
            moment = self.device.clock()
            if now != watch.last:
                watch.last, watch.changed_at = now, moment
            if moment - watch.began >= float(self.timing["battle_minutes"]) * 60:
                self._watch = None
                self._help("这场战斗打得太久了，看看是不是卡住了")
                return
            if moment - watch.changed_at < float(self.timing["battle_stall_seconds"]):
                continue
            key = self.see.item("keys", "auto_battle")
            if watch.nudged or not key.get("calibrated"):
                self._watch = None
                self._help("战斗画面很久没有变化，可能没开自动战斗")
                return
            self.device.key(str(key["scan_code"]), "打开自动战斗")
            watch.nudged, watch.changed_at = True, moment

    # ---- 几选一 ----

    def _aura_unit(self, text: str) -> tuple[Slot, Unit] | None:
        """主角光环给谁：用得上的人里，主 C 优先，再看战力和身上的装备。

        标题写着「输出」的不给辅助，写着「辅助」的先给辅助：每人只有一个光环位，别占了主 C 的。
        """

        state = self._seen
        units = [(slot, unit) for area in ("front", "back") for slot, unit in state.slots(area)] if state else []
        target = self.planner.followed or self.planner.target
        carries = target.carries if target else frozenset()
        fits = [item for item in units if fits_aura(text, item[1], item[0].area)]
        fits = [item for item in fits if item[1].name not in self.memory.auras] or fits  # 每人只能有一个
        rules, head = self.profile.strategy["choices"], re.split("获得|该角色|使", normalize_text(text))[0]
        helpers = {info.name for info in self.profile.units.values() if set(info.bonds) & set(rules.get("support_bonds", ()))} | set(rules.get("support_units", ()))

        def suits(name: str) -> int:
            main = name in carries
            if "辅助" in head:
                return 0 if main else 2 if name in helpers else 1
            return 2 if main else 0 if "输出" in head and name in helpers else 1

        return max(fits, key=lambda item: (aura_conditions(text, item[1])[0], suits(item[1].name), self.planner.power(item[1]) * (2 + item[1].items)), default=None)

    def _aura_facts(self, text: str) -> str:
        """选了这个光环会给谁，他是几费几星、穿了几件，卡上的条件满足几条。"""

        if (item := self._aura_unit(text)) is None:
            return ""
        slot, unit = item
        met, total = aura_conditions(text, unit)
        facts = f"选它会给 {unit.name}：{unit.info.cost} 费、{unit.star} 星、穿了 {unit.items} 件装备，站{_AREA_NAMES.get(slot.area, slot.area)}"
        return facts + (f"；卡上 {total} 条条件满足 {met} 条" if total else "")

    def _swap_aura(self, look: Look) -> None:
        """要给的人已经有光环了：场上还有别人就取消、换一个人给，两个都留着；都有了才替换。"""

        if self._protagonist and self._protagonist not in self.memory.auras:
            self.memory.auras.append(self._protagonist)
        seen = self._seen
        others = {unit.name for unit in seen.units("front", "back")} - set(self.memory.auras) if seen else set()
        keep = bool(others) or not self._protagonist
        words = "他已经有光环了，换个人给" if keep else "场上的人都有光环了，替换掉原来的"
        if not self._press("keep_aura" if keep else "swap_aura", look, words):
            raise ValueError("替换光环的提示里没找到按钮")
        self._until_left("aura_swap")

    def _aura_rerolls(self, look: Look, options: list[tuple[str, Rect]]) -> list[tuple[str, Rect]]:
        """每张光环下面的「刷新」：（给人看的说明，按钮位置），和光环一一对应；没次数、没钱或读不清就是空的。"""

        banner, frame = None, look.frame
        for attempt in range(4):  # 有彩带飘过会挡住字，单独裁出来读，读不到就换一帧
            if attempt:
                self._pause(0.6)
                frame = self.device.frame()
            text = self.see.read_region(frame, "protagonist_left").text
            banner = re.search(r"(\d+|免费)\s*刷新还剩\s*(\d+)\s*次", text)
            if banner:
                break
        gold = self._number("protagonist_gold", look.frame, needed=False)
        if not banner or gold is None:
            return []
        cost, left = 0 if banner[1] == "免费" else int(banner[1]), int(banner[2])
        if cost and self._rerolls >= int(self.profile.strategy["choices"].get("aura_rerolls", 0)):
            return []
        if self._seen is not None:
            self._seen.gold = gold
        spots = self.see.item("slots", "protagonist_rerolls")["centers"]  # 按钮是斜的，字常常认不出来，按位置点
        if left < 1 or gold < cost or len(spots) != len(options):
            return []
        height, width = look.frame.shape[:2]
        centers = [self.see.slot_center("protagonist_rerolls", index, (width, height)) for index in range(len(spots))]
        buttons = [Rect(x, y, 1, 1) for x, y in centers]
        order = sorted(range(len(options)), key=lambda index: options[index][1].x)
        price = f"花 {cost} 金币" if cost else "免费"
        hint = "" if cost else "，不花钱：先留着好的那张，把差的那张换一换再定"
        return [(f"{price}把选项 {index + 1} 换成别的光环（只换这一张，别的留着还能选；还能换 {left} 次{hint}）", buttons[order.index(index)]) for index in range(len(options))]

    def _rerolls_of(self, screen: str, look: Look, options: list[tuple[str, Rect]]) -> list[tuple[str, Rect]]:
        """能把选项换掉的办法：（给人看的说明，点哪里）。"""

        if self._no_reroll:
            return []
        if screen == "protagonist":
            return self._aura_rerolls(look, options)
        found = []
        for index, (_text, box) in enumerate(options):  # 每个选项下面写着自己的「刷新次数」，圆按钮在它左边
            for line in look.lines:
                left = re.fullmatch(r"\s*刷新次数\D{0,2}(\d+)\s*", line.text)
                if left and int(left[1]) and abs(line.box.x + line.box.width / 2 - box.x - box.width / 2) < look.frame.shape[1] * 0.08:
                    spot = Rect(max(0, round(line.box.x - line.box.height * 1.2)), line.box.y + line.box.height // 2, 1, 1)
                    found.append((f"免费把选项 {index + 1} 换成别的（只换这一张，别的留着还能选；还能换 {left[1]} 次，不花钱：先留着好的那张，把差的换一换再定）", spot))
        return found

    def _reroll(self, screen: str, name: str, texts: list[str], way: tuple[str, Rect], why: str) -> None:
        words, box = way
        self._rerolls += not words.startswith("免费")
        log_service.info("SCRIPT", f"♟️ {name}：{words.split('（')[0]}（{why}）", {"options": texts})
        self.device.click(box.x + box.width // 2, box.y + box.height // 2, "换一张")
        self._pause(1.5)  # 新的一张翻出来
        self._asked_choice = ""
        look = self._look()
        if look.screen_id != screen:
            return
        if [text for text, _box in self.see.read_options(look)] == texts:
            log_service.warn("SCRIPT", f"♟️ {name}：点了刷新没有变化，不再换")
            self._no_reroll = True
        else:
            self._visits[screen] = 0  # 换出了新的一张，不算在这一页上卡住

    def _place_protagonist(self, text: str) -> None:
        """光环选好后，把角色拖到中间的空位。"""

        chosen = self._aura_unit(text) or self._aura_unit("")
        if chosen is None:
            raise ValueError("场上没有可以当主角的角色")
        slot, unit = chosen
        frame = self.device.frame()
        size = (frame.shape[1], frame.shape[0])
        start = self.see.slot_center(f"protagonist_{slot.area}", slot.index, size)
        self.see.require("points", "protagonist_spot")
        spot = (float(value) for value in self.see.item("points", "protagonist_spot")["at"].split())
        end = tuple(round(value * side) for value, side in zip(spot, size, strict=True))
        self.device.drag(start, end, f"让 {unit.name} 当主角")
        self._until(lambda image: not self.see.read_region(image, "protagonist_hint").text, 2.0)
        if self.see.read_region(self.device.frame(), "protagonist_hint").text:
            raise LookAgain("主角没放上去")
        self._protagonist = unit.name
        log_service.info("SCRIPT", f"♟️ 主角是 {unit.name}")
        self.device.metric(f"chess_protagonist_{self._choices_made + 1}", "主角", unit.name)

    def _with_effect(self, text: str) -> str:
        """选项里写到的装备，知道效果的把效果接在后面。"""

        plain = clean_name(text)
        known = [effect if clean_name(name) == plain else f"{name}：{effect}" for name, effect in self._effects.items() if clean_name(name) in plain and effect not in text]
        return f"{text}（{'；'.join(known)}）" if known else text

    def _close_item(self) -> Look:
        """关掉装备详情。只在确实打开了的时候按 Esc：没开着时按会把别的菜单叫出来。"""

        self.device.steps(['press_scan_codes(scan_code="Esc")'])
        self._pause(float(self.timing["settle_seconds"]))
        self._item_open = False
        return self._look()

    def _read_items(self, look: Look, options: list[tuple[str, Rect]]) -> None:
        """箱子里的东西画面上只有名字：没见过的逐个点开「查看详情」，记下效果。读不出来不影响选。"""

        screen = look.screen_id
        buttons = self.profile.ui["buttons"]
        entry = buttons.get(f"item_info_{screen}") or buttons.get("item_info")
        if not entry or not entry.get("calibrated"):
            return
        for name, box in options:
            if name in self._effects or self._unread[name] >= 2:
                continue
            area = parse_region(entry["region"], look.size)
            links = [line.box for line in look.lines if re.search(entry["text"], line.text) and _inside(line.box, area)]
            center = box.x + box.width / 2
            button = min(links, key=lambda item: abs(item.x + item.width / 2 - center), default=None)
            if button is None or abs(button.x + button.width / 2 - center) > look.size[0] * 0.06:
                continue
            self._unread[name] += 1
            before = {clean_name(line.text) for line in look.lines}
            self.device.click(button.x + button.width // 2, button.y + button.height // 2, f"看「{name}」的详情")
            self._item_open = True
            effect, last = "", ""
            for _ in range(6):  # 弹出来有动画，连着两次读到一样的才算
                self._pause(0.5)
                shown = self._look()
                last, effect = effect, _new_text(shown, before, name)
                if effect and effect == last:
                    break
            if not effect:  # 什么都没多出来：没点开，不能按 Esc
                self._item_open = False
                continue
            log_service.info("SCRIPT", f"♟️ {name}：{effect[:120]}", {"seen_text": shown.seen})
            look = self._close_item()
            if look.screen_id != screen or len(self.see.read_options(look)) != len(options):
                raise LookAgain("看完装备详情，画面还没回来")
            if effect == last:
                self._effects[name] = effect
                save_effects(self._effects_path, self.memory.season, self._effects)

    def _choose(self, screen: str, look: Look) -> None:
        if screen == "protagonist" and self._seen is None:  # 从这里开始的，还不知道场上有谁
            if not self._press("back_to_prep", look, "先回去看看场上有谁"):
                raise ValueError("没找到「返回备战界面」")
            return
        name = look.screen.name if look.screen else screen
        options = self.see.read_options(look)
        if len(options) < 2:
            self._pause(1.5)  # 选项可能还在翻出来
            look = self._look()
            if look.screen_id != screen:
                return
            options = self.see.read_options(look)
            if len(options) < 2:
                raise ValueError(f"「{name}」只认出 {len(options)} 个选项")
        if screen in {"armory", "luck_token"}:
            self._read_items(look, options)
        texts = [text for text, _box in options]
        # 装备的说明里可能写「消耗生命」，那是角色的，不能当成扣小队生命
        told = [full if hp_loss(full := self._with_effect(text), None) == hp_loss(text, None) else text for text in texts]
        hp = self._hp_now(look)
        choice = self._local_choice(screen, told, hp)
        if choice is None:
            self._help(f"「{name}」每个选项都可能扣光生命（现在 {hp if hp is not None else '没读到'}）：{'；'.join(texts)[:200]}")
            return
        local, why, doubt, scores = choice
        picked, by, seconds = local, "本地规则", 0.0
        rerolls = self._rerolls_of(screen, look, options)
        mark = clean_name("".join(texts))
        plane = self.memory.stage[0] if self.memory.stage else 0
        settled = screen == "encounter" and plane >= int(self.profile.strategy["easiest_encounter_from_plane"]) and pick_encounter(texts) is not None
        if settled:
            why = f"输一场可能掉几十点生命，奖励补不回来；{why}"
        elif self.options.choices == "agent" or (self.options.choices == "hybrid" and doubt):
            if not _same_text(mark, self._asked_choice):  # 同一批选项只问一次，画面变动后接着用问来的答案
                began = time.monotonic()
                self._answer = self._ask_choice(screen, name, texts, scores, doubt, hp, [self._with_effect(text) for text in texts], [words for words, _box in rerolls])
                self._asked_choice, seconds = mark, time.monotonic() - began
            answer, number, who, note = self._answer
            if number > len(texts) + len(rerolls):  # 重看时没读到刷新按钮
                answer, number = "lost", 0
            if number > len(texts):
                self._reroll(screen, name, texts, rerolls[number - len(texts) - 1], f"{who}：{note}")
                return
            if number and is_deadly(texts[number - 1], hp):
                why = f"{who}选了第 {number} 个，会扣光生命，没听；{why}"
            elif number:
                # 等的这阵子画面可能变了：同一个编号还得是同一段文字
                look = self._look()
                fresh = self.see.read_options(look) if look.screen_id == screen else []
                if len(fresh) != len(options) or not _same_text(fresh[number - 1][0], texts[number - 1]):
                    raise LookAgain("等回答时选项变了")
                options, picked, by, why = fresh, number - 1, {"user": "用户"}.get(who, who), note
            elif answer != "unavailable":
                why = f"问了没等到有效回答；{why}"
                look = self._look()
                if look.screen_id != screen:
                    return
        elif useless := [index for index, text in enumerate(texts) if rerolls and screen == "protagonist" and self._aura_unit(text) is None]:
            self._reroll(screen, name, texts, rerolls[useless[0]], "场上没人用得上")
            return
        text, box = options[picked]
        waited = f"，等了 {seconds:.0f} 秒" if seconds >= 1 else ""
        log_service.info("SCRIPT", f"♟️ {name}：选「{text[:40]}」（{by}：{why}{waited}）", {"options": texts})
        self.device.click(box.x + box.width // 2, box.y + box.height // 2, f"选「{text[:20]}」")
        self._pause(float(self.timing["settle_seconds"]))
        if screen == "protagonist":
            self._place_protagonist(text)
        after = self._look()
        if after.screen_id == screen and screen not in _TAKEN:
            button = f"confirm_{screen}"
            self._press(button if button in self.profile.ui["buttons"] else "confirm_choice", after, "确认选择")
            self._until_left(screen)
            if screen == "protagonist" and self._look().screen_id in {"prep", "shop", "battle"} and self._protagonist not in self.memory.auras:
                self.memory.auras.append(self._protagonist)
        if hp_loss(text, hp) != 0:
            self._hp = None
        self._note_choice(screen, name, text, by, f"{why}{waited}")

    def _note_choice(self, screen: str, name: str, text: str, by: str, why: str) -> None:
        """每次选择都进报告；确认没生效、又选了一遍的不重复记。"""

        entry = (self._stage, name, clean_name(text)[:20])
        self._rerolls, self._no_reroll = 0, False
        if entry != self._last_choice:
            self._last_choice = entry
            self._choices_made += 1
            rule = self.profile.strategy.get("bond_choices", {}).get(screen)
            if rule and not (rule.get("not_counted") and re.search(rule["not_counted"], text)):
                self.memory.invested[rule["bond"]] = self.memory.invested.get(rule["bond"], 0) + 1
            self.memory.choices = self._choices_made
            if screen in {"environment", "strategy"}:
                self.memory.picks.append(re.sub(r"\s*刷新次数\D{0,2}\d*", "", text).strip())
        stage = self._stage or ((self._seen.plane, self._seen.node) if self._seen else None)
        where = f"{stage[0]}-{stage[1]} 之后 " if stage else "开局 "
        self.device.metric(f"chess_choice_{self._choices_made}", f"{where}{name}", f"{text[:60]}（{by}：{why[:160]}）")

    def _hp_now(self, look: Look) -> int | None:
        """小队现在的生命：备战时读到的，中间打过一场或选过会扣生命的就不算数，那时才看这一页上有没有。

        选主角这类页面不显示生命，同一个位置飘过的东西会被读成数字。
        """

        if self._hp is not None:
            return self._hp
        value = self.see.read_region(look.frame, "hp").value if look.screen_id != "protagonist" else None
        return value if isinstance(value, int) else None

    def _local_choice(self, screen: str, texts: list[str], hp: int | None) -> tuple[int, str, str, str] | None:
        """本地规则的选择：（第几个，理由，拿不准的原因，给 agent 看的打分）；每个都可能输掉整局时返回 None。"""

        if screen == "encounter":
            picked = pick_encounter(texts)
            if picked is None:
                return 0, "难度读不出来，选最左边的（一般左边最低）", "看不出哪个难度最低", ""
            return picked, "难度最低", "", self._stakes(self._seen)
        state = self._seen or GameState(bench=[item.unit for item in self._board.values()])
        ranked = score_options(self.profile, state, texts, self.planner.followed or self.planner.closest(state), hp)
        if not ranked:
            return None
        if screen == "protagonist":
            for item in ranked:
                found = self._aura_unit(item.text)
                item.score += self.planner.power(found[1]) if found else -5.0
                item.reasons.append(f"给 {found[1].name}" if found else "场上没人用得上")
            ranked.sort(key=lambda item: (-item.score, item.index))
        scores = "\n".join(
            f"{item.index + 1}：{item.score:.1f} 分（{'、'.join(item.reasons[:4]) or '没有对得上的规则'}）"
            for item in sorted(ranked, key=lambda item: item.index)
        )
        for index, text in enumerate(texts):
            if is_deadly(text, hp):
                scores += f"\n{index + 1}：不能选，会扣光生命或说不准扣多少"
        why = "、".join(ranked[0].reasons[:4]) or "没有更好的，选最左边的"
        return ranked[0].index, why, unsure_why(ranked, float(self.profile.strategy["choices"]["unsure_gap"])), scores

    def _stakes(self, state: GameState | None) -> str:
        """手里的钱和连胜值多少：选难度、选要不要冒险时用得上。"""

        if state is None:
            return ""
        profile, streak = self.profile, max(0, state.streak)
        interest = profile.interest(state.gold)
        text = f"收入：每场打完利息 +{interest}（每 {profile.interest_step} 金币 1，最多 {profile.interest_cap}）"
        if streak:
            text += f"；现在连胜 {streak}，再赢一场多拿 {profile.streak_bonus(streak + 1)} 金币，输了连胜清零，之后几场一共少拿约 {profile.streak_at_stake(streak)} 金币，还扣小队生命"
        else:
            text += f"；现在没有连胜，连着赢能多拿（2 场起每场 {profile.streak_bonus(2)}，5 场起每场 {profile.streak_bonus(5)}）"
        return text + "。通关时小队生命越多，职级加得越多。"

    def _ask_choice(self, screen: str, name: str, texts: list[str], scores: str, doubt: str, hp: int | None, told: list[str] | None = None, more: list[str] | None = None) -> tuple[str, int, str, str]:
        if self._unanswered >= _MAX_UNANSWERED:
            return "unavailable", 0, "", ""
        state, target = self._seen, self.planner.followed
        lines = [f"{name}，请选一个。" + (f"本地规则拿不准：{doubt}。" if doubt else "")]
        if screen == "luck_token" and self._gift_for:
            lines.append(f"这件装备是给 {self._gift_for} 挑的，按这个角色的站位和打法选。")
        for index, text in enumerate(texts):
            facts = unit_facts(self.profile, state, text, target) if state is not None and not self._partial else ""
            facts = self._aura_facts(text) if screen == "protagonist" else facts
            lines.append(f"选项 {index + 1}：{told[index] if told else text}" + (f"\n  （算好的：{facts}）" if facts else ""))
        texts = texts + (more or [])
        lines += [f"选项 {len(texts) - len(more or []) + index + 1}：{text}" for index, text in enumerate(more or [])]
        if scores:
            lines.append(scores if screen == "encounter" else f"本地打分（仅供参考）：\n{scores}")
        if state is not None:
            lines.append(f"现在 {state.plane}-{state.node}，小队生命 {hp if hp is not None else '没读到'}，金币 {state.gold}，等级 {state.level}。" + (
                f"{state.plane}-{state.node} 刚打完，接下来是后一个节点；金币还没算上刚结算的收入。" if self._just_fought else ""
            ))
            for area, label in _AREA_NAMES.items():
                units = [f"{unit.name}{unit.star}星" for unit in state.area(area) if unit]
                lines.append(f"{label}：{'、'.join(units) or '空'}")
            if self._partial:
                lines.append("注意：这是从选主角途中接上的，上面的星数可能偏低，备战席和金币没有读到，以截图为准。")
            if screen != "encounter":  # 选难度时已经写在打分里了
                lines.append(self._stakes(state))
            fielded = {unit.name: unit for area in ("front", "back") for unit in state.area(area) if unit}
            bonds = Counter(bond for unit in fielded.values() for bond in unit.info.bonds)
            if bonds:
                counts = "、".join(f"{bond} {count}" for bond, count in bonds.most_common(8))
                lines.append(f"场上羁绊人数（同名角色只算 1 人，备战席不算）：{counts}")
        lines.append("比较数值时看实际多出来多少（16%→32% 是多 16%），以及加成对主力的伤害类型有没有用。")
        if self.memory.picks:
            lines.append("这一局已经选过、一直有效的：" + "；".join(self.memory.picks))
        if target is not None:
            wanted = "、".join(f"{unit}{'（主C）' if unit in target.carries else ''}" for unit in target.areas)
            lines.append(f"照着打的攻略：{target.title}，要凑 {wanted}")
        lines += self._link_note(state)
        reply = answer, number, _who, _note = self.device.ask_choice("\n".join(lines), texts, self.options.ask_seconds)
        if answer == "stopped":
            raise Stopped
        if answer in {"abort", "skip_script"}:
            raise ChessStuck(f"在「{name}」被要求停下", aborted=answer == "abort", expected=True)
        self._unanswered = 0 if number else self._unanswered + (answer != "unavailable")
        return reply

    def _link_note(self, state: GameState | None) -> list[str]:
        """这局想顺便完成的羁绊任务，和现在凑到几个。"""

        target = self.planner.followed
        if state is None or target is None or not (tasks := self.link_tasks):
            return []
        aimed = tasks_met(self.profile, bond_counts(self.profile, target.stars), tasks)
        if not aimed:
            return []
        now = bond_counts(self.profile, {unit.name: unit.star for unit in state.units("front", "back")})
        most = {task.bond: max(other.need for other in aimed if other.bond == task.bond) for task in aimed}
        wanted = "、".join(f"{bond} 要 {need} 个（场上 {now[bond]}）" for bond, need in most.items())
        return [f"这局还想完成羁绊任务，通关时场上要激活：{wanted}。输了就不算，所以先保证打赢，差不多的选项里再挑帮得上的（星徽、这些羁绊的角色）。"]

    def _pick_partners(self, look: Look) -> None:
        """羁绊凑够人数时弹出来，让从场上选几个角色：先选攻略主力，再选投入最多的。"""

        count = self._number("partners_hint", look.frame)
        lines = self.see.lines_in(look, "partners")
        worth = {item.unit.name: item.unit.info.cost * item.unit.star for item in self._board.values()}
        target = self.planner.target or self.planner.followed
        carries = target.carries if target else frozenset()
        found = []
        for line in lines:
            info = self.profile.find_unit(line.text)
            name = info.name if info else line.text
            found.append((name in carries, worth.get(name, 0), line))
        if len(found) < count:
            raise ValueError(f"要选 {count} 个角色，只认出 {len(found)} 个")
        for _carry, _worth, line in sorted(found, key=lambda item: item[:2], reverse=True)[:count]:
            box = line.box
            self.device.click(box.x + box.width // 2, box.y + box.height // 2, f"选「{line.text}」")
            self._pause(0.5)
        after = self._look()
        if after.screen_id != "partners":
            raise LookAgain("选角色的窗口已经关了")
        if not self._press("confirm_partners", after, "确认选择"):
            raise ValueError("没找到「确认选择」")
        self._until_left("partners")

    def _bond_shop(self, look: Look) -> None:
        """羁绊自带的小商店，用它自己的货币：买得起就挑最贵的买，买不起就关掉。"""

        self._pause(float(self.timing["settle_seconds"]))  # 牌是一张张翻出来的
        look = self._look()
        if look.screen_id != "bond_shop":
            return
        money = self.see.read_region(look.frame, "bond_shop_money").value
        width, height = look.size
        offers = []
        wanted = self.planner.followed.areas if self.planner.followed else {}
        lines = self.see.lines_in(look, "bond_shop_prices")
        for line in lines:
            if price := re.search(r"(\d{1,4})$", line.text.strip()):
                left = [item for item in lines if item is not line and item.box.x < line.box.x]
                unit = self.profile.find_unit(max(left, key=lambda item: item.box.x).text) if left else None
                useful = unit is None or unit.name in wanted  # 用不上的角色只会占备战席
                offers.append((int(price.group(1)), useful, line))
        cheap = [offer for offer in offers if offer[0] <= (money if isinstance(money, int) else 0)]
        log_service.info("SCRIPT", f"♟️ 羁绊商店：有 {money}，{'、'.join(line.text for line in lines) or '价格没读到'}")
        if 1 < self._visits["bond_shop"] < _MAX_VISITS and not cheap and len(lines) <= 2:
            # 第一次开出来只有一张白送的，不收下关不掉；价格没读到也点它
            self._click_point("bond_shop_gift", "收下羁绊商店白送的")
            return
        if not cheap or self._visits["bond_shop"] >= _MAX_VISITS:
            self._click_point("bond_shop", "关掉羁绊商店")
            return
        price, _useful, line = max(cheap, key=lambda offer: (offer[1], offer[0]))
        # 价格在卡片右下角，卡片中间在它左上方
        self.device.click(line.box.x + line.box.width - round(0.045 * width), round(0.25 * height), f"羁绊商店里拿一个（{price}）")

    def _market(self, look: Look) -> None:
        """自己弹出来的黑市，花的是金币：只买策略里写了要买的，别的不碰，看完就关掉。"""

        self._pause(float(self.timing["settle_seconds"]))
        look = self._look()
        if look.screen_id != "market":
            return
        lines = sorted(self.see.lines_in(look, "market_goods"), key=lambda line: line.box.x)
        goods = re.fullmatch(r"(.*\D)(\d{1,2})", "".join(line.text.strip() for line in lines))
        wanted = goods and any(name in goods[1] for name in self.profile.strategy.get("market_buys", []))
        if goods and wanted and self._visits["market"] <= 1:  # 弹窗把金币压暗了读不出来；买不起时点了没反应，下一次就关掉
            self._click_point("market_goods", f"黑市里买 {goods[1]}（{goods[2]} 金币）")
            return
        self._click_point("market_blank", "看完黑市，关掉")

    def _open_bond_shop(self, frame: np.ndarray) -> None:
        """攒够了就去羁绊商店花掉；每个节点看一次。"""

        saved = self.see.item("regions", "bond_shop_saved")
        value = self.see.read_region(frame, "bond_shop_saved").value if saved.get("calibrated") else None
        if isinstance(value, int) and value >= int(self.profile.strategy["bond_shop_from"]):
            # 同一个位置，别的羁绊放的是别的东西：奇兽花园的能量「2/4」会读成 214
            if not any("商店" in line.text for line in self.see.lines_in(self.see.look(frame), "bond_shop_label")):
                return
            self._click_point("bond_shop_open", f"羁绊商店的货币攒到 {value}，打开看看")
            # 商店从旁边滑出来，没盖住棋盘前看着还是备战；这时去点角色会点到商店里的牌
            self._until_left("prep")
            raise LookAgain("去看羁绊商店")

    # ---- 局外 ----

    def _mode_entry(self) -> dict[str, Any]:
        return self.profile.ui["modes"][self.mode]

    def _resume(self, look: Look) -> bool:
        """接着没打完的对局。是另一种模式，或看不出是哪种时停下，不替用户决定。"""

        if self.see.find_button(look, "resume") is None:
            return False
        name, names = self._mode_entry()["name"], [item["name"] for item in self.profile.ui["modes"].values()]
        title = self.see.read_region(look.frame, "mode_title").text
        for _ in range(5):  # 刚打开时标题还在淡入
            if any(item in title for item in names):
                break
            self._pause(0.6)
            title = self.see.read_region(self.device.frame(), "mode_title").text
        if name not in title:
            modes = self.profile.ui["modes"]
            key = next((key for key, item in modes.items() if item["name"] in title), "")
            other = modes[key]["name"] if key else ""
            if key and self.options.unfinished == "continue" and not modes[key].get("ranked") and not self._leaving:
                log_service.info("SCRIPT", f"♟️ 有一局{other}没打完，先接着打完它，再打{name}")
                self.device.metric("chess_detour", "先打完的", f"没打完的{other}")
                self.mode, self._detour = key, self._detour or self.mode
                return self._resume(look)
            what = f"有一局「{other}」没打完" if other else "有一局没打完，看不出是哪种模式"
            raise ChessStuck(f"{what}，这次选的是「{name}」，没有接着打，也没有改打别的模式", expected=True)
        self._read_standing(look)
        if not self._press("resume", look, f"接着没打完的{name}"):
            return False
        self._mode_seen = True
        return True

    def _read_standing(self, look: Look) -> None:
        """记下职级和晋升点；开打前、打完后各一次，报告里写前后变化。"""

        for name in _STANDING:
            entry = self.profile.ui["regions"].get(name)
            if entry and entry.get("calibrated") and look.screen_id in entry["screens"]:
                reading = self.see.read_region(look.frame, name)
                text = "/".join(map(str, reading.value)) if isinstance(reading.value, tuple) else reading.text
                if text:
                    self._standing.setdefault(name, []).append(text)

    def _lobby(self, look: Look) -> bool:
        """主界面：接着打或去选模式；本周期积分已满、不用再打时返回 True。"""

        if self.options.goal == "links" and self._link_tries < _MAX_LINK_TRIES:
            self._link_tries += 1
            self._read_links()
            self._link_tries = _MAX_LINK_TRIES
            raise LookAgain("看完羁绊任务，回到主界面")
        self._read_standing(look)
        if self.see.item("regions", "points").get("calibrated"):
            points = self._number("points", look.frame)
            if isinstance(points, tuple) and len(points) == 2:
                self.summary.points = points[0]
                skip = self.options.skip_if_full
                if skip is None:
                    skip = not self._mode_entry().get("ranked")
                if skip and points[0] >= points[1]:
                    self.summary.note = f"本周期积分已满（{points[0]}/{points[1]}），不用再打"
                    log_service.info("SCRIPT", f"♟️ {self.summary.note}")
                    return True
        if not self._press("begin", look, "去选模式"):
            raise ValueError("没找到开始的按钮")
        return False

    def _read_links(self) -> None:
        """打开「羁绊链路」，两页都翻完，记下哪些还没做。只看不领。"""

        found: dict[tuple[str, int, bool], LinkTask] = {}
        total = None
        self._click_point("links", "看羁绊任务")
        for backward in (False, True):  # 有奖励没领时，一打开就滚到那张卡，它左边的往回翻才看得到
            for tab, name in (("links_camp", "阵营羁绊"), ("links_style", "流派羁绊")):
                if self._until(lambda image: self.see.look(image).screen_id == "links") is None:
                    raise LookAgain("羁绊任务页没有打开")
                self._click_point(tab, name)
                total = self._turn_link_pages(found, backward) or total
            if not total or len(found) * _LINK_REWARD >= total[1]:
                break
        self.device.steps(['press_scan_codes(scan_code="Esc")'])
        self._until(lambda image: self.see.look(image).screen_id == "lobby")
        if not found:
            raise ValueError("羁绊任务页一个任务都没读出来")
        if total and len(found) * _LINK_REWARD < total[1]:  # 翻页有惯性，偶尔跳过几张卡：没看到的按上次读到的算
            found = {task.key: task for task in self.links.tasks} | found
        done = sum(task.done for task in found.values())
        taken = done - sum(task.waiting for task in found.values())
        if total and (taken * _LINK_REWARD, len(found) * _LINK_REWARD) != total:
            log_service.warn("SCRIPT", f"♟️ 羁绊任务读到领过的 {taken}/{len(found)}，和页面上的 {total[0]}/{total[1]} 对不上，可能有没认出来的")
        self.links.replace(found.values())
        self._links_from = self._links_from or self.links.progress
        names = "、".join(map(str, self.link_tasks))
        log_service.info("SCRIPT", f"♟️ 羁绊任务完成 {self.links.progress}，这种模式还能做：{names or '没有了'}")

    def _turn_link_pages(self, found: dict[tuple[str, int, bool], LinkTask], backward: bool) -> tuple[int, int] | None:
        """往一个方向翻到头，读到的放进 found；返回页面上写的总数。"""

        total, last = None, None
        ends = (0.30, 0.885) if backward else (0.885, 0.30)
        for _ in range(_MAX_LINK_PAGES):
            self._pause(1.2)
            look = self._look()
            if look.screen_id != "links":
                raise LookAgain("看羁绊任务时换了画面")
            total = read_total(look) or total
            fresh = {task.key: task for task in parse_links(look, self.profile)}
            found |= fresh
            if fresh.keys() == last:
                break
            last = fresh.keys()
            width, height = look.size
            start, end = ((round(x * width), round(0.444 * height)) for x in ends)
            self.device.drag(start, end, "翻羁绊任务")
        return total

    def _recheck_links(self) -> None:
        """打完回到主界面再看一遍，报告里写真正完成了几个；没看成不影响这局的结果。"""

        if self.options.goal != "links" or not self.summary.games:
            return
        try:
            look = self._look()
            if look.screen_id == "modes":
                self.device.steps(['press_scan_codes(scan_code="Esc")'])
                if self._until(lambda image: self.see.look(image).screen_id == "lobby") is None:
                    return
            elif look.screen_id != "lobby":
                return
            self._read_links()
            self._report_links()
        except (LookAgain, Uncalibrated, ValueError, ChessStuck) as error:
            log_service.warn("SCRIPT", f"♟️ 打完没能再看一遍羁绊任务：{error}")

    def _report_links(self) -> None:
        now = self.links.progress
        self.device.metric("chess_links", "羁绊任务", now if self._links_from in {"", now} else f"{self._links_from} → {now}")

    def _pick_mode(self, look: Look) -> bool:
        """只进要打的那个模式；进不去就停下，绝不换成另一个。返回 True 表示手上这局已经在别处结算完了。"""

        if self._resume(look):
            return False
        name = self._mode_entry()["name"]
        if self._own_match and self.memory.stage is not None and self.see.find_button(look, f"enter_{self.mode}") is not None:
            # 这次在打的那局没了「继续进度」：结算页被别人点过去了。算打完，不能当成断线再开一局
            node = f"{self.memory.stage[0]}-{self.memory.stage[1]}"
            ending = f"，职级升到 {self._promoted}" if self._promoted else ""
            log_service.info("SCRIPT", f"♟️ 打到 {node} 的那一局已经结算了{ending}，没看到结算页，胜负不计")
            self.summary.games += 1
            self._promoted = ""
            self._report_match()
            self.memory.forget_match()
            self._attached = self._own_match = False
            self._remember()
            return True
        if self.see.find_button(look, f"enter_{self.mode}") is not None:
            self._read_standing(look)
            if self._mode_entry().get("ranked"):
                word = str(self.profile.ui.get("promotion_text", ""))
                promotion = bool(word) and any(word in line.text for line in look.lines)
                log_service.info("SCRIPT", f"♟️ {name}会影响职级" + ("；这一局是晋升赛" if promotion else "，这一局不是晋升赛"))
                self.device.metric("chess_promotion", "晋升赛", "是" if promotion else "否")
            self._press(f"enter_{self.mode}", look, f"进入{name}")
            return False
        if self._visits["modes"] > 2 or not self._press(f"pick_{self.mode}", look, f"选{name}"):
            raise ChessStuck(f"进不了{name}，没有开始，也没有改打别的模式", expected=True)
        return False

    def _start_game(self, look: Look) -> None:
        name = self._mode_entry()["name"]
        frame = look.frame
        for _ in range(4):  # 刚切到这页时标记还在淡入
            if name in self._badge(frame):
                break
            self._pause(0.5)
            frame = self.device.frame()
        else:
            raise ChessStuck(f"开始前没有看到「{name}」的标记，没有开始", expected=True)
        if not self._chose_difficulty:
            self._set_difficulty(look)
            self._chose_difficulty = True
            look = self._look()
            if look.screen_id != "difficulty":
                raise LookAgain("选难度时换了画面")
        if not self._press("start", look, f"开始{name}"):
            raise ValueError("没找到开始对局的按钮")
        self._mode_seen = self._own_match = True
        self.memory.forget_match()

    def _badge(self, frame: np.ndarray) -> str:
        self.see.require("regions", "mode_badge")
        return self.see.read_region(frame, "mode_badge").text

    def _set_difficulty(self, look: Look) -> None:
        """默认打已解锁的最高难度；写了 difficulty 就往下选到不超过它。难度由职级决定的模式不能选，只记下来。"""

        if not self._mode_entry().get("pick_level", True):
            level = self._number("enemy_difficulty", self.device.frame(), needed=False)
            if self.options.difficulty:
                log_service.warn("SCRIPT", f"♟️ {self._mode_entry()['name']}的难度由职级决定，difficulty 不起作用")
            if level is not None:
                self.device.metric("chess_difficulty", "敌人难度", level)
            return
        if self._press("highest", look, "选最高难度"):
            self._pause(float(self.timing["settle_seconds"]))
        level = self._number("enemy_difficulty", self.device.frame())
        wanted = self.options.difficulty
        for _ in range(_MAX_DIFFICULTY_STEPS):
            if not wanted or level <= wanted:
                break
            lower = self._lower_difficulty(level)
            if lower is None:
                break
            level = lower
        if wanted and level > wanted:
            raise ChessStuck(f"敌人难度降不到 {wanted}，现在是 {level}，没有开始", expected=True)
        log_service.info("SCRIPT", f"♟️ 敌人难度 {level}")
        self.device.metric("chess_difficulty", "敌人难度", level)

    def _lower_difficulty(self, level: int) -> int | None:
        self._click_point("easier", "降一档难度")
        frame = self._until(lambda image: self.see.read_region(image, "enemy_difficulty").value not in {None, level})
        return None if frame is None else self._number("enemy_difficulty", frame)

    def _finish_game(self, look: Look) -> None:
        # 逐行整句对：结算页会列出投资的名字，里面也可能有「成功」这样的字
        words, texts = self.profile.ui["result_words"], [clean_name(line.text) for line in look.lines]
        lost = any(re.fullmatch(words["lose"], text) for text in texts)
        won = not lost and any(re.fullmatch(words["win"], text) for text in texts)
        leftover = not self._touched and self.memory.stage is None
        self.summary.games += not leftover
        if won != lost and not leftover:
            self.summary.wins += won
            self.summary.losses += lost
        outcome = "结束了，没看清胜负" if won == lost else "通关了" if won else "没有通关"
        if self._link_hopes and won:  # 先按最后的阵容记，回到主界面再核对
            met = {task.key for task in self._link_hopes}
            self.links.replace(replace(task, done=task.done or task.key in met) for task in self.links.tasks)
            log_service.info("SCRIPT", f"♟️ 这一局应该完成了羁绊任务：{'、'.join(map(str, self._link_hopes))}")
        self._link_hopes = []
        if self._promoted:  # 首领没打死、撑到最后也算打完，照样晋升
            outcome, self._promoted = f"打完了，职级升到 {self._promoted}", ""
        log_service.info("SCRIPT", f"♟️ {'上' if leftover else '这'}一局{outcome}")
        if grade := next((line.text.strip() for line in look.lines if re.fullmatch(r"S{1,3}|[A-D]", line.text.strip())), ""):
            self.device.metric("chess_grade", "对局评价", grade)
        self._report_match()
        self.memory.forget_match()
        self._attached = self._own_match = False
        self._remember()
        for _ in range(6):  # 结算可能有好几页
            try:
                if look.screen_id in {"result", "result_sum"}:
                    self._note_standing(look)
                    self._note_gains(look)
                    if not self._press("finish", look, "离开结算"):
                        # 评价和职级先放一段动画，「下一步」最后才出来；没通关时等得更久，实测超过 10 秒
                        # 就用等到的那一帧去点：再截一帧，彩带正好飘过又会认不出来
                        shown = self._until(lambda image: self._can_leave_result(self.see.look(image)), 25.0)
                        look = self._look() if shown is None else self.see.look(shown)
                        self._note_standing(look)
                        if not self._press("finish", look, "离开结算"):
                            self._leave_unread_result(look)
                elif look.screen_id == "reward":
                    self._press_blank(look)
                elif look.screen_id:
                    return
            except LookAgain:
                pass
            except (Uncalibrated, ValueError) as error:
                self._help(str(error))
            self._pause(2.0)
            look = self._look()
        if look.screen_id in {"result", "result_sum", "reward"}:
            self._help("结算画面没能退出来")

    def _leave_unread_result(self, look: Look) -> None:
        """等够了还是读不出按钮上的字（多半是彩带一直飘着）：画面已经确认是结算页，按钮就在那块地方，直接点。"""

        if look.screen_id not in {"result", "result_sum"} or find_in_lines(look.lines, _BLANK_TEXT):
            self._press_blank(look)
            return
        x, y, width, height = (float(value) for value in self.see.require("buttons", "finish", by_text=True)["region"].split())
        size = look.size
        self.device.click(round((x + width / 2) * size[0]), round((y + height / 2) * size[1]), "离开结算（字没认出来，按位置点）")

    def _result_lines(self, look: Look, region: str) -> list[Any]:
        return self.see.lines_in(look, region) if region in self.see.ui["regions"] else []

    def _note_standing(self, look: Look) -> None:
        """结算第一页：打完剩多少生命、现在是什么职级。最后一战扣的生命和刚升的职级只有这里看得到。"""

        if look.screen_id != "result":
            return
        left = re.search(r"\d+", " ".join(line.text for line in self._result_lines(look, "result_hp")))
        if left:
            self.summary.hp = int(left.group())
        rank = "".join(line.text for line in self._result_lines(look, "result_standing"))
        if rank and any(re.search(r"职级晋升\s*\+\s*[1-9]", line.text) for line in look.lines):
            self._standing.setdefault("rank", []).append(rank)
            self.device.metric("chess_promoted", "职级提升到", rank)

    def _can_leave_result(self, look: Look) -> bool:
        return self.see.find_button(look, "finish") is not None or bool(find_in_lines(look.lines, _BLANK_TEXT))

    def _note_gains(self, look: Look) -> None:
        """结算页左边一栏：打的是哪种模式和难度，拿了多少积分、晋升点。"""

        if look.screen_id != "result_sum":
            return
        if rank := " ".join(line.text for line in sorted(self.see.lines_in(look, "result_rank"), key=lambda item: item.box.x)):
            self.device.metric("chess_rank", "结算页写的模式和难度", rank)
        rows = self.see.lines_in(look, "result_gains")
        for line in rows:
            # 名字和数字各在一头，按同一行配对
            value = next((item.text for item in rows if item.box.x > line.box.x and abs(item.box.y - line.box.y) < line.box.height / 2), "")
            if re.fullmatch(r"\d+(\+\d+)?", value) and re.search(r"[^\d+]", line.text):
                self.device.metric(f"chess_gain_{line.text}", f"结算：{line.text}", value)


def _same_text(left: str, right: str) -> bool:
    """同一段文字两次认出来会差一两个字。"""

    a, b = clean_name(left), clean_name(right)
    return bool(a) and difflib.SequenceMatcher(None, a, b).ratio() >= 0.85


def split_exp(text: str, need: int | None) -> tuple[int, int] | None:
    """「26/36」的斜杠常被认成 1：找唯一说得通的切法，知道这一级要多少时必须对得上。"""

    digits = re.sub(r"\s", "", text)
    if not re.fullmatch(r"\d{3,7}", digits):
        return None
    cuts = [(digits[:at], digits[at + 1 :]) for at in range(1, len(digits) - 1) if digits[at] == "1"]
    pairs = [(int(a), int(b)) for a, b in cuts if (a == "0" or a[0] != "0") and b[0] != "0" and int(a) < int(b)]
    exact = [pair for pair in pairs if pair[1] == need]
    pairs = exact or pairs
    return pairs[0] if len(pairs) == 1 else None


def _slot_name(slot: Slot) -> str:
    return f"{_AREA_NAMES[slot.area]}第 {slot.index + 1} 格"


def find_orbs(see: Perception, frame: np.ndarray) -> list[tuple[int, int]]:
    """在掉落区里找一颗颗圆形的战利品，返回中心点（从左到右）。"""

    import cv2

    from gamesight.vision.ocr import parse_region

    height, width = frame.shape[:2]
    area = parse_region(see.item("regions", "orbs")["box"], (width, height))
    assert area is not None
    crop = np.ascontiguousarray(frame[area.y : area.y + area.height, area.x : area.x + area.width, :3])
    gray = cv2.GaussianBlur(cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY), (5, 5), 0)
    low, high = round(height * 0.012), round(height * 0.04)
    circles = cv2.HoughCircles(gray, cv2.HOUGH_GRADIENT, 1.2, low * 2, param1=120, param2=32, minRadius=low, maxRadius=high)
    if circles is None:
        return []
    return sorted((area.x + round(float(x)), area.y + round(float(y))) for x, y, _r in circles.reshape(-1, 3))
