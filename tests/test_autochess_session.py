"""自走棋的读画面、执行和求助：用模拟对局画出假画面，走完整的「看 → 决定 → 点 → 核对」。"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import shutil
from threading import Event
from types import SimpleNamespace
import zlib

import numpy as np
import pytest

from gamesight.autochess import calibrate
from gamesight.autochess.choices import hp_loss, score_options, unsure_why
from gamesight.autochess.guides import UNKNOWN_UNIT, GuideReader, GuideStore
from gamesight.autochess.links import LinkStore, LinkTask
from gamesight.autochess.memory import MatchMemory
from gamesight.autochess.models import Action, GameState, Slot, Unit
from gamesight.autochess.perception import Perception, Reading
from gamesight.autochess.profile import load_profile
from gamesight.autochess.session import ChessSession, ChessStuck, LookAgain, Options, Stopped, split_exp
from gamesight.autochess.simulator import ASSUMED, Simulation
from gamesight.autochess.step import RunnerDevice, chess_place, execute_auto_chess
from gamesight.core.contracts import Rect
from gamesight.core.recovery import GameInterrupted
from gamesight.core.script_runner import ScriptRunner
from gamesight.input.quiet import InputInterrupted, InputWaitTimeout
from gamesight.vision.ocr import TextLine
from gamesight.vision.screens import parse_rules

FOLDER = Path(__file__).parents[1] / "workspace" / "games" / "starrail" / "autochess"
WIDTH, HEIGHT = 1600, 900


def _profile(calibrated: bool = True):
    profile = load_profile(FOLDER)
    for item in calibrate.entries(profile.ui).values():
        item["calibrated"] = calibrated
    # 假画面里没有这两样
    profile.ui["regions"]["orbs"]["calibrated"] = False
    profile.ui["regions"]["free_refresh"]["calibrated"] = False
    return profile


def _uncalibrated_copy(folder: Path) -> Path:
    shutil.copytree(FOLDER, folder)
    (folder / "ui.json").write_text(calibrate.dump_ui(_profile(calibrated=False).ui), encoding="utf-8")
    return folder


class PlainPerception(Perception):
    """替身 OCR 按整帧坐标给文字，不看像素，所以不放大小块。"""

    _read_tight = Perception.read_lines


GUIDES = {
    "【没见过的】谁都不认识": {"front": ["甲甲甲", "乙乙乙"], "back": ["丙丙丙"]},
    "【7追击2小小巨人】K！O！": {"front": ["飞霄", "托帕", "知更鸟", "缇宝"], "back": ["不死途", "三月七", "砂金", "藿藿"]},
    "【1巡海游侠6击破】流萤主C": {"front": ["流萤", "花火", "雪衣", "波提欧"], "back": ["忘归人", "大丽花", "刻律德菈", "白露", "不死途"]},
}
LIKES = ("99.9K", "12.2K", "1.7万")


class FakeGame:
    """按 ui.json 的位置把模拟对局画成画面，再把点击、拖动翻译回对局动作。"""

    def __init__(self, profile, seed: int = 1, difficulty: float = 0.3, nodes: int = 99) -> None:
        self.profile = profile
        self.sim = Simulation(profile, seed, difficulty)
        self.screen = "environment"
        self.detail: Slot | None = None
        self.lines: list[TextLine] = []
        self.now = 0.0
        self.step = 0
        self.nodes = nodes
        self.battle_frames = 0
        self.answers: list[str] = []
        self.asked: list[str] = []
        self.metrics: dict[str, object] = {}
        self.interrupt_next = 0
        self.ignore_input = False
        self.actions = 0
        self.keys: list[str] = []
        self.forbidden_name = ""
        self.popular = False
        self.link_tab, self.links_done = "阵营", {"云上五骁"}
        self.points, self.unfinished = "0/18000", ""  # unfinished：没打完那局的标题
        self.running = "标准博弈 1-1"
        self.show_cost = False
        self.new_auras, self.aura_gold, self.aura_cost = [], 21, 1  # 刷新光环会换成的、选光环页面上的金币
        self.auras, self.aura, self.protagonist = (), "", ""  # 还要选主角时的光环、选中的光环、放上去的人
        self.recruits = ["飞霄", "流萤", "托帕"]
        self.items = {"电磁弹射器": "使装备者的战技伤害提高 20%", "物质分解液": "攻击后使敌方防御力降低 15%"}
        self.opened: list[str] = []
        self.taken = ""
        self.item_shown, self.item_covers, self.item_broken = "", True, False
        self.full: set[str] = set()  # 身上穿满了、再给也穿不上的人
        self.useless_items = 0  # 最上面几件不是能穿的
        self.locked = False  # 点过出战又重进：商店打不开，角色不能卖
        self.pet = False  # 后台最右边多一只佩佩，占一个上场人数
        self.twin = False  # 后台最左边多一个召唤出来的分身，整排往右挪
        self.tools: list[str] = []  # 装备栏上面那排道具，从右往左
        self.stripped: list[str] = []
        self.stubborn, self.furnace_tries = False, 0  # 冶金炉对那件装备没用
        self.tool_shown = ""
        self.tools_read: list[str] = []
        self.gifted = ""  # 好运令牌用在了谁身上
        self.aura_owners: list[str] = []  # 已经有主角光环的人，再给会弹提示
        self.mode, self.locked = "标准", ""
        self.level, self.applied = 40, ""
        self.guide_moves, self.guide_toast = False, True  # 真游戏里应用后这一条挪到最上面，翻开的这一屏看不到它
        self.after_result = "after"
        self.place = ""  # 掉到局外时：title 或 left
        self.guide, self.card = "", None  # 正在看的攻略、点开的头像
        self.misread: set[str] = set()
        self.sim.state.plane, self.sim.state.node = 1, 1
        self.see = PlainPerception(profile, reader=self)

    # 替身 OCR：返回这一帧里落在区域内的文字
    def read(self, frame, *, region: Rect | None = None, lang: str = ""):
        def inside(box: Rect) -> bool:
            x, y = box.x + box.width / 2, box.y + box.height / 2
            return region is None or (region.x <= x < region.x + region.width and region.y <= y < region.y + region.height)

        return [line for line in self.lines if inside(line.box)]

    def _write(self, text: str, box: str) -> None:
        x, y, w, h = (float(value) for value in box.split())
        cx, cy = (x + w / 2) * WIDTH, (y + h / 2) * HEIGHT
        self.lines.append(TextLine(text, 0.99, Rect(round(cx) - 10, round(cy) - 6, 20, 12), ()))

    def _paint(self, frame, group: str, index: int, key: str) -> None:
        box = self.see.slot_box(group, index, (WIDTH, HEIGHT), frame)
        rng = np.random.default_rng(zlib.crc32(key.encode()))
        blocks = rng.integers(0, 255, (12, 10, 3), dtype=np.uint8)
        rows = np.minimum(np.arange(box.height) * 12 // box.height, 11)
        columns = np.minimum(np.arange(box.width) * 10 // box.width, 9)
        frame[box.y : box.y + box.height, box.x : box.x + box.width] = blocks[np.ix_(rows, columns)]

    def frame(self) -> np.ndarray:
        ui, state = self.profile.ui, self.sim.state
        frame = np.full((HEIGHT, WIDTH, 3), 40, dtype=np.uint8)
        self.lines = []
        regions, buttons = ui["regions"], ui["buttons"]
        if self.screen == "battle":
            self.battle_frames -= 1
            if self.battle_frames < 0:
                self._after_battle()
                return self.frame()
            self._write(f"{state.plane}-{state.node} 进度{self.battle_frames}", regions["battle_top"]["box"])
            self._write("伤害", "0.92 0.19 0.04 0.02")
        elif self.screen == "environment":
            self._write("投资环境", "0.40 0.02 0.20 0.06")
            for index, text in enumerate(("失去 10 点生命", "获得 6 金币", "随机装备")):
                self._write(text, f"{0.15 + 0.3 * index} 0.40 0.10 0.10")
        elif self.screen == "recruit":
            self._write("3费聘用书", "0.4700 0.0400 0.1200 0.0300")
            self._write("请选择1个", "0.4700 0.0800 0.1200 0.0250")
            for index, name in enumerate(self.recruits):
                for row, text in enumerate((*self.profile.units[name].bonds[-2:], name)):
                    self._write(text, f"{0.25 + 0.15 * index} {0.27 + 0.032 * row} 0.08 0.02")
        elif self.screen == "armory":
            if self.item_shown and self.item_covers:
                self._write(self.item_shown, "0.45 0.30 0.10 0.03")
            else:
                self._write("请选择1个", "0.4700 0.0800 0.1200 0.0250")
                for index, name in enumerate(self.items):
                    self._write(name, f"{0.25 + 0.15 * index} 0.30 0.12 0.02")
                    self._write("查看详情", f"{0.25 + 0.15 * index} 0.352 0.12 0.02")
            if self.item_shown:
                self._write("进阶装备", "0.45 0.35 0.10 0.02")
                self._write(self.items[self.item_shown], "0.45 0.45 0.10 0.02")
        elif self.screen == "luck_token":
            self._write("好运令牌", "0.4900 0.0250 0.0800 0.0250")
            self._write("请选择1个", "0.4900 0.0600 0.0800 0.0250")
            for index, name in enumerate(self.items):
                self._write(name, f"{0.25 + 0.15 * index} 0.28 0.12 0.02")
        elif self.screen == "rank_up":
            self._write("职级提升", "0.45 0.16 0.10 0.04")
            self._write("投资大师1", "0.46 0.70 0.08 0.03")
            self._write("下一步", "0.48 0.86 0.04 0.03")
        elif self.screen == "result":
            self._write("挑战成功", "0.43 0.19 0.14 0.06")
            self._write("对局评价", "0.47 0.33 0.06 0.03")
            self._write("下一步", "0.46 0.81 0.08 0.03")
        elif self.screen == "guide":
            self._write("攻略", "0.05 0.06 0.05 0.03")
            self._write("热门攻略", "0.36 0.10 0.08 0.03")
            self._write("热门标签", "0.18 0.165 0.08 0.02")
            if self.guide_moves and self.applied and self.guide_toast:
                self._write("已应用当前攻略", "0.46 0.20 0.09 0.02")
            for index, title in enumerate(GUIDES):
                if self.guide_moves and title == self.applied:
                    continue
                y = 0.24 + 0.21 * index
                self._write(title, f"0.10 {y} 0.20 0.02")
                self._write("7级搜牌", f"0.40 {y} 0.06 0.02")
                self._write(LIKES[index], f"0.92 {y} 0.04 0.02")
                self._write("V4.7", f"0.03 {y + 0.04} 0.03 0.02")
                self._write("应用中" if title == self.applied else "应用攻略", f"0.90 {y + 0.11} 0.06 0.02")
        elif self.screen == "leave":
            self._write("是否中断挑战并保存当前进度", "0.44 0.37 0.06 0.02")
            self._write("暂时离开", buttons["leave_for_now"]["region"])
        elif self.screen == "guide_detail":
            self._write("攻略详情", "0.06 0.06 0.08 0.03")
            for area, names in GUIDES[self.guide].items():
                for index, name in enumerate(names):
                    self._paint(frame, f"guide_{area}", index, name)
            if self.card:
                self._guide_card(*self.card)
        elif self.screen == "lobby":
            self._write("开始「货币战争」", buttons["begin"]["region"])
            self._write("数据银行", "0.75 0.50 0.08 0.06")
            self._write(self.points, regions["points"]["box"])
        elif self.screen == "links":
            self._write("阵营羁绊", "0.36 0.12 0.08 0.03")
            self._write("流派羁绊", "0.56 0.12 0.08 0.03")
            name = {"阵营": "云上五骁", "流派": "反击"}[self.link_tab]
            self._write(name, "0.32 0.44 0.08 0.03")
            for row, text in enumerate(("激活2", "激活4")):
                y = 0.531 + 0.075 * row
                self._write(text + name, f"0.29 {y - 0.01} 0.04 0.02")
                if name in self.links_done:
                    continue
                x, top = round(0.37 * WIDTH), round((y - 0.03) * HEIGHT)
                frame[top : top + 50, x : x + 70] = 185
        elif self.screen == "modes":
            self._write("标准博弈", buttons["pick_standard"]["region"])
            self._write("超频博弈", buttons["pick_overclock"]["region"])
            self._write("A5 紫金9", regions["rank"]["box"])
            self._write(self.unfinished or f"{self.mode}博弈", regions["mode_title"]["box"])
            if self.unfinished:
                self._write("继续进度", buttons["resume"]["region"])
            else:
                self._write("触发晋升赛", "0.80 0.80 0.10 0.04")
                self._write(f"进入{self.mode}博弈", buttons["enter_standard"]["region"])
        elif self.screen == "difficulty":
            self._write("开始对局", buttons["start"]["region"])
            self._write("当前职级难度效果", "0.40 0.28 0.10 0.03")
            self._write(f"{self.mode}博弈", regions["mode_badge"]["box"])
            self._write(str(self.level), regions["enemy_difficulty"]["box"])
            if self.level < 40:
                self._write("返回最高职级", buttons["highest"]["region"])
        elif self.screen == "protagonist":
            self._write("选择一个角色获得主角光环", "0.40 0.07 0.20 0.03")
            for index, text in enumerate(self.auras):
                self._write(text, f"{0.15 + 0.55 * index} 0.40 0.10 0.10")
            if self.new_auras:
                self._write(f"{'1 ' if self.aura_cost else '免费'}刷新还剩{len(self.new_auras)}次", "0.45 0.11 0.10 0.03")
                self._write(str(self.aura_gold), regions["protagonist_gold"]["box"])
            if not self.protagonist:
                self._write("尚未选择角色作为主角", regions["protagonist_hint"]["box"])
            self._write("确认", buttons["confirm_protagonist"]["region"])
            self._write("返回备战界面", buttons["back_to_prep"]["region"])
        elif self.screen == "prep_aura":
            self._write("返回主角选择", "0.88 0.045 0.08 0.03")
            self._write(f"{state.plane}-{state.node}", regions["stage"]["box"])
            for slot, unit in ((slot, unit) for area in ("front", "back") for slot, unit in state.slots(area)):
                self._paint(frame, slot.area, slot.index, f"{unit.name}{unit.star}{unit.items}")
            if self.card:
                self._board_card(state.at(Slot(*self.card)))
            self._write("商店", buttons["open_shop"]["region"])
            self._write("2", regions["detail_cost"]["box"])  # 装备追踪的数量，正好在详情里费用的位置
            self._write("选择主角", buttons["protagonist"]["region"])
        elif self.screen == "aura_swap":
            self._write("是否替换该角色原有光环？", "0.42 0.45 0.16 0.04")
            self._write("取消", buttons["keep_aura"]["region"])
            self._write("确认", buttons["swap_aura"]["region"])
        elif self.screen == "nowhere":
            self._write("没见过的界面", "0.40 0.40 0.20 0.10")
        elif self.screen == "payment":
            self._write("星琼不足", "0.40 0.40 0.20 0.10")
        elif self.screen in {"prep", "shop"}:
            for name, text in {
                "stage" if self.screen == "prep" else "stage_shop": f"{state.plane}-{state.node}", "gold": str(state.gold), "level": f"等级{state.level}",
                "exp": f"{state.exp}/{state.exp_need or 1}", "streak": str(state.streak),
            }.items():  # fmt: skip
                if self.detail is not None and name == "gold":
                    continue  # 详情面板盖住了金币
                self._write(text, regions[name]["box"])
            for index, unit in enumerate(state.bench):
                if unit:
                    self._paint(frame, "bench", index, f"{unit.name}{unit.star}{unit.items}")
            for index in range(min(len(ui["slots"]["items"]["centers"]), state.spare_items)):
                self._paint(frame, "items", index, f"item{state.spare_items}{index}")
            if self.screen == "prep":
                self._prep(frame)
            else:
                self._write("收起", buttons["close_shop"]["region"])
                self._write("刷新", "0.83 0.42 0.05 0.04")
                if state.free_refresh:
                    self._write("0", regions["refresh_cost"]["box"])
                elif self.show_cost:
                    self._write(str(state.refresh_cost or 2), regions["refresh_cost"]["box"])
                self._write("购买经验", buttons["buy_exp"]["region"])
                self._shop(frame)
        return frame

    def _wear(self, frame) -> None:
        rule = self.profile.ui["worn"]
        tall, pitch = round(rule["height"] * HEIGHT), round(rule["pitch"] * HEIGHT)
        for slot, unit in self.sim.state.slots():
            x, y = self.see.slot_center(slot.area, slot.index, (WIDTH, HEIGHT), frame)
            y, half = y + round(rule["below"][slot.area] * HEIGHT), unit.items * pitch // 2
            frame[y : y + tall // 2, x - half : x + half] = 230

    def _prep(self, frame) -> None:
        regions, buttons, state = self.profile.ui["regions"], self.profile.ui["buttons"], self.sim.state
        if self.twin:
            x, y, w, h = (float(value) for value in self.profile.ui["slots"]["back"]["moved"]["probe"].split())
            frame[round(y * HEIGHT) : round((y + h) * HEIGHT), round(x * WIDTH) : round((x + w / 2) * WIDTH)] = 220
        if self.pet:
            x, y, w, h = (float(value) for value in self.profile.ui["slots"]["back"]["moved"]["guests"][self.pet - 1]["box"].split())
            left, middle, right = (round((x + w * part) * WIDTH) for part in (0, 0.6, 1))
            frame[round(y * HEIGHT) : round((y + h) * HEIGHT), left:right] = 60
            frame[round((y + h * 0.1) * HEIGHT) : round((y + h * 0.7) * HEIGHT), left:middle] = 220
            frame[round((y + h * 0.1) * HEIGHT) : round((y + h * 0.6) * HEIGHT), middle:right] = np.random.default_rng(1).integers(0, 2, (round((y + h * 0.6) * HEIGHT) - round((y + h * 0.1) * HEIGHT), 1, 3)) * 220
        for index, name in enumerate(self.tools):
            self._paint(frame, "tools", index, name)
        if self.tool_shown:
            self._write(self.tool_shown, regions["tool_name"]["box"])
        self._write(str(state.hp), regions["hp"]["box"])
        self._write(f"{state.fielded + self.pet}/{state.capacity + self.pet}", regions["team"]["box"])
        self._write("首领" if state.last_node_of_plane else "战斗", regions["node_kind"]["box"])
        for area in ("front", "back"):
            for index, unit in enumerate(state.area(area)):
                if unit:
                    self._paint(frame, area, index, f"{unit.name}{unit.star}{unit.items}")
        self._wear(frame)
        if self.detail is None:
            self._write("商店", buttons["open_shop"]["region"])
            if self.auras:
                self._write("选择主角", buttons["protagonist"]["region"])
            else:
                self._write("出战", buttons["fight"]["region"])
            return
        unit = state.at(self.detail)
        assert unit is not None
        words = {"front": "前台", "back": "后台", "both": "前后台", "": "？"}
        self._write(*(("推荐", "0.7720 0.7760 0.0290 0.0310") if self.locked else ("详情", "0.74 0.82 0.06 0.06")))
        self._write(unit.name, regions["detail_name"]["box"])
        self._write(str(unit.info.cost), regions["detail_cost"]["box"])
        self._write(words[unit.info.position], regions["detail_position"]["box"])
        self._write(" ".join(unit.info.bonds), regions["detail_bonds"]["box"])
        if not self.locked:
            self._write(f"+{self.profile.sell_price(unit.info.cost, unit.star)} 出售", regions["detail_sell"]["box"])

    def _guide_card(self, area: str, index: int) -> None:
        layout, name = self.profile.ui["guide_card"], GUIDES[self.guide][area][index]
        info, left = self.profile.units.get(name), 0.3

        def put(text: str, key: str) -> None:
            x, y, w, h = (float(value) for value in layout[key].split())
            self._write(text, f"{left + x} {y} {w} {h}")

        put("糊掉了" if name in self.misread else name, "name")
        put(str(info.cost if info else 9), "cost")
        for bond in info.bonds if info and name not in self.misread else ():
            put(bond, "bonds")
        right = round((left + float(layout["position_right"]) + 2 * float(layout["char_width"])) * WIDTH)
        self.lines.append(TextLine("前台", 0.99, Rect(right - 30, round(0.12 * HEIGHT), 30, 12), ()))

    def _board_card(self, unit) -> None:
        layout = self.profile.ui["guide_card"]
        for text, key in ((unit.name, "name"), (str(unit.info.cost), "cost"), *((bond, "bonds") for bond in unit.info.bonds)):
            x, y, w, h = (float(value) for value in layout[key].split())
            self._write(text, f"{0.7 + x} {y + 0.15} {w} {h}")
        right = round((0.7 + float(layout["position_right"]) + 2 * float(layout["char_width"])) * WIDTH)
        self.lines.append(TextLine("前台", 0.99, Rect(right - 30, round(0.275 * HEIGHT) - 6, 30, 12), ()))

    def _shop(self, frame) -> None:
        entry = self.profile.ui["slots"]["shop"]
        for index, info in enumerate(self.sim.state.shop):
            if info is None:
                continue
            box = self.see.slot_box("shop", index, (WIDTH, HEIGHT))

            def put(text: str, key: str, box: Rect = box) -> None:
                x, y, w, h = (float(value) for value in entry[key].split())
                cx, cy = box.x + (x + w / 2) * box.width, box.y + (y + h / 2) * box.height
                self.lines.append(TextLine(text, 0.99, Rect(round(cx) - 4, round(cy) - 4, 8, 8), ()))

            put(info.name, "name")
            put(str(info.cost), "cost")
            for bond in info.bonds:
                put(bond, "bonds")
            if info.trial:
                put("试用", "trial")
            for key, area in (("position_top", "front"), ("position_bottom", "back")):
                if info.position in {area, "both"}:
                    x, y = (float(value) for value in entry[key].split())
                    cx, cy = round(box.x + x * box.width), round(box.y + y * box.height)
                    frame[cy - 6 : cy + 7, cx - 6 : cx + 7] = 250

    # ---- 键鼠 ----

    def _slot_at(self, x: int, y: int) -> tuple[str, int] | None:
        groups = {"shop": ("shop", "bench", "items"), "guide_detail": ("guide_front", "guide_back")}.get(
            self.screen, ("front", "back", "bench", "items", "tools")
        )
        for group in groups:
            for index in range(self.see.slot_count(group)):
                box = self.see.slot_box(group, index, (WIDTH, HEIGHT), self.frame() if self.twin or self.pet else None)
                if box.x <= x < box.x + box.width and box.y <= y < box.y + box.height:
                    return group, index
        return None

    def _input(self) -> bool:
        if self.interrupt_next:
            self.interrupt_next -= 1
            raise LookAgain("用户动了鼠标")
        self.actions += 1
        return not self.ignore_input

    def click(self, x: int, y: int, reason: str) -> None:
        if not self._input():
            return
        hit = self._text_at(x, y)
        slot = self._slot_at(x, y) if self.screen in {"prep", "shop"} else None
        if self.detail is not None:
            if "出售" in hit:
                self.sim.apply(Action("sell", source=self.detail))
            self.detail = None
        elif self.tool_shown:
            self.tool_shown = ""
        elif slot and slot[0] == "tools":
            if slot[1] < len(self.tools):
                self.tool_shown = self.tools[slot[1]]
                self.tools_read.append(self.tool_shown)
        elif self.screen == "luck_token":
            assert hit in self.items
            self.taken, self.screen = hit, "prep"
            self.sim.state.spare_items += 1
        elif self.screen == "recruit":
            self.taken, self.screen = self.recruits[round((x / WIDTH - 0.29) / 0.15)], "prep"
        elif self.screen == "armory":
            assert not self.item_shown, "详情还开着就点了"
            if hit == "查看详情":
                name = list(self.items)[round((x / WIDTH - 0.31) / 0.15)]
                self.opened.append(name)
                self.item_shown = "" if self.item_broken else name
            elif hit in self.items:
                self.taken, self.screen = hit, "prep"
        elif self.screen == "guide":
            if hit == "应用攻略":
                self.applied = list(GUIDES)[int((y / HEIGHT - 0.24) / 0.21)]
            elif hit == "热门标签":
                self.popular = True
            elif hit in GUIDES:
                self.guide, self.screen = hit, "guide_detail"
            else:
                self.screen = "prep"
        elif self.screen == "guide_detail":
            spot = self._slot_at(x, y)
            if self.card or y > HEIGHT * 0.9:
                self.card = None
            elif spot:
                self.card = spot[0].removeprefix("guide_"), spot[1]
                assert spot[1] < len(GUIDES[self.guide][self.card[0]])
            else:
                self.screen = "guide"
        elif self.screen == "prep_aura" and y > HEIGHT * 0.1 and (self.card or not hit):
            self.card = None if self.card else self._slot_at(x, y)
        elif self.screen in {"prep", "prep_aura"} and y < HEIGHT * 0.1:
            self.screen = "guide" if x > WIDTH / 2 else "leave"
        elif self.screen == "leave":
            assert hit == "暂时离开"
            self.screen, self.unfinished = "modes", self.running
        elif hit == "选择主角":
            self.screen = "protagonist"
        elif hit == "返回备战界面":
            self.screen = "prep_aura"
        elif self.screen == "protagonist" and self.new_auras and not hit and abs(y / HEIGHT - 0.716) < 0.01:
            auras, self.aura_gold = list(self.auras), self.aura_gold - self.aura_cost
            auras[x > WIDTH / 2] = self.new_auras.pop(0)
            self.auras = tuple(auras)
        elif self.screen == "protagonist" and hit in self.auras:
            self.aura = hit
        elif self.screen == "protagonist" and hit == "确认":
            if self.aura and self.protagonist in self.aura_owners:
                self.screen = "aura_swap"
            elif self.aura and self.protagonist:
                self.screen, self.auras = "prep", ()
                self.aura_owners.append(self.protagonist)
        elif self.screen == "aura_swap":
            self.screen = "protagonist" if hit == "取消" else "prep"
            if hit == "确认":
                self.auras = ()
        elif hit == "商店":
            self.screen = "shop"
        elif hit == "收起":
            self.screen = "prep"
        elif hit == "刷新":
            self.sim.apply(Action("refresh"))
        elif hit == "购买经验":
            self.sim.apply(Action("buy_exp"))
        elif hit == "出战":
            self.screen, self.battle_frames = "battle", 3
        elif self.screen == "links":
            self.link_tab = hit[:2]
        elif self.screen == "lobby" and not hit:
            self.screen, self.link_tab = "links", "阵营"
        elif self.screen == "lobby":
            assert hit.startswith("开始")
            self.screen = "modes"
        elif self.screen == "modes":
            assert "晋升赛" not in hit
            if hit == "继续进度":
                self.screen = "prep"
            elif hit.startswith("进入"):
                self.screen = "difficulty"
            elif hit in {"标准博弈", "超频博弈"} and hit != self.locked:
                self.mode = hit[:2]
        elif self.screen == "difficulty":
            if hit == "开始对局":
                self.screen = "environment"
            else:
                self.level = 40 if hit == "返回最高职级" else max(6, self.level - 1)
        elif self.screen == "environment":
            assert "6 金币" in hit
            self.sim.state.gold += 6
            self.screen = "prep"
        elif self.screen == "result":
            assert hit == "下一步"
            self.screen = self.after_result
        elif slot and slot[0] == "shop":
            self.sim.apply(Action("buy", index=slot[1]))
        elif slot and self.screen == "prep" and slot[0] != "items" and self.sim.state.at(Slot(*slot)):
            self.detail = Slot(*slot)

    def _text_at(self, x: int, y: int) -> str:
        for line in self.lines:
            if line.box.x <= x <= line.box.x + line.box.width and line.box.y <= y <= line.box.y + line.box.height:
                return line.text
        return ""

    def drag(self, start, end, reason: str) -> None:
        if not self._input():
            return
        if self.screen in {"guide", "links"}:
            return  # 列表就三条，翻不动
        if self.screen == "protagonist":
            for area, unit in ((slot, unit) for name in ("front", "back") for slot, unit in self.sim.state.slots(name)):
                if self.see.slot_center(f"protagonist_{area.area}", area.index, (WIDTH, HEIGHT)) == start:
                    self.protagonist = unit.name
            return
        source, target = self._slot_at(*start), self._slot_at(*end)
        assert source and target
        if source[0] == "tools":
            name = self.tools[source[1]]
            if name == "好运令牌":
                self.gifted, self.screen = self.sim.state.at(Slot(*target)).name, "luck_token"
            elif name == "拆装扳手":
                unit = self.sim.state.at(Slot(*target))
                self.stripped.append(unit.name)
                self.sim.state.spare_items += unit.items
                self.sim.state.put(Slot(*target), Unit(unit.info, unit.star, 0))
            elif self.stubborn:
                self.furnace_tries += 1
                return
            else:
                assert name == "冶金炉" and target[0] == "items" and target[1] < self.useless_items
                self.useless_items -= 1
                self.sim.state.spare_items += 0
            self.tools.pop(source[1])
        elif source[0] == "items":
            unit = self.sim.state.at(Slot(*target))
            if unit and unit.name not in self.full and source[1] >= self.useless_items:
                self.sim.apply(Action("equip", index=source[1], target=Slot(*target)))
        else:
            self.sim.apply(Action("move", source=Slot(*source), target=Slot(*target)))

    def _after_battle(self) -> None:
        state = self.sim.state
        self.sim.fight(self.step, state.last_node_of_plane)
        self.step += 1
        self.sim.roll()
        if state.hp <= 0 or self.step >= self.nodes or (state.last_node_of_plane and state.plane == 3):
            self.screen = "result"
            return
        if state.last_node_of_plane:
            state.plane, state.node = state.plane + 1, 1
        else:
            state.node += 1
        state.last_node_of_plane = state.node == ASSUMED["nodes"][state.plane]
        self.screen = "prep"

    # ---- 其他 ----

    def key(self, name: str, reason: str) -> None:
        self.keys.append(name)

    def steps(self, steps) -> None:
        self.keys += list(steps)
        if any("Esc" in step for step in steps) and self.screen == "armory":
            assert self.item_shown, "详情没开着，按 Esc 会叫出别的菜单"
            self.item_shown = ""
        elif any("Esc" in step for step in steps) and self.screen in {"links", "modes"}:
            self.screen = "lobby"

    def ask(self, reason: str) -> str:
        self.asked.append(reason)
        return self.answers.pop(0) if self.answers else "unavailable"

    def ask_choice(self, reason: str, options: list[str], seconds: float) -> tuple[str, int, str, str]:
        assert seconds > 0
        self.asked.append(reason)
        answer = self.answers.pop(0) if self.answers else "unavailable"
        return ("continue", int(answer), "agent", "听我的") if answer.isdigit() else (answer, 0, "", "")

    def metric(self, key, label, value, unit="") -> None:
        self.metrics[key] = value

    def wait(self, seconds: float) -> bool:
        self.now += max(0.05, seconds)
        return True

    def clock(self) -> float:
        return self.now

    def outside(self, look) -> str:
        return self.place

    def forbidden(self, look) -> str:
        return self.forbidden_name


def _session(game: FakeGame, memory: MatchMemory | None = None, **options) -> ChessSession:
    return ChessSession(game.profile, game, game.see, Options(**options), memory=memory)


def test_plays_a_whole_game_through_the_screen() -> None:
    game = FakeGame(_profile())
    summary = _session(game).run()
    assert game.asked == []
    assert (summary.games, summary.wins) == (1, 1)
    assert summary.fights == game.step
    assert game.metrics["chess_games"] == 1 and game.metrics["chess_reached"] == f"3-{ASSUMED['nodes'][3]}"


def test_reads_guides_from_the_game_and_follows_the_best_one(tmp_path: Path) -> None:
    game, store = FakeGame(_profile(), nodes=2), GuideStore(tmp_path / "guides.json")
    session = ChessSession(game.profile, game, game.see, Options(), store)
    session.run()
    # 热度最高的那套一个角色都不认识，不用它
    assert game.applied in list(GUIDES)[1:] and session.planner.followed.title == game.applied
    guide = store.find(game.applied)
    assert guide is not None
    expected = GUIDES[game.applied]
    assert [unit["name"] for unit in guide["units"] if unit["area"] == "front"] == expected["front"]
    assert [unit["name"] for unit in guide["units"] if unit["area"] == "back"] == expected["back"]
    assert guide["roll_level"] == 7 and guide["likes"] in {12200, 17000}
    assert game.applied in str(game.metrics["chess_guide"])

    # 存下来了，下一局不用再点头像
    again = FakeGame(_profile(), nodes=1)
    session = ChessSession(again.profile, again, again.see, Options(), GuideStore(tmp_path / "guides.json"))
    session.run()
    assert again.guide == "【没见过的】谁都不认识" or not again.guide
    assert session.planner.followed is not None
    store.open("别的版本")
    assert store.guides == []


def test_a_star_up_is_noticed_though_the_portrait_barely_changes() -> None:
    game = FakeGame(_profile())
    session, slot = _session(game), Slot("bench", 0)
    box = game.see.slot_box("bench", 0, (WIDTH, HEIGHT))
    x, y, step = box.x + box.width / 2, box.y + box.height * 0.86, box.width * 30 / 140

    def frame(stars: int):
        image = np.full((HEIGHT, WIDTH, 3), 90, dtype=np.uint8)
        for index in range(stars):
            left = round(x + (index - (stars - 1) / 2) * step)
            image[round(y) - 5 : round(y) + 6, left - 4 : left + 5] = (120, 220, 255)
        return image

    assert [game.see.slot_stars(frame(count), "bench", 0) for count in range(5)] == [None, 1, 2, 3, 4]
    unit = Unit(game.profile.units["飞霄"], 1)
    session._board[slot] = session._known(frame(1), slot, unit)
    assert game.see.same_signature(game.see.signature(frame(1), "bench", 0), game.see.signature(frame(2), "bench", 0))
    assert session._recall(frame(1), slot) is unit and session._recall(frame(2), slot) is None


def test_too_many_unknown_units_means_another_guide() -> None:
    game = FakeGame(_profile(), nodes=1)
    game.misread = set(GUIDES["【1巡海游侠6击破】流萤主C"]["back"][:2])
    session = _session(game)
    session.run()
    assert game.applied == "【7追击2小小巨人】K！O！"
    guide = session._guides.store.find("【1巡海游侠6击破】流萤主C")
    assert [unit["name"] for unit in guide["units"]].count(UNKNOWN_UNIT) == 2
    assert next(unit for unit in guide["units"] if unit["name"] == "流萤")["carry"]


def test_stored_lineups_are_used_only_when_no_guide_can_be_read() -> None:
    game = FakeGame(_profile(), nodes=1)
    game.misread = {name for guide in GUIDES.values() for names in guide.values() for name in names}
    session = _session(game)
    session.run()
    assert session.planner.followed is not None and "存着" in str(game.metrics["chess_guide"])


def test_an_applied_guide_is_kept_in_the_middle_of_a_game() -> None:
    game = FakeGame(_profile(), nodes=1)
    game.screen, game.sim.state.node, game.applied = "prep", 5, "【7追击2小小巨人】K！O！"
    session = _session(game)
    session.run()
    assert session.planner.followed.title == game.applied and "中途不换" in str(game.metrics["chess_guide"])


def test_a_reordered_guide_list_is_searched_to_both_ends_once(monkeypatch, tmp_path) -> None:
    from types import SimpleNamespace

    from gamesight.autochess import guides as module

    class Reader(module.GuideReader):
        """一屏三条的列表，翻一次走两条。"""

        titles, at, flips = [f"第{index}套阵容" for index in range(12)], 0, 0

        def look(self):
            return self.titles[self.at : self.at + 3]

        def _flip(self, look, *, down=True):
            self.flips += 1
            self.at = min(len(self.titles) - 3, self.at + 2) if down else max(0, self.at - 2)
            return self.look()

    monkeypatch.setattr(module, "parse_rows", lambda look: [SimpleNamespace(title=title) for title in look])
    monkeypatch.setattr(module, "same_title", lambda one, other: one == other)
    reader = Reader(SimpleNamespace(profile=_profile()), GuideStore(tmp_path / "guides.json"))
    # 记的顺序里它在最上面，现在排到了最下面
    reader.store.listed(["第11套阵容", *Reader.titles[:11]])
    reader.at = 4
    assert reader.find("第11套阵容").title == "第11套阵容"
    # 已经不在推荐里了：翻完一整遍就放弃，后面几套也不用再翻
    reader.store.listed(["没了的", *Reader.titles, "也没了的"])
    reader.flips = 0
    assert reader.find("没了的") is None and reader.flips <= 14
    reader.flips = 0
    assert reader.find("也没了的") is None and reader.flips == 0
    assert reader.find("第5套阵容") is not None
    assert GuideStore(tmp_path / "guides.json").order == []


def test_reading_a_guide_survives_interruptions() -> None:
    game = FakeGame(_profile(), nodes=1)
    original, cards = game.click, 0

    def click(x, y, reason):
        nonlocal cards
        if game.screen == "guide_detail" and not game.card:
            cards += 1
            if cards in {4, 9}:
                game.interrupt_next = 1
        original(x, y, reason)

    game.click = click
    session = _session(game)
    session.run()
    assert session.planner.followed.title == game.applied and game.asked == []


def test_picks_up_in_the_middle_of_a_game() -> None:
    game = FakeGame(_profile(), nodes=6)
    with pytest.raises(ChessStuck) as stopped:
        _session(game, max_rounds=2).run()
    assert stopped.value.limit and game.screen == "prep"
    assert _session(game).run().games == 1


def test_starting_in_the_middle_checks_the_mode_before_playing() -> None:
    game = FakeGame(_profile(), nodes=1)
    game.screen = "prep"
    assert _session(game).run().games == 1
    assert game.metrics["chess_mode"] == "标准博弈"
    game = FakeGame(_profile(), nodes=1)
    game.screen, game.running = "prep", "超频博弈 1-1"
    with pytest.raises(ChessStuck) as stopped:
        _session(game, unfinished="stop").run()
    assert "超频博弈" in str(stopped.value) and game.step == 0


def test_a_user_touching_the_mouse_means_look_again_not_a_failure() -> None:
    game = FakeGame(_profile(), nodes=3)
    original = game.click
    clicks = 0

    def click(x, y, reason):
        nonlocal clicks
        clicks += 1
        if clicks % 5 == 0:
            game.interrupt_next = 1
        original(x, y, reason)

    game.click = click
    summary = _session(game).run()
    assert summary.games == 1 and game.asked == [] and clicks > 10


def test_endless_interruptions_end_in_asking() -> None:
    game = FakeGame(_profile())
    game.interrupt_next = 10_000
    with pytest.raises(ChessStuck):
        _session(game).run()
    assert game.actions == 0 and len(game.asked) == 1


def test_uncalibrated_data_never_clicks() -> None:
    game = FakeGame(_profile(calibrated=False))
    with pytest.raises(ChessStuck) as stopped:
        _session(game).run()
    assert stopped.value.expected and "regions.gold" in str(stopped.value) and game.actions == 0


def test_uncalibrated_screen_asks_before_touching_it() -> None:
    profile = _profile()
    calibrate.entries(profile.ui)["screens.environment"]["calibrated"] = False
    game = FakeGame(profile)
    with pytest.raises(ChessStuck):
        _session(game).run()
    assert game.actions == 0 and "投资环境" in game.asked[0]


def test_input_that_does_nothing_is_not_repeated_forever() -> None:
    game = FakeGame(_profile())
    game.screen, game.ignore_input = "prep", True
    with pytest.raises(ChessStuck):
        _session(game).run()
    assert len(game.asked) == 1 and game.actions < 40


def test_unknown_screen_waits_then_asks_and_goes_on_after_help() -> None:
    game = FakeGame(_profile(), nodes=1)
    game.screen = "nowhere"

    def ask(reason: str) -> str:
        game.asked.append(reason)
        game.screen = "prep"
        return "continue"

    game.ask = ask
    assert _session(game).run().games == 1
    assert len(game.asked) == 1 and "没见过的界面" in game.asked[0]


def test_ranked_mode_is_the_default_and_reports_promotion_and_rank() -> None:
    game = FakeGame(_profile(), nodes=1)
    game.screen, game.mode, game.level = "lobby", "超频", 33
    assert _session(game).run().games == 1
    assert game.mode == "标准" and game.level == 33 and game.asked == []  # 难度由职级定，不去调
    assert game.metrics["chess_mode"] == "标准博弈" and game.metrics["chess_promotion"] == "是"
    assert game.metrics["chess_rank"] == "A5 紫金9" and game.metrics["chess_difficulty"] == 33


def test_overclock_is_played_at_the_highest_difficulty_when_chosen() -> None:
    game = FakeGame(_profile(), nodes=1)
    game.screen, game.level = "lobby", 33
    assert _session(game, mode="overclock").run().games == 1
    assert game.mode == "超频" and game.level == 40 and game.asked == []
    assert game.metrics["chess_mode"] == "超频博弈" and "chess_promotion" not in game.metrics


def test_difficulty_can_be_capped() -> None:
    game = FakeGame(_profile(), nodes=1)
    game.screen = "lobby"
    _session(game, mode="overclock", difficulty=30).run()
    assert game.level == 30
    game = FakeGame(_profile())
    game.screen, game.mode = "difficulty", "超频"
    with pytest.raises(ChessStuck, match="降不到"):
        _session(game, mode="overclock", difficulty=3).run()


@pytest.mark.parametrize(("mode", "other", "locked"), [("standard", "超频", "标准博弈"), ("overclock", "标准", "超频博弈")])
def test_never_switches_to_the_other_mode(mode, other, locked) -> None:
    game = FakeGame(_profile())
    game.screen, game.mode, game.locked = "lobby", other, locked
    with pytest.raises(ChessStuck, match="没有改打别的模式") as stopped:
        _session(game, mode=mode).run()
    assert stopped.value.expected and game.screen == "modes" and game.step == 0
    game = FakeGame(_profile())
    game.screen, game.mode = "difficulty", other  # 开始前的标记不对
    with pytest.raises(ChessStuck, match="标记"):
        _session(game, mode=mode).run()
    assert game.screen == "difficulty" and game.actions == 0


def test_only_an_unfinished_game_of_the_chosen_mode_is_continued() -> None:
    for title, words in (("超频博弈", "超频博弈」没打完"), ("？？", "看不出是哪种模式")):
        game = FakeGame(_profile())
        game.screen, game.unfinished = "modes", title
        with pytest.raises(ChessStuck, match=words):
            _session(game, unfinished="stop").run()
        assert game.actions == 0
    game = FakeGame(_profile(), nodes=1)
    game.screen, game.unfinished = "modes", "超频博弈"
    assert _session(game, mode="overclock").run().games == 1


def test_unknown_mode_is_refused() -> None:
    with pytest.raises(ValueError, match="标准博弈.*超频博弈"):
        _session(FakeGame(_profile()), mode="ranked")


def test_shipped_task_declares_both_modes_and_checks_values() -> None:
    import json

    from gamesight.core.run_params import declared_params, normalize_params, resolve_params, task_script_ids

    folder = FOLDER.parent
    scripts = []
    for path in (folder / "scripts").glob("*.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        scripts.append(SimpleNamespace(**{**data, "params": normalize_params(data.get("params"))}))
    task = json.loads((folder / "tasks" / "starrail_task_currency_wars.json").read_text(encoding="utf-8"))
    declared = declared_params(SimpleNamespace(scripts=lambda: scripts, paths=None), task_script_ids(SimpleNamespace(**task)))
    assert set(next(item for item in declared if item["name"] == "mode")["choices"]) == set(_profile().ui["modes"])
    assert resolve_params(declared, {})["mode"] == _profile().ui["default_mode"] == "standard"
    assert resolve_params(declared, {"mode": "overclock", "difficulty": 30})["mode"] == "overclock"
    for wrong in ({"mode": "ranked"}, {"difficulty": "很难"}, {"difficulty": 0}):
        with pytest.raises(ValueError):
            resolve_params(declared, wrong)


def test_full_points_end_the_run_before_starting() -> None:
    game = FakeGame(_profile())
    game.screen, game.points = "lobby", "18000/18000"
    summary = _session(game, mode="overclock").run()
    assert summary.games == 0 and "已满" in summary.note and game.actions == 0


def test_reads_bond_tasks_first_and_reports_what_got_done(tmp_path: Path) -> None:
    game = FakeGame(_profile())
    game.screen, game.after_result = "lobby", "modes"
    links = LinkStore(tmp_path / "links.json", "s")
    session = ChessSession(game.profile, game, game.see, Options(goal="links"), links=links)
    seen, start = [], session._start_game

    def starting(look) -> None:
        seen.append([str(task) for task in session.link_tasks])
        start(look)

    def finishing(look, finish=session._finish_game) -> None:
        game.links_done = {"云上五骁", "反击"}
        finish(look)

    session._start_game, session._finish_game = starting, finishing
    assert session.run().games == 1
    assert seen == [["2反击", "4反击"]] and game.asked == []
    assert game.metrics["chess_links"] == "2/4 → 4/4" and LinkStore.load(links.path, "s").progress == "4/4"


def test_bond_cards_skipped_while_turning_pages_keep_what_was_read_before(monkeypatch) -> None:
    game = FakeGame(_profile())
    game.screen = "lobby"
    before = [LinkTask("击破", 6), LinkTask("反击", 2, done=False), LinkTask("反击", 2, True, True)]
    links = LinkStore(None, "", before)
    session = ChessSession(game.profile, game, game.see, Options(goal="links"), links=links)
    monkeypatch.setattr("gamesight.autochess.session.read_total", lambda look: (60, 120))
    session._read_links()
    assert LinkTask("击破", 6) in links.tasks and len(links.tasks) == 6  # 看到的 4 个，加上次的 2 个
    monkeypatch.setattr("gamesight.autochess.session.read_total", lambda look: (40, 80))
    game.screen, links.tasks = "lobby", before
    session._read_links()
    assert len(links.tasks) == 4  # 读全了就以这次为准


@pytest.mark.parametrize("toast", [True, False])
def test_applied_guide_that_moved_to_the_top_is_not_searched_for_again(tmp_path: Path, toast: bool) -> None:
    game, store = FakeGame(_profile(), nodes=1), GuideStore(tmp_path / "guides.json")
    game.screen, game.guide_moves, game.guide_toast = "guide", True, toast
    title = list(GUIDES)[0]
    store.listed(list(GUIDES))
    session = ChessSession(game.profile, game, game.see, Options(), store)
    assert GuideReader(session, store).apply(title) and game.applied == title
    assert store.order == list(GUIDES)  # 记的顺序没有被当成过时


def test_goal_looks_at_the_fixed_list_and_keeps_a_guide_it_cannot_apply(tmp_path: Path, monkeypatch) -> None:
    game, store = FakeGame(_profile(), nodes=1), GuideStore(tmp_path / "guides.json")
    links = LinkStore(None, "", [LinkTask("击破", 6), LinkTask("击破", 6, True)])
    session = ChessSession(game.profile, game, game.see, Options(goal="links"), store, links=links)
    monkeypatch.setattr(GuideReader, "apply", lambda self, title: False)
    session.run()
    assert game.popular and store.popular and game.applied == ""
    assert "6击破" in game.metrics["chess_guide"] and "只照着凑" in game.metrics["chess_guide"]


def test_without_the_goal_the_bond_task_page_stays_closed() -> None:
    game = FakeGame(_profile(), nodes=1)
    game.screen, game.after_result = "lobby", "modes"
    session = _session(game)
    session._read_links = lambda: pytest.fail("没选这个目标就不该打开")
    assert session.run().games == 1 and session.link_tasks == []


def test_paid_and_forbidden_screens_stop_without_asking() -> None:
    game = FakeGame(_profile())
    game.screen = "payment"
    with pytest.raises(ChessStuck) as stopped:
        _session(game).run()
    assert stopped.value.expected and game.actions == 0 and game.asked == []
    game.screen, game.forbidden_name = "prep", "跃迁"
    with pytest.raises(ChessStuck, match="跃迁"):
        _session(game).run()
    assert game.actions == 0


def test_agent_can_choose_and_silence_falls_back_to_local_rules() -> None:
    game = FakeGame(_profile(), nodes=1)
    game.answers = ["timeout"]
    assert _session(game, choices="agent").run().games == 1
    assert len(game.asked) == 1 and "选项 2：获得 6 金币" in game.asked[0]
    assert "没等到有效回答" in str(game.metrics["chess_choice_1"])


def test_agent_answers_with_a_number_and_the_script_clicks() -> None:
    game = FakeGame(_profile(), nodes=1)
    game.answers = ["2"]
    assert _session(game, choices="agent").run().games == 1
    assert "6 金币" in str(game.metrics["chess_choice_1"]) and "agent：听我的" in str(game.metrics["chess_choice_1"])


def test_hybrid_asks_only_when_local_rules_are_unsure() -> None:
    sure = FakeGame(_profile(), nodes=1)
    _session(sure, choices="hybrid").run()
    assert sure.asked == [] and "本地规则" in str(sure.metrics["chess_choice_1"])
    unsure = FakeGame(_profile(), nodes=1)
    unsure.profile.strategy["choices"]["unsure_gap"] = 50
    unsure.answers = ["2"]
    _session(unsure).run()
    assert len(unsure.asked) == 1 and "分数接近" in unsure.asked[0]


def test_an_answer_is_dropped_when_the_options_changed_meanwhile() -> None:
    game = FakeGame(_profile(), nodes=1)
    write, changed = game._write, []

    def ask_choice(reason, options, seconds):
        changed.append(True)
        return "continue", 3, "agent", "选三"

    def rewrite(text, box):
        write("换成了完全不同的效果" if changed and text == "随机装备" else text, box)

    game.ask_choice, game._write = ask_choice, rewrite
    session = _session(game, choices="agent")
    look = session._look()
    with pytest.raises(LookAgain):
        session._choose("environment", look)
    assert game.actions == 0


@pytest.mark.parametrize(("text", "hp", "loss"), [
    ("失去 25 点生命，获得 30 金币", 22, 25), ("小队生命值降低10%", 55, 6), ("获得 6 金币", 22, 0),
    ("使敌人失去 30 点生命", 22, 0), ("恢复 10 点生命值", 22, 0),
    ("战斗胜利后， 若未损失小队生命值，则每有 一个佩佩就会为你提供1金币。", 82, 0), ("若未损失生命，获得 2 金币，否则失去 9 点生命", 82, 9), ("每次战败多扣除生命", 22, None), ("失去 10% 生命", None, None),
    ("小队生命值降低至1点，获得30金币", 80, 80), ("生命值降至50%", 80, 40), ("生命变为 60 点", 80, 20), ("生命值减少到 30", None, None),
    ("不等价交换 交换你的小队生命值和金币。 刷新次数1", 82, None), ("把 3 金币交换成 1 件装备", 80, 0),
    ("受到的伤害降低，生命上限提高30%", 80, 0), ("生命恢复到 100", 80, 0), ("减少刷新次数；恢复生命 10", 80, 0),
])  # fmt: skip
def test_hp_cost_is_read_from_the_option(text, hp, loss) -> None:
    assert hp_loss(text, hp) == loss


def test_low_hp_makes_losing_hp_costlier_and_deadly_ones_impossible() -> None:
    profile, texts = _profile(), ["失去 25 点生命，获得 30 金币", "随机装备"]

    def score(hp):
        return {item.index: item.score for item in score_options(profile, GameState(), texts, hp=hp)}

    assert score(100)[0] > score(40)[0] > score(30)[0]
    assert set(score(22)) == set(score(25)) == set(score(None)) == {1}


def test_a_deadly_answer_from_the_agent_is_not_followed() -> None:
    game = FakeGame(_profile(), nodes=1)
    game.answers = ["1"]  # 开局还没读到生命，扣生命的当成危险
    _session(game, choices="agent").run()
    assert "6 金币" in str(game.metrics["chess_choice_1"]) and "没听" in str(game.metrics["chess_choice_1"])


def test_all_options_deadly_means_asking_for_help() -> None:
    game = FakeGame(_profile(), nodes=1)
    write = game._write
    game._write = lambda text, box: write("失去 200 点生命" if text in {"获得 6 金币", "随机装备"} else text, box)
    with pytest.raises(ChessStuck):
        _session(game).run()
    assert game.actions == 0 and "扣光生命" in game.asked[-1]


def test_what_counts_as_unsure() -> None:
    profile = _profile()
    state = GameState()
    assert unsure_why(score_options(profile, state, ["获得 6 金币", "失去 10 点生命"], hp=100), 1.0) == ""
    assert "分数接近" in unsure_why(score_options(profile, state, ["获得 6 金币", "获得 8 金币"]), 1.0)
    assert "看不懂" in unsure_why(score_options(profile, state, ["获得 6 金币", "星河倒转"]), 1.0)


def test_a_card_that_cannot_be_read_is_skipped_not_fatal() -> None:
    game = FakeGame(_profile(), nodes=2)
    shop = game._shop

    def smudged(frame) -> None:
        before = len(game.lines)
        shop(frame)
        names = {info.name for info in game.sim.state.shop if info}
        first = next((line for line in game.lines[before:] if line.text in names), None)
        if first:
            game.lines.remove(first)

    game._shop = smudged
    assert _session(game).run().games == 1 and game.asked == []


@pytest.mark.parametrize(("text", "need", "exp"), [
    ("26136", None, (26, 36)), ("216", 6, (2, 6)), ("014", 4, (0, 4)), ("2/48", None, None), ("11116", None, None), ("", 4, None),
])  # fmt: skip
def test_a_slash_read_as_one_is_recovered_only_when_unambiguous(text, need, exp) -> None:
    assert split_exp(text, need) == exp


def test_a_lost_click_is_repeated_and_unreadable_price_falls_back_to_stars() -> None:
    game = FakeGame(_profile(), nodes=2)
    original, count = game.click, 0

    def click(x, y, reason):
        nonlocal count
        count += reason.startswith("看看")
        if not (reason.startswith("看看") and count % 3 == 0):
            original(x, y, reason)

    write = game._write
    game.click = click
    game._write = lambda text, box: write("ε+ 出售" if text.endswith("出售") else text, box)
    game.see.slot_stars = lambda _frame, area, index: game.sim.state.at(Slot(area, index)).star
    assert _session(game).run().games == 1 and game.asked == []


def test_one_lost_drag_is_retried_instead_of_fighting_short_handed() -> None:
    game = FakeGame(_profile(), nodes=2)
    original, drags, fielded = game.drag, 0, []

    def drag(start, end, reason):
        nonlocal drags
        drags += 1
        if game.screen != "guide" and drags % 4 == 0:
            return
        original(start, end, reason)

    def click(x, y, reason, press=game.click):
        if reason == "出战":
            state = game.sim.state
            fielded.append((state.fielded, min(state.capacity, len({unit.name for unit in state.units()}))))
        press(x, y, reason)

    game.drag, game.click = drag, click
    _session(game).run()
    assert drags > 4 and all(up == full for up, full in fielded)


def test_drags_that_never_work_end_in_asking_not_fighting() -> None:
    game = FakeGame(_profile(), nodes=2)
    game.drag = lambda *_args: None
    with pytest.raises(ChessStuck):
        _session(game).run()
    assert game.screen in {"prep", "shop"} and game.step == 0


def test_unreadable_battles_and_endless_loading_end_in_asking() -> None:
    game = FakeGame(_profile())
    game.screen = "battle"

    def frame():
        game.lines = []
        game._write("伤害", "0.92 0.19 0.04 0.02")
        return np.full((HEIGHT, WIDTH, 3), 40, dtype=np.uint8)

    game.frame = frame
    with pytest.raises(ChessStuck):
        _session(game).run()
    assert len(game.asked) == 1 and game.now < 2000


@pytest.mark.parametrize(("texts", "wins", "losses"), [
    (["对局结束", "成功经验"], 0, 0), (["对局失败", "成功经验"], 0, 1), (["对局胜利", "成功经验"], 1, 0),
    (["挑战成功", "SSS"], 1, 0),
    (["挑战结束"], 0, 1),
    (["晋升成功", "B", "职级晋升"], 1, 0),
])  # fmt: skip
def test_result_is_not_guessed_from_other_words(texts, wins, losses) -> None:
    game = FakeGame(_profile())
    game.screen = "result"
    session = _session(game)
    look = session._look()
    game.lines = []
    for index, text in enumerate(texts):
        game._write(text, f"0.4 {0.2 + 0.1 * index} 0.2 0.1")
    look.lines = list(game.lines)
    session._press_blank = session._press = lambda *_args: setattr(game, "screen", "prep") or True
    session._finish_game(look)
    assert (session.summary.wins, session.summary.losses) == (wins, losses)


def test_frozen_battle_turns_on_auto_battle_once_then_asks() -> None:
    game = FakeGame(_profile())
    game.screen = "battle"
    real = game.frame

    def frame():
        game.battle_frames = 10
        return real()

    game.frame = frame
    with pytest.raises(ChessStuck):
        _session(game).run()
    assert game.keys == ["V"] and len(game.asked) == 1


def test_stop_and_time_limit() -> None:
    game = FakeGame(_profile())
    with pytest.raises(ChessStuck) as stopped:
        _session(game, max_minutes=0.5).run()
    assert stopped.value.limit
    game.wait = lambda seconds: False
    with pytest.raises(Stopped):
        _session(game).run()


# ---- 接到运行器上 ----


class FakeController:
    def __init__(self) -> None:
        self.sent: list[tuple] = []
        self.interrupt_after = 10_000

    def _send(self, *item) -> None:
        if len(self.sent) >= self.interrupt_after:
            raise InputInterrupted("用户动了鼠标")
        self.sent.append(item)

    def move_to(self, x, y) -> None:
        self._send("move", x, y)

    def mouse_down(self, button) -> None:
        self._send("down")

    def mouse_up(self, button) -> None:
        self.sent.append(("up",))


class FakeRunner:
    def __init__(self, workspace: Path) -> None:
        self._profile_registry = SimpleNamespace(paths=SimpleNamespace(var_dir=workspace, workspace_dir=workspace))
        self.controller = FakeController()
        self.depth = 0
        self.waited = 0.0
        self.sessions: list[str] = []
        self.failures: list[tuple] = []
        self.timeout = False
        self.shots, self.flicker = 0, 60  # flicker：每抓一帧画面变多少

    @contextmanager
    def input_session(self, kind="tap", reason="", **_options):
        if self.timeout:
            raise InputWaitTimeout("用户一直在用电脑")
        self.sessions.append(kind)
        yield SimpleNamespace(waited=self.waited)

    def _get_controller(self):
        return self.controller

    def _latest_match_frame(self):
        self.shots += 1
        return (np.full((720, 1280, 3), self.shots * self.flicker % 256, np.uint8),)

    def _resolve_screen_point(self, x, y, game):
        return x, y

    _drag = ScriptRunner._drag

    def _track_mouse_down(self, button, controller) -> None:
        controller.mouse_down(button)

    def _track_mouse_up(self, button, controller) -> None:
        controller.mouse_up(button)

    def _screen_rules(self, game):
        return []

    def _active_clock(self) -> float:
        return 0.0

    def _wait_if_paused(self, stop_event) -> bool:
        return not stop_event.is_set()

    def _capture_error_snapshot(self):
        return None

    def add_metric(self, *args) -> bool:
        return True

    def _handle_step_failure(self, policy, reason, detail, *, expected=False):
        self.failures.append((policy, reason, expected))
        raise RuntimeError(reason)


def _device(runner: FakeRunner) -> RunnerDevice:
    return RunnerDevice(runner, None, Event(), [], 0, 10)


def test_an_interrupted_drag_lets_go_and_is_not_resent(tmp_path: Path) -> None:
    runner = FakeRunner(tmp_path)
    runner.controller.interrupt_after = 6
    with pytest.raises(LookAgain):
        _device(runner).drag((10, 10), (200, 200), "上场")
    kinds = [item[0] for item in runner.controller.sent]
    assert kinds.count("down") == 1 and kinds[-1] == "up"


def test_waiting_for_the_user_makes_the_old_position_stale(tmp_path: Path) -> None:
    runner = FakeRunner(tmp_path)
    runner.waited = 5.0
    with pytest.raises(LookAgain):
        _device(runner).click(10, 10, "买")
    assert runner.controller.sent == []
    runner.waited, runner.timeout = 0.0, True
    with pytest.raises(ChessStuck) as stopped:
        _device(runner).click(10, 10, "买")
    assert stopped.value.expected


def test_a_long_wait_goes_on_when_the_target_has_not_changed(tmp_path: Path) -> None:
    runner = FakeRunner(tmp_path)
    runner.waited, runner.flicker = 5.0, 0
    _device(runner).click(10, 10, "买")
    assert [item[0] for item in runner.controller.sent][-1] == "up"
    with pytest.raises(LookAgain):  # 按键不知道对着什么，等久了就重新看
        with _device(runner)._input("按键"):
            pass


def test_step_with_uncalibrated_data_stops_and_says_what_is_missing(tmp_path: Path) -> None:
    _uncalibrated_copy(tmp_path / "games" / "starrail" / "autochess")
    runner = FakeRunner(tmp_path)
    with pytest.raises(RuntimeError, match="还没在真机上校准"):
        execute_auto_chess(runner, {"trial": "true"}, game=SimpleNamespace(id="starrail", ocr_lang=""), stop_event=Event())
    assert runner.failures[0][2] is True and runner.controller.sent == []


def test_step_rejects_bad_parameters(tmp_path: Path) -> None:
    shutil.copytree(FOLDER, tmp_path / "games" / "starrail" / "autochess")
    game = SimpleNamespace(id="starrail", ocr_lang="")
    for params in ({"runs": "x"}, {"mode": "hard"}, {"choices": "me"}):
        with pytest.raises(ValueError):
            execute_auto_chess(FakeRunner(tmp_path), params, game=game, stop_event=Event())


# ---- 校准 ----


def test_small_regions_are_enlarged_and_boxes_map_back() -> None:
    sizes = []

    class Reader:
        def read(self, frame, *, region=None, lang=""):
            sizes.append(frame.shape[:2])
            return [TextLine("7", 0.9, Rect(20 + 10, 20 + 4, 8, 12), ())]

    see = Perception(load_profile(FOLDER), reader=Reader())
    (line,) = see._read_tight(np.zeros((720, 1280, 3), np.uint8), "0.5 0.5 0.1 0.05")
    assert sizes == [(36 * 2 + 40, 128 * 2 + 40)]
    assert (line.box.x, line.box.y, line.box.width, line.box.height) == (645, 362, 4, 6)


def test_an_interrupted_prep_goes_on_instead_of_starting_over(monkeypatch) -> None:
    def closings(interrupt: bool) -> tuple[int, int]:
        game = FakeGame(_profile(), nodes=6)
        session = _session(game, max_rounds=1)
        closed, looked, real, inspect, state = [], [], session._toggle_shop, session._inspect, {"done": False}
        buy = session._do_buy

        def toggle(look, *, want_open):
            closed.append(want_open)
            return real(look, want_open=want_open)

        def do_buy(action, game_state):
            if interrupt and not state["done"]:
                state["done"], game.interrupt_next = True, 1
            return buy(action, game_state)

        monkeypatch.setattr(session, "_toggle_shop", toggle)
        monkeypatch.setattr(session, "_do_buy", do_buy)
        monkeypatch.setattr(session, "_inspect", lambda slot, frame: looked.append(slot) or inspect(slot, frame))
        with pytest.raises(ChessStuck):
            session.run()
        assert state["done"] or not interrupt
        return len(closed), len(looked)

    assert closings(True) == closings(False)


def test_a_unit_that_is_where_we_expect_it_is_not_opened_again(monkeypatch) -> None:
    game = FakeGame(_profile())
    session = _session(game)
    game.screen = "prep"
    monkeypatch.setattr(session, "_inspect", lambda *_a: pytest.fail("不该点开"))
    monkeypatch.setattr(session.see, "slot_stars", lambda _frame, area, index: game.sim.state.at(Slot(area, index)).star)
    session._sync_board(game.sim.state.clone())
    # 星数和推算的对不上就要点开看
    monkeypatch.setattr(session, "_inspect", lambda *_a: (_ for _ in ()).throw(LookAgain("点开了")))
    monkeypatch.setattr(session.see, "slot_stars", lambda *_a: 3)
    session._board.clear()
    with pytest.raises(LookAgain):
        session._sync_board(game.sim.state.clone())


def test_the_protagonist_page_does_not_change_the_known_hp(monkeypatch) -> None:
    session = _session(FakeGame(_profile()))
    monkeypatch.setattr(session.see, "read_region", lambda *_a, **_k: Reading("1", 1.0, 1))  # 飘过的彩纸
    page = SimpleNamespace(screen_id="protagonist", frame=None)
    assert session._hp_now(page) is None
    session._hp = 85
    assert session._hp_now(page) == 85
    session._hp = None
    assert session._hp_now(SimpleNamespace(screen_id="strategy", frame=None)) == 1


def test_loot_that_does_not_open_is_clicked_once(monkeypatch) -> None:
    game = FakeGame(_profile())
    game.screen = "prep"
    session, clicks = _session(game), []
    game.profile.ui["regions"]["orbs"]["calibrated"] = True
    wobble = iter(((1380 + n % 3, 458), (1444, 474 - n % 2)) for n in range(99))
    monkeypatch.setattr("gamesight.autochess.session.find_orbs", lambda *_a: list(next(wobble)))
    monkeypatch.setattr(game, "click", lambda *_a: clicks.append(1))
    session._collect_orbs(game.frame())
    assert len(clicks) == 1


def test_loot_left_behind_by_a_full_bench_is_opened_before_the_fight(monkeypatch) -> None:
    game = FakeGame(_profile())
    session, done = _session(game), []
    monkeypatch.setattr(ChessSession, "_collect_orbs", lambda self, frame: done.append("loot") or len(done) == 1)
    monkeypatch.setattr(ChessSession, "_fight", lambda self, state: done.append("fight"))
    monkeypatch.setattr(ChessSession, "_toggle_shop", lambda self, look, want_open: look)
    monkeypatch.setattr(session.planner, "decide", lambda state: Action("fight"))
    state = GameState(shop=[None])
    look = SimpleNamespace(screen_id="prep", frame=game.frame())
    session._take_actions(state, look, opened=False)
    assert done == ["loot"]  # 开出了东西：先重新看一遍，不急着打
    session._take_actions(state, look, opened=False)
    assert done == ["loot", "loot", "fight"]
    state.bench = [Unit(next(iter(game.profile.units.values()))) for _ in state.bench]
    session._take_actions(state, look, opened=False)
    assert done[3:] == ["fight"]  # 备战席还满着，开不了


def test_an_aura_with_conditions_goes_to_whoever_meets_most_of_them() -> None:
    game = FakeGame(_profile())
    session, units = _session(game), game.profile.units
    blade, jingliu = units["刃"], units["镜流"]  # 4 费主 C 和 3 费
    state = game.sim.state
    state.put(Slot("front", 0), Unit(blade, 1, 1))
    state.put(Slot("back", 0), Unit(jingliu, 2, 3))
    session._seen = state.clone()
    session.planner.target = session.planner.followed = SimpleNamespace(carries=frozenset({"刃"}), areas={})
    text = "三项冠军 3费星级 该角色若是3星/3费/穿戴3件 装备的角色，每满足一条获得 10%伤害增幅"
    assert session._aura_unit(text)[1].name == "镜流"
    facts = session._aura_facts(text)
    assert "镜流：3 费、2 星、穿了 3 件装备" in facts and "3 条条件满足 2 条" in facts
    assert session._aura_unit("双数跃迁 升星 该角色在进入战斗前升星")[1].name == "刃"


def test_choices_say_what_a_streak_is_worth() -> None:
    game = FakeGame(_profile())
    state = GameState(gold=41, streak=6)
    text = _session(game)._stakes(state)
    assert "利息 +4" in text and "连胜 6" in text and "多拿 3 金币" in text and "少拿约 8 金币" in text
    state.streak = 0
    assert "没有连胜" in _session(game)._stakes(state)


def test_a_number_the_enlarged_crop_misreads_is_read_again_as_shown() -> None:
    class Reader:
        def read(self, frame, *, region=None, lang=""):
            return [TextLine("Lv.3" if region else "E^7", 1.0, Rect(250, 890, 80, 40), ())]

    see = Perception(load_profile(FOLDER), reader=Reader())
    assert see.read_region(np.zeros((1080, 1920, 3), np.uint8), "level").value == 3


@pytest.mark.parametrize(
    ("goods", "visits", "clicked"),
    [(["5费聘用书", "5"], 1, "market_goods"), (["5费聘用书", "5"], 2, "market_blank"), (["拆装扳手", "3"], 1, "market_blank"), ([], 2, "market_blank")],
)
def test_the_black_market_sells_books_once_and_is_then_closed(monkeypatch, goods, visits, clicked) -> None:
    session, clicks = _session(FakeGame(_profile())), []
    look = SimpleNamespace(screen_id="market", frame=None)
    monkeypatch.setattr(session, "_look", lambda: look)
    monkeypatch.setattr(session.see, "lines_in", lambda *_a: [TextLine(text, 1.0, Rect(i * 10, 0, 5, 5), ()) for i, text in enumerate(goods)][::-1])
    monkeypatch.setattr(session, "_click_point", lambda name, _reason: clicks.append(name))
    session._visits["market"] = visits
    session._market(look)
    assert clicks == [clicked]


@pytest.mark.parametrize(("label", "opened"), [("打开商店", True), ("奇兽花园", False)])
def test_only_the_real_bond_shop_is_opened(monkeypatch, label, opened) -> None:
    game = FakeGame(_profile())
    session, clicks = _session(game), []
    monkeypatch.setattr(session.see, "read_region", lambda *_a, **_k: Reading("214", 1.0, 214))
    monkeypatch.setattr(session.see, "look", lambda _frame: None)
    monkeypatch.setattr(session.see, "lines_in", lambda *_a: [TextLine(label, 1.0, Rect(0, 0, 1, 1), ())])
    monkeypatch.setattr(session, "_click_point", lambda name, _reason: clicks.append(name))
    monkeypatch.setattr(session, "_until_left", lambda _screen: None)
    if opened:
        with pytest.raises(LookAgain):
            session._open_bond_shop(game.frame())
    else:
        session._open_bond_shop(game.frame())
    assert clicks == (["bond_shop_open"] if opened else [])


def test_chimera_cards_are_read_as_a_choice_without_the_detail_buttons() -> None:
    def line(text, x, y, width):
        return TextLine(text, 0.99, Rect(x, y, width, 26), ())

    lines = [line("选择奇美拉", 992, 122, 106)]
    for x, effect, name in ((468, "伤害增幅提升16%。", "努努斯"), (876, "幸运一击率提升10%。", "猫咪神偷"), (1284, "获得它的1星复制。", "奇美拉投影仪")):
        lines += [line(effect, x, 340, 290), line(name, x - 16, 390, 110), line("详情", x + 272, 444, 42)]

    class Reader:
        def read(self, frame, *, region=None, lang=""):
            return lines

    see = Perception(load_profile(FOLDER), reader=Reader())
    look = see.look(np.zeros((1080, 1920, 3), np.uint8))
    assert look.screen_id == "chimera"
    assert [text for text, _box in see.read_options(look)] == [
        "伤害增幅提升16%。 努努斯", "幸运一击率提升10%。 猫咪神偷", "获得它的1星复制。 奇美拉投影仪",
    ]


def test_shipped_ui_data_is_well_formed_and_only_real_screenshots_count_as_calibrated() -> None:
    profile = load_profile(FOLDER)
    for key, item in calibrate.entries(profile.ui).items():
        assert not item.get("calibrated") or "真机截图" in item["source"], key
    assert parse_rules({"screens": profile.ui["screens"]})
    assert (FOLDER / "ui.json").read_text(encoding="utf-8") == calibrate.dump_ui(profile.ui)


def test_calibration_reads_marks_and_only_accepts_what_was_read(tmp_path: Path) -> None:
    folder = _uncalibrated_copy(tmp_path / "autochess")
    game = FakeGame(_profile())
    game.screen = "prep"
    frame = game.frame()
    profile = load_profile(folder)
    see = PlainPerception(profile, reader=game, trial=True)
    result = calibrate.inspect(profile, frame, see)
    assert result["screen"] == "prep"
    assert result["items"]["regions.gold"]["value"] == game.sim.state.gold
    assert result["items"]["slots.bench"]["ok"] is None
    assert calibrate.annotate(profile, frame, result).shape == frame.shape

    result["items"]["regions.hp"]["ok"] = False
    failed = calibrate._accept(profile, ["regions.gold", "regions.hp", "screens.battle", "regions.nope"], [result])
    saved = calibrate.entries(load_profile(folder).ui)
    assert failed == 3
    assert saved["regions.gold"]["calibrated"] and not saved["regions.hp"]["calibrated"]

    assert calibrate.main([str(folder), "--set", "regions.gold=0.1 0.2 0.3 0.4", "--set", "slots.bench.2=0.5 0.6"]) == 0
    saved = calibrate.entries(load_profile(folder).ui)
    assert saved["regions.gold"]["box"] == "0.1 0.2 0.3 0.4" and not saved["regions.gold"]["calibrated"]
    assert saved["slots.bench"]["centers"][1] == "0.5 0.6"
    assert calibrate.main([str(folder), "--set", "regions.gold=2 0 0 0"]) == 2


@pytest.mark.parametrize(("choices", "gold", "answers", "expected"), [
    ("agent", 21, ["4", "1"], "聚光灯"),  # 换掉第 2 张，再选第 1 张
    ("local", 21, [], "独角戏"),  # 没人能用的那张才自己换
    ("local", 0, [], "四维狂潮"),  # 没钱就不换
    ("free", 0, ["4", "4", "4", "4", "1"], "聚光灯"),  # 免费的不受张数限制，没钱也能换
    ("agent", 21, ["4", "4", "4", "4"], None),  # 最多换 3 张，之后就没有这个选项
])  # fmt: skip
def test_an_aura_nobody_wants_can_be_swapped_for_a_coin(choices, gold, answers, expected) -> None:
    game = FakeGame(_profile())
    game.screen, game.aura_gold = "protagonist", gold
    game.sim.state.put(Slot("front", 0), Unit(next(iter(game.profile.units.values())), 3))
    game.auras = ("聚光灯 输出 该角色获得40%强度", "四维狂潮 9费 仅限 9费角色生效：获得15%伤害增幅")
    if choices == "local":
        game.auras = ("五维狂潮 9费 仅限 9费角色生效：获得15%伤害增幅", "四维狂潮 9费 仅限 9费角色生效：获得15%伤害增幅")
    game.new_auras = [f"独角戏{index} 输出 该角色获得50%强度" for index in range(5)]
    game.aura_cost = int(choices != "free")
    session = _session(game, choices="agent" if choices == "free" else choices)
    session._seen, session._attached, session._mode_seen = game.sim.state.clone(), True, True
    game.answers = list(answers)
    for _ in range(8):
        look = session._look()
        if look.screen_id != "protagonist":
            break
        session._choose("protagonist", look)
    used = 21 - game.aura_gold if gold else 0
    if choices == "free":
        assert len(game.new_auras) == 1 and game.aura.startswith(expected) and "免费把选项 2" in game.asked[-1]
    elif expected is None:
        assert used == 3 and "换成别的光环" not in game.asked[-1]
    else:
        assert used == (1 if choices == "agent" else 2 if gold else 0) and (game.aura.startswith(expected) or not gold)


@pytest.mark.parametrize("works", [True, False])
def test_free_strategy_rerolls_are_offered_and_do_not_look_stuck(monkeypatch, works) -> None:
    from types import SimpleNamespace

    session = _session(FakeGame(_profile()), choices="agent")
    cards, left, clicks = ["黄金投资", "淘金客", "客制化服务"], [1, 1, 0], []

    def line(text, x, y, width=100):
        return TextLine(text, 0.99, Rect(x, y, width, 24), ())

    def look():
        boxes = [line(name, 410 + 500 * index, 480) for index, name in enumerate(cards)]
        counts = [line(f"刷新次数{number}", 422 + 500 * index, 845, 108) for index, number in enumerate(left)]
        return SimpleNamespace(screen_id="strategy", lines=boxes + counts, frame=np.zeros((1080, 1920, 3), np.uint8))

    def click(x, y, _why):
        index = round((x - 390) / 500)
        clicks.append((x, y))
        if works:
            cards[index], left[index] = f"新的{index}", 0

    monkeypatch.setattr(session, "_look", look)
    monkeypatch.setattr(session.see, "read_options", lambda page: [(item.text, item.box) for item in page.lines[:3]])
    monkeypatch.setattr(session.device, "click", click)
    session._visits["strategy"] = 3
    ways = session._rerolls_of("strategy", look(), session.see.read_options(look()))
    assert [words[:8] for words, _box in ways] == ["免费把选项 1 ", "免费把选项 2 "]
    session._reroll("strategy", "选择投资策略", list(cards), ways[1], "换换看")
    assert 860 < clicks[0][0] < 915 and 845 < clicks[0][1] < 870  # 圆按钮在文字左边
    after = session._rerolls_of("strategy", look(), session.see.read_options(look()))
    assert len(after) == (1 if works else 0) and session._visits["strategy"] == (0 if works else 3)


def test_the_protagonist_gets_an_aura_that_fits() -> None:
    for start in ("prep", "protagonist", "prep_aura"):
        game = FakeGame(_profile(), nodes=1)
        game.screen = start
        if start != "prep":  # 打到一半接上的：场上已经有人
            game.sim.state.put(Slot("front", 1), Unit(next(iter(game.profile.units.values())), 1))
        session = _session(game)
        session._mode_seen = start != "prep"
        game.auras = ("四维狂潮 9费 获得羁绊。仅限 9费角色生效：获得15%伤害增幅", "前台专家 前台 输出 该角色获得40%前台强度")
        assert session.run().games == 1
        assert game.aura.startswith("前台专家") and game.protagonist and game.asked == []


def test_items_go_to_someone_else_when_the_first_choice_is_full() -> None:
    def dress(useless: int = 0) -> tuple[FakeGame, list[str], int]:
        game = FakeGame(_profile())
        game.screen, state = "prep", game.sim.state
        state.plane, state.bench, state.spare_items = 2, [None] * 9, 3
        for index, info in enumerate(list(game.profile.units.values())[:3]):
            state.put(Slot("front" if index < 2 else "back", index), Unit(info, 3 - index))
        session = _session(game)
        view = state.clone()
        first = session.planner._equip(view)
        game.full, game.useless_items, tries = {view.at(first.target).name}, useless, 0
        while (action := session.planner._equip(view)) is not None:
            tries += 1
            assert tries < 20 and session._do_equip(action, view)
        return game, [unit.name for unit in state.units() if unit.items], tries

    game, dressed, _tries = dress()
    assert game.sim.state.spare_items == 0 and dressed and not game.full & set(dressed)
    game, dressed, _tries = dress(useless=1)  # 第一件谁都穿不上，后面的照样给
    assert game.sim.state.spare_items < 3 and dressed


@pytest.mark.parametrize("covers", [True, False])
def test_item_effects_are_read_before_asking_and_only_once(tmp_path, covers) -> None:
    game = FakeGame(_profile())
    game.screen, game.item_covers, game.answers = "armory", covers, ["2"]
    season = str(game.profile.rules["season"])
    session = _session(game, MatchMemory.load(tmp_path / "match.json", season), choices="agent")
    session._choose("armory", session._look())
    assert game.opened == list(game.items) and game.taken == "物质分解液" and not game.item_shown
    assert "选项 1：电磁弹射器（" in game.asked[0] and "战技伤害提高 20%" in game.asked[0] and "防御力降低 15%" in game.asked[0]

    again = FakeGame(_profile())  # 换一局、重开程序：读过的直接用
    again.screen, again.answers = "armory", ["1"]
    session = _session(again, MatchMemory.load(tmp_path / "match.json", season), choices="agent")
    session._choose("armory", session._look())
    assert again.opened == [] and "防御力降低 15%" in again.asked[0] and again.taken == "电磁弹射器"
    # 补给里带着的装备，知道效果的也一起告诉
    assert "防御力降低 15%" in session._with_effect("治疗 藿藿 物质分解液")


def test_button_texts_are_plain_words() -> None:
    """按钮文字按「|」拆开逐个找，写成带括号的正则会一个都找不到。"""

    buttons = _profile().ui["buttons"]
    assert not [name for name, entry in buttons.items() if any(sign in str(entry.get("text", "")) for sign in "()[]*+?\\")]
    assert buttons["confirm_hack"]["text"].split("|") == ["确认选择", "确认更换"]


def test_recruit_books_offer_characters_not_just_their_last_bond() -> None:
    game = FakeGame(_profile())
    game.screen, game.answers = "recruit", ["2"]
    session = _session(game, choices="agent")
    session._choose("recruit", session._look())
    assert all(name in game.asked[0] for name in game.recruits) and game.taken == game.recruits[1]


def test_unreadable_item_details_do_not_block_the_choice(tmp_path) -> None:
    game = FakeGame(_profile())
    game.screen, game.item_broken, game.answers = "armory", True, ["1"]
    session = _session(game, choices="agent")
    session._choose("armory", session._look())
    assert game.taken == "电磁弹射器" and not game.keys and session._effects == {}


def test_item_details_left_open_are_closed_first() -> None:
    game = FakeGame(_profile())
    game.screen, game.item_shown = "armory", "物质分解液"
    session = _session(game)
    session._item_open = True
    session.run()
    assert not game.item_shown and game.taken


def test_a_match_settled_by_someone_else_does_not_start_another() -> None:
    """求助时帮忙的人把结算页也点过去了，脚本回来只看到主界面：这局算打完，不能再开一局。"""

    game = FakeGame(_profile())
    session = _session(game)
    real, fights = session._fight, []

    def fight(*args):
        real(*args)
        fights.append(1)
        if len(fights) == 2:
            game.screen, game.unfinished = "lobby", ""

    session._fight = fight
    summary = session.run()
    assert len(fights) == 2 and game.screen == "modes"  # 没有再点「进入」
    assert (summary.games, summary.wins, summary.losses) == (1, 0, 0) and session.memory.stage is None


def test_a_promotion_is_reported_and_passed() -> None:
    """首领没打死但撑到了最后：先弹职级提升，再是写着「挑战结束」的结算。"""

    game = FakeGame(_profile())
    game.screen = "rank_up"
    session = _session(game)
    pressed, metrics = [], {}
    session._press = lambda key, *_a: pressed.append(key) or True
    game.metric = lambda key, _label, value: metrics.__setitem__(key, value)
    look = session._look()
    assert look.screen_id == "rank_up"
    assert session._handle("rank_up", look) is None
    assert pressed == ["rank_up_next"] and metrics == {"chess_promoted": "投资大师1"} and session._promoted == "投资大师1"


def test_picked_strategies_are_remembered_and_told(tmp_path) -> None:
    game = FakeGame(_profile())
    session = _session(game, choices="agent", memory=MatchMemory.load(tmp_path / "match.json", "x"))
    session._note_choice("strategy", "选择投资策略", "刷新连锁+ 刷新主角光环时，获得1次用于商店的免费刷新。 刷新次数3", "agent", "")
    session._note_choice("supply", "选择补给", "治疗 藿藿", "agent", "")
    session.memory.save()
    session.memory = MatchMemory.load(tmp_path / "match.json", "x")
    assert session.memory.picks == ["刷新连锁+ 刷新主角光环时，获得1次用于商店的免费刷新。"]
    session._ask_choice("supply", "选择补给", ["甲", "乙"], "", "", 80)
    assert "一直有效的：刷新连锁+" in game.asked[-1] and "刷新次数" not in game.asked[-1]
    session.memory.forget_match()
    assert session.memory.picks == []


def test_free_shop_refreshes_are_used_until_they_cost_again() -> None:
    game = FakeGame(_profile(), nodes=1)
    game.sim.state.free_refresh, game.sim.state.gold, game.show_cost = 4, 3, True
    session = _session(game)
    assert session.run().games == 1
    assert game.sim.state.free_refresh == 0


def test_chimeras_are_remembered_with_the_match(tmp_path) -> None:
    game = FakeGame(_profile())
    session = _session(game, memory=MatchMemory.load(tmp_path / "match.json", "x"))
    session._note_choice("chimera", "选一只奇美拉", "普攻/战技伤害增幅提升16%。努努斯", "agent", "")
    session._note_choice("chimera", "选一只奇美拉", "拖动到奇兽花园上使用。奇美拉投影仪", "agent", "")
    session._note_choice("supply", "选择补给", "治疗 藿藿", "agent", "")
    assert session.memory.invested == {"奇兽花园": 1}
    session.memory.save()
    assert MatchMemory.load(tmp_path / "match.json", "x").invested == {"奇兽花园": 1}


@pytest.mark.parametrize(("seen", "hp", "streak"), [
    (["22", "挑战结束", "3-4战斗", "火热连胜", "× 0", "28/72", "小队生命值49", "获得金币总览"], 49, 0),
    (["30", "挑战成功", "2-7", "火热连胜", "首领", "× 1", "Lv.7", "38/52", "小队生命值 87", "8"], 87, 3),
    (["挑战成功", "3-2战斗", "火热连胜", "×5", "小队生命值", "100", "利息"], 100, 5),
    (["挑战成功", "继续挑战"], None, 3),
])  # fmt: skip
def test_the_offer_after_a_fight_uses_the_numbers_of_the_result_page(seen, hp, streak) -> None:
    from types import SimpleNamespace

    game = FakeGame(_profile())
    session = _session(game, choices="agent")
    session._seen = GameState(plane=3, node=4, hp=69, gold=16, level=8, streak=3)
    session._hp, asked = None, []
    game.ask_choice = lambda reason, *_a: asked.append(reason) or ("continue", 1, "agent", "")
    session._note_result(SimpleNamespace(seen=seen))
    assert session._hp == hp and session._seen.streak == streak and session._won is ("挑战成功" in seen)
    session._ask_choice("encounter", "选择遭遇难度", ["遭遇其一", "遭遇其三"], session._stakes(session._seen), "", session._hp)
    assert "3-4 刚打完" in asked[0] and f"小队生命 {hp if hp is not None else '没读到'}" in asked[0]
    assert ("现在没有连胜" in asked[0]) == (streak == 0)


@pytest.mark.parametrize(("won", "hp", "lost"), [(True, 84, False), (False, 84, True), (None, 84, True), (None, 90, False)])
def test_a_win_that_costs_some_hp_is_not_a_loss(won, hp, lost) -> None:
    game = FakeGame(_profile())
    game.screen, game.sim.state.hp = "prep", hp
    session = _session(game)
    session._last_hp, session._won, session._attached = 88, won, True
    seen = []
    session._sync_board = lambda state: seen.append(state.last_fight_lost) or (_ for _ in ()).throw(KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        session._prepare(session._look())
    assert seen == [lost] and session._won is None


def test_item_numbers_are_kept_and_the_confirm_button_is_not() -> None:
    from types import SimpleNamespace

    from gamesight.autochess.session import _new_text

    def line(text, x, y):
        return TextLine(text, 0.99, Rect(x, y, 60, 24), ())

    look = SimpleNamespace(lines=[
        line("轮滑鞋", 700, 200), line("简易装备", 700, 240), line("速度增幅", 700, 300), line("5%", 900, 302), line("3", 40, 500),
        line("可合成列表", 700, 360), line("反重力皮靴", 700, 400), line("确认选择", 900, 700),
    ])  # fmt: skip
    assert _new_text(look, set(), "轮滑鞋") == "简易装备 速度增幅 5% 可合成列表 反重力皮靴"


@pytest.mark.parametrize("alone", [False, True])
def test_a_second_aura_goes_to_someone_who_has_none(alone) -> None:
    game = FakeGame(_profile())
    units = list(game.profile.units.values())
    game.screen = "protagonist"
    game.sim.state.put(Slot("front", 0), Unit(units[0], 3))
    if not alone:
        game.sim.state.put(Slot("front", 1), Unit(units[1], 1))
    game.auras = ("聚光灯 输出 该角色获得40%强度", "独角戏 输出 该角色获得50%强度")
    session = _session(game, choices="agent")
    session._seen, session._attached, session._mode_seen = game.sim.state.clone(), True, True
    game.aura_owners, game.answers = [units[0].name], ["2"]
    if alone:
        game.sim.state.back = [None] * 6
    for _ in range(6):
        look = session._look()
        if look.screen_id not in {"protagonist", "aura_swap"}:
            break
        session._handle(look.screen_id, look)
    assert game.screen == "prep" and len(game.asked) == 1
    assert session.memory.auras == ([units[0].name] if alone else [units[0].name, units[1].name])


def test_coming_back_while_picking_the_protagonist_uses_what_was_saved(tmp_path: Path) -> None:
    game, path = FakeGame(_profile(), nodes=9), tmp_path / "match.json"
    game.sim.state.last_node_of_plane = True
    game.auras = ("聚光灯 输出 该角色获得40%强度", "独角戏 输出 该角色获得50%强度")

    def stop(reason: str = "主角", *_a):
        if "主角" not in reason:
            return "continue", 2, "agent", ""
        raise ChessStuck("断了")

    game.ask_choice = stop
    with pytest.raises(ChessStuck):
        _session(game, MatchMemory(path, "s"), choices="agent").run()
    assert game.screen == "protagonist"
    asked: list[str] = []
    game.ask_choice = lambda reason, *_a: asked.append(reason) or stop()
    looked: list[str] = []
    click = game.click
    game.click = lambda x, y, reason: looked.append(reason) or click(x, y, reason)
    session = _session(game, MatchMemory.load(path, "s"), choices="agent")
    session._mode_seen = True
    with pytest.raises(ChessStuck):
        session.run()
    state = game.sim.state
    assert f"小队生命 {state.hp}，金币 {state.gold}，等级 {state.level}" in asked[0] and "可能偏低" not in asked[0]
    assert all(f"{unit.name}{unit.star}星" in asked[0] for unit in state.units())
    assert not any(reason.startswith("看看") for reason in looked)


def test_full_points_only_stop_the_mode_that_does_not_rank() -> None:
    def full(**options):
        game = FakeGame(_profile(), nodes=1)
        game.screen, game.points = "lobby", "18000/18000"
        return _session(game, **options).run()

    assert full(mode="standard").games == 1
    assert full(mode="overclock").games == 0
    assert full(mode="standard", skip_if_full=True).games == 0


def test_a_detail_panel_that_stays_open_is_closed_again() -> None:
    game, original, dropped = FakeGame(_profile(), nodes=2), None, []
    original = game.click

    def click(x, y, reason):
        if reason == "关掉角色详情" and len(dropped) < 3 and (not dropped or dropped[-1] != game.now):
            dropped.append(game.now)
            if len(dropped) % 2:
                return
        original(x, y, reason)

    game.click = click
    assert _session(game).run().games == 1 and dropped and game.asked == []


# ---- 接着打 ----


def _memory(tmp_path: Path) -> MatchMemory:
    return MatchMemory.load(tmp_path / "match.json", _profile().rules["season"])


def _drop_at(game: FakeGame, step: int, place: str = "title") -> None:
    """打完第 step 场就断线。"""

    after = game._after_battle

    def dropped() -> None:
        after()
        if game.step == step:
            game.after, game.screen, game.place = game.screen, "nowhere", place

    game._after_battle = dropped


def _come_back(game: FakeGame) -> None:
    game.screen, game.place, game.unfinished = "modes", "", game.running
    press = game.click

    def click(x, y, reason):
        press(x, y, reason)
        if game.screen != "modes":
            game.click = press
            game.screen = game.after

    game.click = click


@pytest.mark.parametrize("screen", ["prep", "shop", "battle", "environment", "guide", "leave", "modes", "lobby"])
def test_can_start_from_any_screen(screen) -> None:
    game = FakeGame(_profile(), nodes=2)
    game.screen, game.battle_frames = screen, 3
    assert _session(game).run().games == 1
    assert game.step == 2 and game.asked == []


def test_starting_on_the_last_result_does_not_count_it(tmp_path) -> None:
    game = FakeGame(_profile(), nodes=1)
    game.screen, game.after_result = "result", "environment"
    assert _session(game, _memory(tmp_path)).run().games == 1
    assert game.step == 1


def test_a_dropped_match_is_picked_up_with_guide_and_totals(tmp_path) -> None:
    game = FakeGame(_profile(), nodes=4)
    _drop_at(game, 2)
    with pytest.raises(GameInterrupted) as error:
        _session(game, _memory(tmp_path)).run()
    assert error.value.kind == "title"
    saved = _memory(tmp_path)
    assert saved.interrupted and saved.fights == 2 and saved.guide and saved.board
    _come_back(game)
    game.metrics = {}
    reads, read = [], game.click
    game.click = lambda x, y, reason: (reads.append(reason), read(x, y, reason))[1]
    summary = _session(game, saved).run()
    assert summary.games == 1 and game.metrics["chess_fights"] == 4 and game.metrics["chess_resumes"] == 1
    assert not any("看攻略" in reason for reason in reads)
    left = _memory(tmp_path)
    assert left.stage is None and left.guide is None and not left.interrupted


def test_dropping_twice_at_the_same_node_stops(tmp_path) -> None:
    game = FakeGame(_profile(), nodes=9)

    def dropping() -> ChessSession:
        session = _session(game, _memory(tmp_path))

        def drop(_state) -> None:
            game.after, game.screen, game.place = "prep", "nowhere", "left"

        session._fight = drop
        return session

    with pytest.raises(GameInterrupted) as first:
        dropping().run()
    assert first.value.kind == "left"
    _come_back(game)
    with pytest.raises(ChessStuck, match="连续两次") as stopped:
        dropping().run()
    assert stopped.value.expected


def test_memory_of_another_match_is_thrown_away(tmp_path) -> None:
    old = _memory(tmp_path)
    old.mode, old.stage, old.fights, old.guide = "standard", (2, 3), 11, {"title": "旧的", "units": [{"name": "流萤"}]}
    old.save()
    assert _memory(tmp_path).stage == (2, 3)
    game = FakeGame(_profile(), nodes=2)
    game.screen = "prep"
    _session(game, _memory(tmp_path)).run()
    assert game.metrics["chess_fights"] == 2 and "chess_resumes" not in game.metrics
    (tmp_path / "match.json").write_text('{"season": 1, "board": [3]}', encoding="utf-8")
    assert _memory(tmp_path).stage is None


def test_unfinished_unranked_match_is_finished_first() -> None:
    game = FakeGame(_profile(), nodes=1)
    game.screen, game.unfinished = "modes", "超频博弈 1-6"
    resumed = []
    press = game.click

    def click(x, y, reason):
        resumed.append(reason)
        press(x, y, reason)
        if "超频" in reason:
            game.unfinished = ""

    game.click = click
    game.after_result = "environment"
    assert _session(game, mode="standard").run().games == 2
    assert any("接着没打完的超频博弈" in reason for reason in resumed)
    assert game.metrics["chess_mode"] == "标准博弈" and not any("结算并" in reason or "放弃" in reason for reason in resumed)
    game = FakeGame(_profile(), nodes=1)
    game.screen, game.unfinished = "modes", "超频博弈 1-6"
    with pytest.raises(ChessStuck):
        _session(game, mode="standard", unfinished="stop").run()
    assert game.step == 0


def test_leaving_keeps_the_match() -> None:
    for screen in ("prep", "shop", "battle", "protagonist", "prep_aura"):
        game = FakeGame(_profile(), nodes=9)
        game.screen, game.battle_frames = screen, 3
        assert _session(game).leave()
        assert game.screen == "modes" and game.unfinished and game.step == (screen == "battle")
    game = FakeGame(_profile())
    with pytest.raises(ChessStuck, match="没有替你选") as stopped:
        _session(game).leave()
    assert stopped.value.expected and game.actions == 0


def test_place_is_told_from_the_chess_screens() -> None:
    game, workspace = FakeGame(_profile()), FOLDER.parents[2]
    for screen, place in {"prep": "match", "shop": "match", "result": "match", "lobby": "lobby", "modes": "modes", "nowhere": ""}.items():
        game.screen = screen
        game.frame()
        assert chess_place(workspace, "starrail", game.lines, (WIDTH, HEIGHT)) == place, screen
    assert chess_place(workspace, "nobody", game.lines, (WIDTH, HEIGHT)) == ""


def test_the_partner_window_is_given_time_to_close(monkeypatch) -> None:
    """确认后窗口淡出要一会儿，不能当成新的一次又选一遍。"""

    game = FakeGame(_profile())
    session = _session(game)
    clicks, looks = [], iter(["partners", "partners", "partners", "prep"])
    look = SimpleNamespace(screen_id="partners", frame=None, lines=[])
    line = TextLine("黄泉", 0.99, Rect(10, 10, 20, 10), ())
    monkeypatch.setattr(game, "click", lambda *_: None)
    monkeypatch.setattr(session, "_number", lambda *_: 1)
    monkeypatch.setattr(session.see, "lines_in", lambda *_: [line])
    monkeypatch.setattr(session.see, "look", lambda _frame: SimpleNamespace(screen_id=next(looks)))
    monkeypatch.setattr(session, "_press", lambda name, *_: clicks.append(name) or True)
    session._pick_partners(look)
    assert clicks == ["confirm_partners"] and next(looks, None) is None
    monkeypatch.setattr(session.see, "look", lambda _frame: SimpleNamespace(screen_id="prep"))
    with pytest.raises(LookAgain):
        session._pick_partners(look)


def test_naming_one_unit_for_a_bond_is_the_same_window() -> None:
    import json
    import re

    ui = json.loads(Path("workspace/games/starrail/autochess/ui.json").read_text("utf-8"))
    screen = next(item for item in ui["screens"] if item["id"] == "partners")
    for text, count in [("任命1名角色，使其成为巡海游侠", "1"), ("请选择2个角色", "2")]:
        assert any(word in text for word in screen["all"][0][0].split("|"))
        assert re.search(ui["regions"]["partners_hint"]["pattern"], text).group(1) == count


def test_the_last_pages_say_what_was_won() -> None:
    game = FakeGame(_profile())
    game.screen = "result"
    session = _session(game)
    session._look()
    game.lines = []
    for text, box in [
        ("A1青铜1", "0.28 0.45 0.06 0.03"), ("超频博弈", "0.21 0.45 0.06 0.03"), ("晋升点", "0.16 0.724 0.04 0.03"),
        ("1000+1500", "0.31 0.726 0.07 0.03"), ("积分", "0.16 0.612 0.03 0.03"), ("18000", "0.34 0.612 0.04 0.03"),
        ("下一页", "0.48 0.815 0.04 0.03"),
    ]:  # fmt: skip
        game._write(text, box)
    look = session.see.look(np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8))
    assert look.screen_id == "result_sum"
    told = {}
    session.device.metric = lambda _key, label, value, *_unit: told.__setitem__(label, value)
    session._note_gains(look)
    assert told == {"结算页写的模式和难度": "超频博弈 A1青铜1", "结算：晋升点": "1000+1500", "结算：积分": "18000"}


def test_red_numbers_are_read_by_their_colour(monkeypatch) -> None:
    """备战席满了，「7/7」变成红字，直接认什么都认不出来。"""

    session = _session(FakeGame(_profile()))
    see, frame = session.see, np.zeros((1080, 1920, 3), np.uint8)
    frame[:] = (170, 50, 60)
    frame[240:270, 900:1000] = (70, 60, 250)
    seen = []

    def read(image, _box):
        dark = image[255, 950].astype(int)
        seen.append(tuple(dark))
        return [TextLine("7/7", 0.95, Rect(900, 240, 100, 30), ())] if dark.max() < 100 and image[230, 700].min() == 255 else []

    monkeypatch.setattr(see, "_read_tight", read)
    monkeypatch.setattr(see, "read_lines", lambda *_a: [])
    assert see.read_region(frame, "team").value == (7, 7) and len(seen) == 4


def test_the_result_page_is_given_time_to_show_its_button() -> None:
    """评价和职级的动画放完，「下一步」才出来；早几秒没看到不用叫人。"""

    game = FakeGame(_profile())
    game.screen = "result"
    write, seen = game._write, []

    def late(text, *args, **kwargs):
        if text == "下一步" and game.screen == "result":
            seen.append(text)
            if len(seen) <= 4:
                return None
        return write(text, *args, **kwargs)

    game._write = late
    session = _session(game)
    asked = []
    session._help = asked.append
    session._finish_game(session._look())
    assert asked == [] and len(seen) > 4 and game.screen != "result"


def test_a_result_button_that_is_never_read_is_clicked_by_its_place() -> None:
    """彩带一直飘着，字始终认不出来：页面认准了就按位置点，不叫人。"""

    game = FakeGame(_profile())
    game.screen = "result"
    write, original, spots = game._write, game.click, []
    game._write = lambda text, *args, **kwargs: None if text == "下一步" else write(text, *args, **kwargs)

    def click(x, y, reason):
        if game.screen != "result":
            return original(x, y, reason)
        spots.append((x / WIDTH, y / HEIGHT))
        game.screen = game.after_result

    game.click = click
    session, asked = _session(game), []
    session._help = asked.append
    session._finish_game(session._look())
    assert asked == [] and len(spots) == 1 and game.screen != "result"
    assert 0.46 < spots[0][0] < 0.54 and 0.81 < spots[0][1] < 0.85


def test_the_report_uses_the_health_and_rank_shown_at_the_very_end() -> None:
    """最后一战扣的生命、刚升的职级只在结算页上；报告不能停在战前的数。"""

    game = FakeGame(_profile())
    game.screen = "result"
    session = _session(game)
    session.summary.hp = 56
    session._standing["rank"] = ["A6 投资大师1"]
    look = session._look()
    for text, box in (("小队生命值 31", "0.45 0.262 0.10 0.025"), ("职级晋升+1", "0.35 0.68 0.08 0.03"), ("投资大师2", "0.58 0.68 0.06 0.03")):
        game._write(text, box)
    look.lines = list(game.lines)
    session._note_standing(look)
    session._report()
    assert game.metrics["chess_hp"] == 31 and game.metrics["chess_rank"] == "A6 投资大师1 → 投资大师2"
    assert game.metrics["chess_promoted"] == "投资大师2"


def test_a_damage_aura_and_a_support_aura_go_to_different_people() -> None:
    """输出类不给奶妈，辅助类不占主 C 的光环位；没写哪类的照旧给主 C。"""

    game = FakeGame(_profile())
    session, units = _session(game), game.profile.units
    strategy = game.profile.strategy["choices"]
    healer = next(info for info in units.values() if "治疗" in info.bonds)
    others = [info for info in units.values() if not set(info.bonds) & set(strategy["support_bonds"]) and info.name not in strategy["support_units"]]
    main, plain = others[:2]
    state = game.sim.state
    state.put(Slot("front", 0), Unit(main, 1))
    state.put(Slot("front", 1), Unit(healer, 3))  # 战力最高
    state.put(Slot("front", 2), Unit(plain, 2))
    session._seen = state.clone()
    session.planner.power = lambda unit: unit.star  # 只看星级，好确认不是靠战力挑的
    session.planner.target = session.planner.followed = SimpleNamespace(carries=frozenset({main.name}))

    def given(text: str) -> str:
        return session._aura_unit(text)[1].name

    assert given("战技精英 战技输出 该角色获得30%伤害增幅") == main.name
    assert given("心灵激励师 速度辅助 该角色获得20%速度增幅") == healer.name
    assert given("双数跃迁 升星 该角色在进入战斗前升星") == main.name
    session.memory.auras.append(main.name)
    assert given("战技精英 战技输出 该角色获得30%伤害增幅") == plain.name


def test_a_dearer_refresh_is_paid_at_the_price_on_the_button() -> None:
    game = FakeGame(_profile(), nodes=1)
    game.sim.state.refresh_cost, game.sim.state.gold, game.show_cost = 3, 9, True
    session = ChessSession(game.profile, game, game.see, Options())
    state = GameState(gold=9)
    game.screen = "shop"
    session._note_free_refresh(state, game.frame())
    assert state.refresh_cost == 3 and not state.free_refresh
    assert session._do_refresh(Action("refresh"), state)
    assert state.gold == game.sim.state.gold == 6


def test_where_a_unit_stands_is_kept_for_the_next_run(monkeypatch) -> None:
    game = FakeGame(_profile(), nodes=1)
    bare = next(name for name, info in game.profile.units.items() if not info.position)
    shot = np.zeros((2, 2, 3)).tolist()
    saved = {"area": "bench", "name": bare, "star": 1, "items": 0, "trial": False, "stars": 1, "signature": shot}
    session = _session(game)
    session.memory.mode, session.memory.stage = session.mode, (1, 1)
    session.memory.board = [{**saved, "index": 0, "position": "back"}, {**saved, "index": 1}]
    monkeypatch.setattr(MatchMemory, "fits", lambda *_args: True)
    session._attach((1, 1))
    # 记着该站后台的接着用；老存档里没记的不用，之后会点开重新看
    assert session._board[Slot("bench", 0)].unit.info.position == "back"
    assert Slot("bench", 1) not in session._board


def test_tea_break_is_a_node_without_a_fight(monkeypatch) -> None:
    """「幕后茶歇」：备战画面的按钮换成它，点进去二选一，再在对话里选；不算打了一场。"""

    game = FakeGame(_profile())
    session, see = _session(game), game.see

    def look(*texts: tuple[str, str]) -> object:
        game.lines, frame = [], np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)
        for text, box in texts:
            game._write(text, box)
        return see.look(frame), frame

    back = ("返回备战界面", "0.89 0.045 0.08 0.03")
    page, _ = look(("商店", "0.83 0.90 0.04 0.02"), ("幕后茶歇", "0.91 0.68 0.07 0.03"), ("幕后茶歇", "0.63 0.08 0.04 0.02"))
    assert page.screen_id == "prep" and see.find_button(page, "fight") is not None
    page, _ = look(
        back, ("幕后茶歇", "0.47 0.14 0.06 0.02"), ("濯洗小犬", "0.17 0.59 0.06 0.02"), ("想濯洗伙伴身上的糖渍", "0.10 0.65 0.18 0.02"), ("聊一聊", "0.18 0.76 0.04 0.02"),
        ("享用茶歇", "0.77 0.59 0.06 0.02"), ("回复20小队生命值", "0.75 0.71 0.10 0.02"), ("摇一摇", "0.78 0.76 0.04 0.02"),
    )
    options = see.read_options(page)
    assert page.screen_id == "tea" and [text.split()[0] for text, _box in options] == ["濯洗小犬", "享用茶歇"]
    assert all(box.y > 0.74 * HEIGHT for _text, box in options) and options[0][1].x < WIDTH / 2 < options[1][1].x  # 点的是各自的按钮

    talk = [back, ("不过还是沾到些糖渍", "0.675 0.40 0.20 0.02"), ("使出苍龙濯世吧", "0.598 0.48 0.02 0.02"), ("洗去一个敌方词", "0.598 0.535 0.02 0.02"), ("缀", "0.598 0.56 0.02 0.02"), ("返回", "0.598 0.665 0.02 0.02")]
    page, frame = look(*talk)
    assert page.screen_id == "tea_talk"
    assert [text for text, _box in see.read_options(page)] == ["使出苍龙濯世吧 洗去一个敌方词 缀", "返回"]
    for top in (0.47, 0.55):  # 标题条
        frame[round(top * HEIGHT) : round((top + 0.03) * HEIGHT), WIDTH // 2 :] = (210, 80, 85)
    assert len(see.read_options(page)) == 3  # 挨得近也按标题条分开

    page, _ = look(
        ("汪汪丹会帮你冲洗掉一个敌人词缀", "0.45 0.082 0.18 0.02"), ("融资危机", "0.46 0.135 0.06 0.02"), ("刷新商店的基础价格变为3金", "0.45 0.18 0.08 0.02"),
        ("应激反应", "0.63 0.135 0.06 0.02"), ("行动提前", "0.62 0.21 0.06 0.02"), ("确认选择", "0.74 0.465 0.08 0.02"), ("选择禁用", "0.46 0.345 0.06 0.02"), ("商店", "0.83 0.90 0.04 0.02"),
    )
    assert page.screen_id == "affix" and [text.split()[0] for text, _box in see.read_options(page)] == ["融资危机", "应激反应"]
    assert see.find_button(page, "confirm_affix") is not None

    page, _ = look(
        ("请选择1个强化效果", "0.50 0.12 0.09 0.02"), ("反击模组下的改装概率提高", "0.30 0.24 0.08 0.02"), ("反击模组", "0.30 0.335 0.08 0.02"), ("导弹模组下的改装概率提高", "0.50 0.24 0.08 0.02"),
        ("导弹模组", "0.50 0.335 0.08 0.02"), ("确认选择", "0.74 0.53 0.08 0.02"), ("详情", "0.33 0.385 0.04 0.02"), ("商店", "0.83 0.90 0.04 0.02"), ("出战", "0.91 0.68 0.07 0.03"),
    )
    assert page.screen_id == "module" and [text.split()[-1] for text, _box in see.read_options(page)] == ["反击模组", "导弹模组"]

    page, _ = look(
        ("请选择一个羁绊加入", "0.495 0.115 0.10 0.02"), ("召唤", "0.345 0.315 0.03 0.02"), ("治疗", "0.47 0.315 0.03 0.02"), ("连击", "0.594 0.315 0.03 0.02"), ("反击", "0.72 0.315 0.03 0.02"),
        ("确认选择", "0.75 0.543 0.05 0.02"), ("详情", "0.35 0.365 0.03 0.02"), ("出战", "0.93 0.685 0.03 0.03"),
    )
    assert page.screen_id == "bond_join" and [text for text, _box in see.read_options(page)] == ["召唤", "治疗", "连击", "反击"]  # 两个字也是选项
    assert see.find_button(page, "confirm_bond_join") is not None


def test_the_back_row_moves_over_when_a_twin_is_summoned() -> None:
    """丹恒会在后台最左边召唤一个分身：六格整排往右挪，分身不能当成自己的角色去点、去拖。"""

    game = FakeGame(_profile(), nodes=2)
    game.screen, game.twin = "prep", True
    still, shifted = FakeGame(_profile()), game.frame()
    assert game.see.slot_center("back", 0, (WIDTH, HEIGHT), shifted)[0] - still.see.slot_center("back", 0, (WIDTH, HEIGHT), still.frame())[0] == pytest.approx(0.036 * WIDTH, abs=2)
    infos = [info for info in game.profile.units.values() if info.position == "back"][:3]
    for index, info in enumerate(infos):
        game.sim.state.put(Slot("back", index), Unit(info, 1))
    session = _session(game)
    view = GameState()
    session._sync_board(view)
    assert [unit.name for _slot, unit in view.slots("back")] == [info.name for info in infos]
    assert session.run().fights == 2 and game.asked == []


@pytest.mark.parametrize(("pets", "first"), [(1, 0.2766), (2, 0.2375)])
def test_a_pet_on_the_right_of_the_back_row_is_left_alone(pets: int, first: float) -> None:
    """「伙伴总动员」送的佩佩占着最右边一格和一个上场人数，但不是角色：点开没有详情，也不能换、不能卖。"""

    game = FakeGame(_profile(), nodes=2)
    game.screen, game.pet = "prep", pets
    infos = [info for info in game.profile.units.values() if info.position == "back"][:2]
    for index, info in enumerate(infos):
        game.sim.state.put(Slot("back", index), Unit(info, 1))
    frame = game.frame()
    assert game.see.guests(frame) == pets and not FakeGame(_profile()).see.guests(np.full((HEIGHT, WIDTH, 3), 40, dtype=np.uint8))
    assert game.see.slot_center("back", 0, (WIDTH, HEIGHT), frame)[0] == pytest.approx(first * WIDTH, abs=2)
    session = _session(game)
    view = session._read_state(frame)
    assert (view.capacity, view.guests) == (game.sim.state.capacity, pets)
    session._sync_board(view)
    assert [unit.name for _slot, unit in view.slots("back")] == [info.name for info in infos]
    assert session.run().fights == 2 and game.asked == []


def test_dark_items_and_busy_backgrounds_are_told_apart_by_the_frame() -> None:
    see, frame = PlainPerception(_profile()), np.full((1080, 1920, 3), 40, dtype=np.uint8)
    rows, columns = np.mgrid[0:1080, 0:1920]
    frame[(rows + columns // 3) % 90 < 45] = (30, 25, 170)  # 幕布的斜条纹，对比比暗色图标还强
    assert not any(see.occupied(frame, "items", index) for index in range(6))
    for index, lift in ((0, 0), (1, 24)):  # 上面没有道具时整列往上提一点
        x, y = see.slot_center("items", index, (1920, 1080))
        frame[y - lift - 36 : y - lift + 36, x - 36 : x + 36] = 190
        frame[y - lift - 34 : y - lift + 34, x - 34 : x + 34] = 45
    assert [see.occupied(frame, "items", index) for index in range(6)] == [True, True, False, False, False, False]


def _dressed_game() -> FakeGame:
    game = FakeGame(_profile(), nodes=2)
    game.screen, state = "prep", game.sim.state
    state.plane, state.bench, state.capacity = 2, [None] * 9, 3
    for index, info in enumerate(list(game.profile.units.values())[:3]):
        state.put(Slot("front" if index < 2 else "back", index), Unit(info, 2))
    return game


def test_the_luck_token_goes_to_the_best_character_and_unknown_tools_are_left() -> None:
    game = _dressed_game()
    game.tools = ["拆装扳手", "没见过的道具", "好运令牌"]
    session = _session(game)
    session.run()
    assert game.gifted and game.taken in game.items and game.tools == ["拆装扳手", "没见过的道具"]
    assert sorted(game.tools_read) == sorted(["拆装扳手", "没见过的道具", "好运令牌"])  # 每样只点开看一次
    assert len(game.asked) == 1 and f"这件装备是给 {game.gifted}（2 星，在" in game.asked[0]


def test_the_furnace_is_used_only_on_items_nobody_can_wear() -> None:
    game = _dressed_game()
    game.tools, game.sim.state.spare_items = ["拆装扳手", "冶金炉"], 1
    _session(game).run()
    assert "冶金炉" in game.tools  # 穿得上就不用

    game = _dressed_game()
    game.tools, game.sim.state.spare_items, game.useless_items = ["拆装扳手", "冶金炉"], 1, 1
    _session(game).run()
    assert game.tools == ["拆装扳手"] and game.useless_items == 0
    assert any(unit.items for unit in game.sim.state.units())


def test_an_item_the_furnace_cannot_change_is_not_tried_again_every_node() -> None:
    game = _dressed_game()
    game.tools, game.sim.state.spare_items, game.useless_items, game.stubborn = ["冶金炉"], 1, 1, True
    session = _session(game)
    session.run()
    assert game.furnace_tries == 1 and game.tools == ["冶金炉"]


def test_the_wrench_takes_gear_off_a_benched_character() -> None:
    game = _dressed_game()
    spare = list(game.profile.units.values())[0]
    game.sim.state.put(Slot("bench", 4), Unit(spare, 1, 3))
    game.tools = ["拆装扳手"]
    _session(game).run()
    assert game.stripped == [spare.name] and not game.tools
    assert sum(unit.items for unit in game.sim.state.units("front", "back")) >= 3


def test_worn_gear_is_counted_from_the_picture() -> None:
    game = _dressed_game()
    game.sim.state.put(Slot("bench", 8), Unit(list(game.profile.units.values())[4], 1, 2))
    game.sim.state.put(Slot("front", 1), Unit(list(game.profile.units.values())[1], 2, 3))
    frame = game.frame()
    assert [game.see.worn(frame, "bench", 8), game.see.worn(frame, "front", 1), game.see.worn(frame, "front", 0)] == [2, 3, 0]


def test_a_button_that_flickers_is_looked_for_again(monkeypatch) -> None:
    session, answers = _session(FakeGame(_profile())), iter([False, False, True])
    monkeypatch.setattr(session, "_press", lambda *_a: next(answers))
    assert session._press_soon("buy_exp", "升级")
    monkeypatch.setattr(session, "_press", lambda *_a: False)
    assert not session._press_soon("buy_exp", "升级")


@pytest.mark.parametrize("stage", [(1, 7), (2, 5), (3, 4)])
def test_encounters_are_never_made_harder_for_a_reward(monkeypatch, stage) -> None:
    game = FakeGame(_profile())
    session = ChessSession(game.profile, game, game.see, Options(choices="agent"))
    session.memory.stage = stage
    texts = ["遭遇其三 奖励预览 金币", "遭遇其一 奖励预览 金币"]
    look = SimpleNamespace(screen_id="encounter", screen=SimpleNamespace(name="选择遭遇难度"), frame=game.frame(), lines=[], size=(WIDTH, HEIGHT))
    clicked = []
    monkeypatch.setattr(session, "_look", lambda: SimpleNamespace(screen_id="prep"))
    monkeypatch.setattr(session, "_hp_now", lambda _look: 85)
    monkeypatch.setattr(session.see, "read_options", lambda _look: [(text, Rect(index * 100, 0, 10, 10)) for index, text in enumerate(texts)])
    monkeypatch.setattr(session, "_ask_choice", lambda *_a: pytest.fail("不用问"))
    monkeypatch.setattr(game, "click", lambda x, y, reason="": clicked.append(x))
    session._choose("encounter", look)
    assert clicked == [105]


def test_bond_cards_left_of_the_one_with_a_reward_waiting_are_read_too(monkeypatch) -> None:
    game, at, drags = FakeGame(_profile()), {}, []
    game.screen = "lobby"
    cards = {"阵营": ["云上五骁", "仙舟舰队"], "流派": ["反击", "击破", "守护", "群攻", "治疗"]}
    session = ChessSession(game.profile, game, game.see, Options(goal="links"), links=LinkStore(None, ""))

    def drag(start, end, reason) -> None:
        drags.append(end[0] > start[0])
        tab = game.link_tab
        at[tab] = max(0, min(len(cards[tab]) - 1, at.get(tab, 0) + (-1 if end[0] > start[0] else 1)))

    def read(_look, _profile) -> list[LinkTask]:
        spot = at.setdefault(game.link_tab, {"阵营": 0, "流派": 3}[game.link_tab])  # 群攻的奖励没领，一打开就停在它那里
        return [LinkTask(cards[game.link_tab][spot], 4)]

    monkeypatch.setattr(game, "drag", drag)
    monkeypatch.setattr("gamesight.autochess.session.parse_links", read)
    monkeypatch.setattr("gamesight.autochess.session.read_total", lambda look: (0, 140))
    session._read_links()
    assert {task.bond for task in session.links.tasks} == set(sum(cards.values(), [])) and True in drags
    at.clear(), drags.clear()
    game.screen = "lobby"
    monkeypatch.setattr("gamesight.autochess.session.read_total", lambda look: (0, 80))
    session._read_links()
    assert True not in drags  # 往右翻一遍就够数，不再回头


@pytest.mark.parametrize(
    ("words", "visits", "clicked"),
    [(["星穹列车，跃迁！"], 1, "bond_shop"), (["星穹列车，跃迁！"], 2, "bond_shop_gift"), ([], 3, "bond_shop_gift"), (["速度增幅I", "15", "星期日", "35"], 2, "bond_shop")],
)
def test_the_free_card_is_taken_when_the_bond_shop_will_not_close(monkeypatch, words, visits, clicked) -> None:
    session, clicks = _session(FakeGame(_profile())), []
    look = SimpleNamespace(screen_id="bond_shop", frame=None, size=(WIDTH, HEIGHT))
    monkeypatch.setattr(session, "_look", lambda: look)
    monkeypatch.setattr(session.see, "read_region", lambda *_a, **_k: Reading("0", 1.0, 0))
    monkeypatch.setattr(session.see, "lines_in", lambda *_a: [TextLine(text, 1.0, Rect(i * 10, 0, 5, 5), ()) for i, text in enumerate(words)])
    monkeypatch.setattr(session, "_click_point", lambda name, _reason: clicks.append(name))
    session._visits["bond_shop"] = visits
    session._bond_shop(look)
    assert clicks == [clicked]


@pytest.mark.parametrize(("before", "read", "again", "sure"), [(100, 6, [90, 90, 90], 90), (100, 27, [27, 27], 27), (None, 6, [90], 90), (92, 90, None, 90)])
def test_a_sudden_loss_of_hp_is_read_again(monkeypatch, before, read, again, sure) -> None:
    session = _session(FakeGame(_profile()))
    session._hp = before
    monkeypatch.setattr(session.see, "read_again", lambda *_a: again if again is not None else pytest.fail("没少多少，不用核对"))
    assert session._sure_hp(read, None) == sure


def test_a_window_covering_the_board_is_not_blamed_on_the_item() -> None:
    """上阵凑够羁绊，选择窗口晚一步弹出来：装备和道具拖不动，不能记成谁都穿不上。"""

    game = _dressed_game()
    game.tools, game.sim.state.spare_items = ["冶金炉"], 1
    session = _session(game)
    view = game.sim.state.clone()
    view.tools = ["冶金炉"]
    wear = session.planner._equip(view)
    game.drag, game.screen = lambda start, end, reason: None, "armory"
    with pytest.raises(LookAgain):
        session._do_equip(wear, view)
    with pytest.raises(LookAgain):
        session._do_tool(Action("tool", index=0, target=Slot("items", 0), reason="换一件"), view)
    assert not session._unfit and not session._stubborn and not session.planner.refused


def test_gold_misread_by_one_way_of_reading_is_outvoted(monkeypatch) -> None:
    """真机：80 只有放大读法认成 30，另外几种都对；读错了买完会当成没买成，之后就不买了。"""

    see = Perception(_profile())
    monkeypatch.setattr(see, "item", lambda kind, name: {"box": "0.85 0.84 0.03 0.04", "read": "number", "double_check": True})
    monkeypatch.setattr(see, "_read_tight", lambda frame, box: [30 if box.startswith("0.85 ") else 80])
    monkeypatch.setattr(see, "read_lines", lambda frame, box: [80])
    monkeypatch.setattr(see, "_interpret", lambda entry, lines: Reading(str(lines[0]), 0.9, lines[0]))
    assert see.read_region(np.zeros((1080, 1920, 3), np.uint8), "gold").value == 80
    monkeypatch.setattr(see, "_read_tight", lambda frame, box: [80])
    assert see.read_region(np.zeros((1080, 1920, 3), np.uint8), "gold").value == 80


@pytest.mark.parametrize("icon_right", [1617, 1632, 1625])
def test_the_number_after_a_centred_icon_is_read_from_the_icon_on(icon_right: int) -> None:
    """金币图标和数字整体居中：三位数时图标更靠左。框要从图标右边开始，不能切掉头一位。"""

    see = Perception(_profile())
    entry = {"box": "0.8150 0.8380 0.0620 0.0442", "after_icon": [8, 35]}
    frame = np.full((1080, 1920, 3), 25, np.uint8)
    assert see._box(frame, entry) == entry["box"]  # 没有图标就按原来的框
    frame[898:945, icon_right - 48 : icon_right] = (40, 180, 230)
    frame[908:935, icon_right + 6 : icon_right + 60] = 210
    x, _y, width, _h = (float(value) for value in see._box(frame, entry).split())
    assert abs(x * 1920 - icon_right) <= 1 and abs((x + width) * 1920 - 0.877 * 1920) <= 1


@pytest.mark.parametrize("lower", [9, 24])
def test_a_character_that_cannot_be_sold_is_still_read(lower) -> None:
    """面板少一排按钮就往下挪，挪多少不固定；露出来的商店金币不能当成售价。"""

    texts = {"卡芙卡": (995, 143 + lower), "5": (1200, 132 + lower), "前台": (1019, 171 + lower), "星核猎手 持续伤害": (960, 203 + lower), "推荐": (985, 585 - lower), "17": (1100, 607), "备战阶段": (290, 24)}

    class Reader:
        def read(self, frame, region=None, lang=""):
            rolled = int(frame[0, 0, 0])  # 每一行的颜色就是行号，看第一行就知道画面被挪了多少
            found = []
            for text, (x, y) in texts.items():
                box = Rect(x, y - rolled, 40, 18)
                if frame[box.y, 0, 1] and (region is None or (region.x <= x + 20 < region.x + region.width and region.y <= box.y + 9 < region.y + region.height)):
                    found.append(TextLine(text, 0.99, box))
            return found

    frame = np.ones((720, 1280, 3), np.uint8)
    frame[:, :, 0] = (np.arange(720) % 251)[:, None]
    for x in (1080, 1092):  # 面板顶上两颗蓝星
        frame[112 + lower : 119 + lower, x : x + 6, 2] = 250
    see = PlainPerception(_profile(), reader=Reader())
    assert see.look(frame).screen_id == "detail"
    detail = see.read_detail(frame)
    assert (detail.info.name, detail.info.cost, detail.info.position, detail.price, detail.star) == ("卡芙卡", 5, "front", None, 2)


def test_a_board_locked_before_a_crash_goes_straight_to_the_fight() -> None:
    game = FakeGame(_profile(), nodes=6)
    with pytest.raises(ChessStuck):
        _session(game, max_rounds=2).run()
    game.locked, original, clicked = True, game.click, []

    def click(x, y, reason):
        clicked.append(reason)
        if reason == "打开商店" and game.locked:
            return
        if reason == "出战":
            game.locked = False
        original(x, y, reason)

    game.click = click
    game.see._detail_stars = lambda frame: game.sim.state.at(game.detail).star
    assert _session(game).run().games == 1 and game.asked == []
    before = clicked[: clicked.index("出战")]
    assert before.count("打开商店") == 3 and not any(word.startswith(("买", "卖", "刷新")) for word in before)
