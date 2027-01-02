"""单游戏战斗适配器插件注册与抽象战斗动作翻译层。"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

from gamesight.combat.models import (
    CombatCompletionSpec,
    CombatProfile,
    CombatSquadSlot,
    CombatTriggerRule,
    HudIndicatorSpec,
)

_ABSTRACT_CALL = re.compile(r"^([a-zA-Z_][a-zA-Z0-9_]*)\((.*)\)$")


def _parse_call(expr: str) -> tuple[str, list[str], dict[str, str]] | None:
    text = expr.strip()
    m = _ABSTRACT_CALL.match(text)
    if not m:
        return None
    name = m.group(1).strip().lower()
    raw_args = m.group(2).strip()
    pos: list[str] = []
    kw: dict[str, str] = {}
    if raw_args:
        for chunk in raw_args.split(","):
            part = chunk.strip()
            if not part:
                continue
            if "=" in part:
                k, v = part.split("=", 1)
                kw[k.strip().lower()] = v.strip().strip("\"'")
            else:
                pos.append(part.strip("\"'"))
    return name, pos, kw


@dataclass(frozen=True, slots=True)
class AdapterInfo:
    id: str
    name: str
    description: str
    game_hints: tuple[str, ...] = ()

    def json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "game_hints": list(self.game_hints),
        }


class CombatAdapter:
    """单游戏战斗适配器基类，屏蔽不同游戏的按键、大招释放方式和预设 HUD 区别。"""

    info = AdapterInfo(
        id="generic",
        name="通用小队适配器",
        description="支持 1~4 号位或按职能调用技能/大招，原生支持任意标准步骤与触发插轴。",
    )

    def default_indicators(self) -> list[HudIndicatorSpec]:
        return [
            HudIndicatorSpec(
                id="target_alive",
                label="战斗目标存活文字",
                kind="ocr_text",
                region="0.02 0.20 0.28 0.22",
                pattern="击败|敌人",
                check_interval_seconds=0.9,
            ),
            HudIndicatorSpec(
                id="combo_ready",
                label="连携/高亮提示色块",
                kind="hsv_ratio",
                region="0.60 0.72 0.16 0.18",
                color_preset="gold",
                threshold=0.22,
            ),
            HudIndicatorSpec(
                id="low_hp",
                label="主控低血量预警",
                kind="hsv_ratio",
                region="0.40 0.90 0.20 0.04",
                color_preset="red",
                threshold=0.20,
            ),
        ]

    def default_squad(self) -> list[CombatSquadSlot]:
        return [
            CombatSquadSlot(slot=1, role="main_dps", skill_key="1", ultimate_key="1", combo_key="E", prefer_hold_ultimate=True),
            CombatSquadSlot(slot=2, role="sub_dps", skill_key="2", ultimate_key="2", combo_key="E", prefer_hold_ultimate=True),
            CombatSquadSlot(slot=3, role="breaker", skill_key="3", ultimate_key="3", combo_key="E", prefer_hold_ultimate=True),
            CombatSquadSlot(slot=4, role="support", skill_key="4", ultimate_key="4", combo_key="E", prefer_hold_ultimate=True),
        ]

    def _find_slot(
        self,
        profile: CombatProfile,
        *,
        slot: int | None = None,
        role: str = "",
        character: str = "",
    ) -> CombatSquadSlot:
        clean_char = character.strip().lower()
        if clean_char:
            for item in profile.squad:
                if item.character_id.lower() == clean_char or item.character_name.lower() == clean_char:
                    return item
        if slot is not None:
            for item in profile.squad:
                if item.slot == slot:
                    return item
            return CombatSquadSlot(slot=slot, skill_key=str(slot), ultimate_key=str(slot))
        clean_role = role.strip().lower()
        for item in profile.squad:
            if item.role == clean_role:
                return item
        return profile.squad[0] if profile.squad else CombatSquadSlot(slot=1, skill_key="1", ultimate_key="1")

    def resolve_step(self, expr: str, profile: CombatProfile, *, tempo: float = 1.0) -> list[str]:
        """把高层抽象战斗动作翻译成底层原子步骤序列，非抽象步骤原样保留并按 tempo 调整延时。"""
        parsed = _parse_call(expr)
        if parsed is None:
            return [expr]
        name, pos, kw = parsed

        if name in {"sleep", "hold_key"}:
            return [self._scale_timing_step(expr, tempo)]

        if name in {"cast_slot", "cast_role", "cast_char"}:
            if name == "cast_char":
                char_key = kw.get("character") or kw.get("name") or (pos[0] if pos else "")
                action_type = (kw.get("kind") or kw.get("action") or (pos[1] if len(pos) > 1 else "skill")).lower()
                target = self._find_slot(profile, character=char_key)
            elif name == "cast_slot":
                slot_num = int(kw.get("slot") or (pos[0] if pos else "1"))
                action_type = (kw.get("kind") or kw.get("action") or (pos[1] if len(pos) > 1 else "skill")).lower()
                target = self._find_slot(profile, slot=slot_num)
            else:
                role_name = kw.get("role") or (pos[0] if pos else "main_dps")
                action_type = (kw.get("kind") or kw.get("action") or (pos[1] if len(pos) > 1 else "skill")).lower()
                target = self._find_slot(profile, role=role_name)
            return self._translate_slot_action(target, action_type, tempo=tempo)

        if name == "combo_link":
            key = kw.get("key") or (pos[0] if pos else "E")
            return [f'press_scan_codes(scan_code="{key}")', f"sleep(seconds={round(0.25 * tempo, 3)})"]

        if name == "basic_attack":
            seconds = max(0.2, float(kw.get("seconds") or (pos[0] if pos else "1.0")) * tempo)
            return self._translate_basic_attack(seconds)

        if name == "dodge":
            key = kw.get("key") or (pos[0] if pos else "Shift")
            return [f'press_scan_codes(scan_code="{key}")', f"sleep(seconds={round(0.25 * tempo, 3)})"]

        return [expr]

    def _scale_timing_step(self, expr: str, tempo: float) -> str:
        if abs(tempo - 1.0) < 1e-3:
            return expr
        return re.sub(
            r"(seconds\s*=\s*)([0-9]+(?:\.[0-9]+)?)",
            lambda m: f"{m.group(1)}{round(float(m.group(2)) * tempo, 3)}",
            expr,
        )

    def _translate_slot_action(self, target: CombatSquadSlot, action_type: str, *, tempo: float) -> list[str]:
        if action_type == "ultimate":
            key = target.ultimate_key or str(target.slot)
            if target.prefer_hold_ultimate:
                return [
                    f'hold_key(scan_code="{key}", seconds={round(0.6 * tempo, 3)})',
                    f"sleep(seconds={round(0.35 * tempo, 3)})",
                ]
            return [
                f'press_scan_codes(scan_code="{key}")',
                f"sleep(seconds={round(0.35 * tempo, 3)})",
            ]
        if action_type == "combo":
            key = target.combo_key or "E"
            return [
                f'press_scan_codes(scan_code="{key}")',
                f"sleep(seconds={round(0.25 * tempo, 3)})",
            ]
        key = target.skill_key or str(target.slot)
        return [
            f'press_scan_codes(scan_code="{key}")',
            f"sleep(seconds={round(0.3 * tempo, 3)})",
        ]

    def _translate_basic_attack(self, seconds: float) -> list[str]:
        steps: list[str] = []
        elapsed = 0.0
        while elapsed < seconds:
            steps.append("input_mouse_down(button=\"left\")")
            steps.append("sleep(seconds=0.06)")
            steps.append("input_mouse_up(button=\"left\")")
            steps.append("sleep(seconds=0.18)")
            elapsed += 0.24
        return steps


class EndfieldCombatAdapter(CombatAdapter):
    """《明日方舟：终末地》战斗适配器：支持 1~4 战技、E 连携技与长按 1~4 终结技。"""

    info = AdapterInfo(
        id="endfield",
        name="终末地 (Endfield) 小队连携适配器",
        description="针对终末地即时小队战技(1-4)、连携弹窗(E)及长按终结技优化，支持微区脱战与裂隙判定。",
        game_hints=("game_02", "endfield"),
    )

    def default_indicators(self) -> list[HudIndicatorSpec]:
        return [
            HudIndicatorSpec(
                id="sp_bar",
                label="共享技力条 (3格 / 每放战技耗1格)",
                kind="bar_fill",
                region="0.39 0.885 0.22 0.022",
                color_preset="gold",
                threshold=0.34,
                segments=3,
            ),
            HudIndicatorSpec(
                id="target_alive",
                label="战斗目标(击败|敌人|噩梦昭显)",
                kind="ocr_text",
                region="0.02 0.22 0.26 0.20",
                pattern="击败|敌人|噩梦昭显",
                check_interval_seconds=0.9,
            ),
            HudIndicatorSpec(
                id="reward_ready",
                label="裂隙领取奖励提示",
                kind="ocr_text",
                region="0.45 0.40 0.40 0.40",
                pattern="领取奖励",
                check_interval_seconds=0.7,
            ),
            HudIndicatorSpec(
                id="combo_ready",
                label="连携技 E 亮起色块",
                kind="hsv_ratio",
                region="0.72 0.56 0.14 0.16",
                color_preset="gold",
                threshold=0.18,
            ),
            HudIndicatorSpec(
                id="ult_slot1",
                label="1号位终结技满能亮起",
                kind="luma_threshold",
                region="0.745 0.845 0.045 0.075",
                threshold=0.68,
            ),
            HudIndicatorSpec(
                id="ult_slot2",
                label="2号位终结技满能亮起",
                kind="luma_threshold",
                region="0.805 0.845 0.045 0.075",
                threshold=0.68,
            ),
            HudIndicatorSpec(
                id="ult_slot3",
                label="3号位终结技满能亮起",
                kind="luma_threshold",
                region="0.865 0.845 0.045 0.075",
                threshold=0.68,
            ),
            HudIndicatorSpec(
                id="ult_slot4",
                label="4号位终结技满能亮起",
                kind="luma_threshold",
                region="0.925 0.845 0.045 0.075",
                threshold=0.68,
            ),
        ]

    def build_default_profile(self, game_id: str = "game_02") -> CombatProfile:
        return CombatProfile(
            id="endfield_default",
            game_id=game_id,
            name="终末地-默认4人小队连携轴",
            description="开怪后优先执行连携爆发循环，动态检测击败目标消失与裂隙出现提前停手",
            enabled=True,
            adapter="endfield",
            tempo=1.0,
            auto_identify_squad=False,
            squad_scan_region="0.82 0.24 0.17 0.46",
            squad=self.default_squad(),
            opener_steps=[
                'cast_slot(1, "skill")',
                "combo_link()",
                'cast_slot(2, "skill")',
                "combo_link()",
            ],
            loop_steps=[
                'cast_slot(1, "skill")',
                "combo_link()",
                'cast_slot(2, "skill")',
                "combo_link()",
                'cast_slot(3, "skill")',
                'cast_slot(4, "skill")',
                "combo_link()",
                'cast_slot(3, "ultimate")',
                'cast_slot(4, "ultimate")',
                "sleep(seconds=0.9)",
            ],
            indicators=self.default_indicators(),
            triggers=[
                CombatTriggerRule(
                    id="auto_combo_e",
                    name="连携技亮起自动插放 E",
                    indicator_id="combo_ready",
                    when="active",
                    priority=120,
                    cooldown_seconds=1.2,
                    steps=["combo_link()"],
                    enabled=True,
                )
            ],
            completion=CombatCompletionSpec(
                until_indicator_id="reward_ready",
                target_indicator_id="target_alive",
                absent_confirmations=2,
                min_loops=3,
                max_loops=10,
                max_duration_seconds=90.0,
            ),
        )

    def build_sijueluojie_profile(self, game_id: str = "game_02") -> CombatProfile:
        """构建终末地「祀诀洛洁」（诀/祀/洛茜/洁尔佩塔）状态门控与合轴爆发标准配队轴。"""
        indicators = [
            HudIndicatorSpec(
                id="sp_bar",
                label="共享技力条 (3格/1格=0.33)",
                kind="bar_fill",
                region="0.39 0.885 0.22 0.022",
                color_preset="gold",
                threshold=0.34,
                segments=3,
            ),
            HudIndicatorSpec(
                id="combo_ready",
                label="连携技 E 亮起",
                kind="hsv_ratio",
                region="0.72 0.56 0.14 0.16",
                color_preset="gold",
                threshold=0.18,
            ),
            HudIndicatorSpec(
                id="ult_jue",
                label="诀(1号位) 终结技就绪",
                kind="luma_threshold",
                region="0.745 0.845 0.045 0.075",
                threshold=0.68,
            ),
            HudIndicatorSpec(
                id="ult_si",
                label="祀(2号位) 终结技就绪",
                kind="luma_threshold",
                region="0.805 0.845 0.045 0.075",
                threshold=0.68,
            ),
            HudIndicatorSpec(
                id="ult_rossi",
                label="洛茜(3号位) 终结技就绪",
                kind="luma_threshold",
                region="0.865 0.845 0.045 0.075",
                threshold=0.68,
            ),
            HudIndicatorSpec(
                id="ult_gilberta",
                label="洁尔佩塔(4号位) 终结技就绪",
                kind="luma_threshold",
                region="0.925 0.845 0.045 0.075",
                threshold=0.68,
            ),
            HudIndicatorSpec(
                id="target_alive",
                label="战斗目标(击败|敌人|噩梦昭显)",
                kind="ocr_text",
                region="0.02 0.22 0.26 0.20",
                pattern="击败|敌人|噩梦昭显",
                check_interval_seconds=0.9,
            ),
            HudIndicatorSpec(
                id="reward_ready",
                label="裂隙领取奖励提示",
                kind="ocr_text",
                region="0.45 0.40 0.40 0.40",
                pattern="领取奖励",
                check_interval_seconds=0.7,
            ),
        ]
        return CombatProfile(
            id="endfield_sijueluojie",
            game_id=game_id,
            name="祀诀洛洁 · 腐蚀混伤合轴",
            description="诀(1号位吃祀减CD) + 祀(刷新1号位连携/增伤) + 洛茜(爪印混伤爆发) + 洁尔佩塔(转腐蚀)；支持按技力格数放技与洁洛双大合轴（注：HUD框可在实机中抓帧校准）",
            enabled=True,
            adapter="endfield",
            tempo=1.0,
            auto_identify_squad=False,
            squad_scan_region="0.82 0.24 0.17 0.46",
            squad=[
                CombatSquadSlot(
                    slot=1,
                    character_id="jue",
                    character_name="诀",
                    role="main_dps",
                    skill_key="1",
                    ultimate_key="1",
                    combo_key="E",
                    prefer_hold_ultimate=True,
                    skill_name="挂附着战技",
                    ultimate_name="诀·终结技",
                ),
                CombatSquadSlot(
                    slot=2,
                    character_id="si",
                    character_name="祀",
                    role="sub_dps",
                    skill_key="2",
                    ultimate_key="2",
                    combo_key="E",
                    prefer_hold_ultimate=True,
                    skill_name="河山共影",
                    ultimate_name="祀·终结技(刷CD增伤)",
                ),
                CombatSquadSlot(
                    slot=3,
                    character_id="rossi",
                    character_name="洛茜",
                    role="main_dps",
                    skill_key="3",
                    ultimate_key="3",
                    combo_key="E",
                    prefer_hold_ultimate=True,
                    skill_name="强化战技(爪印)",
                    ultimate_name="洛茜·终结技(爆发)",
                ),
                CombatSquadSlot(
                    slot=4,
                    character_id="gilberta",
                    character_name="洁尔佩塔",
                    role="support",
                    skill_key="4",
                    ultimate_key="4",
                    combo_key="E",
                    prefer_hold_ultimate=True,
                    skill_name="聚怪增伤",
                    ultimate_name="洁尔佩塔·终结技(转腐蚀)",
                ),
            ],
            opener_steps=[
                "basic_attack(1.0)",
                'wait_until(cond="sp_bar>=0.34", timeout=3.5, while_waiting="basic_attack(0.5)")',
                'cast_char("诀", "skill")',
                "combo_link()",
                'if_state(cond="sp_bar>=0.34", then="cast_char(\\"祀\\", \\"skill\\"); combo_link()", else="basic_attack(0.8)")',
                'wait_until(cond="sp_bar>=0.34", timeout=3.5, while_waiting="basic_attack(0.5)")',
                'cast_char("洛茜", "skill")',
                "combo_link()",
                'set_flag(name="claw_primed", ttl=10.0)',
            ],
            loop_steps=[
                'wait_until(cond="sp_bar>=0.66", timeout=4.5, while_waiting="basic_attack(0.6)")',
                'if_state(cond="sp_bar>=0.34", then="cast_char(\\"诀\\", \\"skill\\"); combo_link()", else="basic_attack(0.7)")',
                'if_state(cond="sp_bar>=0.34", then="cast_char(\\"洛茜\\", \\"skill\\"); combo_link()", else="basic_attack(0.7)")',
                "basic_attack(1.0)",
            ],
            indicators=indicators,
            triggers=[
                CombatTriggerRule(
                    id="combo_follow_e",
                    name="连携弹窗亮起瞬发 E",
                    indicator_id="combo_ready",
                    when="active",
                    priority=150,
                    cooldown_seconds=1.0,
                    steps=["combo_link()"],
                    enabled=True,
                ),
                CombatTriggerRule(
                    id="burst_gilberta_then_rossi",
                    name="洁尔佩塔+洛茜双大齐活合轴 (转腐蚀->连携->洛茜爆发)",
                    indicator_id="",
                    when="active",
                    priority=140,
                    cooldown_seconds=10.0,
                    require_all=["ult_gilberta", "ult_rossi"],
                    set_flags={"corrosion_burst": 8.0},
                    steps=[
                        'cast_char("洁尔佩塔", "ultimate")',
                        "combo_link()",
                        'cast_char("洛茜", "ultimate")',
                        "combo_link()",
                    ],
                    enabled=True,
                ),
                CombatTriggerRule(
                    id="ult_si_refresh_jue",
                    name="祀大招全队增伤 + 刷新1号位诀连携冷却",
                    indicator_id="ult_si",
                    when="active",
                    priority=125,
                    cooldown_seconds=10.0,
                    require_all=["ult_si"],
                    steps=[
                        'cast_char("祀", "ultimate")',
                        "combo_link()",
                    ],
                    enabled=True,
                ),
                CombatTriggerRule(
                    id="ult_jue_ready",
                    name="诀终结技满能释放",
                    indicator_id="ult_jue",
                    when="active",
                    priority=105,
                    cooldown_seconds=10.0,
                    require_all=["ult_jue"],
                    steps=[
                        'cast_char("诀", "ultimate")',
                    ],
                    enabled=True,
                ),
            ],
            completion=CombatCompletionSpec(
                until_indicator_id="reward_ready",
                target_indicator_id="target_alive",
                absent_confirmations=2,
                min_loops=3,
                max_loops=12,
                max_duration_seconds=90.0,
            ),
        )


class StarRailCombatAdapter(CombatAdapter):
    """《崩坏：星穹铁道》回合制适配器：确保自动战斗开启并监测结算退出按钮。"""

    info = AdapterInfo(
        id="starrail",
        name="星铁 (StarRail) 自动战斗适配器",
        description="适用于回合制战斗场景，自动保持自动战斗状态并等待退出关卡或胜利结算。",
        game_hints=("starrail",),
    )

    def default_indicators(self) -> list[HudIndicatorSpec]:
        return [
            HudIndicatorSpec(
                id="stage_exit_ready",
                label="结算退出关卡按钮",
                kind="ocr_text",
                region="0.25 0.80 0.28 0.16",
                pattern="退出关卡|再来一次",
                check_interval_seconds=1.0,
            ),
            HudIndicatorSpec(
                id="auto_battle_off",
                label="自动战斗未开启提示",
                kind="hsv_ratio",
                region="0.88 0.03 0.10 0.08",
                color_preset="white",
                threshold=0.05,
                comparator="lte",
            ),
        ]


class WutheringCombatAdapter(CombatAdapter):
    """《鸣潮》：三人队，按 1/2/3 切人，场上那位放 E 技能、R 大招、Q 声骸。"""

    info = AdapterInfo(
        id="wuwa",
        name="鸣潮切人连招适配器",
        description="先切到要出手的人，再放 E 技能 / R 大招 / Q 声骸；整段按键一次发出，远程时由对方电脑计时。精细的轴直接写 combo(keys=\"...\")。",
        game_hints=("鸣潮", "wuthering"),
    )
    _SWITCH_SECONDS = 0.6
    _AFTER_SECONDS = {"skill": 1.0, "ultimate": 2.5, "combo": 0.8}

    def default_squad(self) -> list[CombatSquadSlot]:
        roles = ("main_dps", "sub_dps", "support")
        return [
            CombatSquadSlot(
                slot=index, role=role, skill_key="E", ultimate_key="R", combo_key="Q", prefer_hold_ultimate=False,
                skill_name="共鸣技能", ultimate_name="共鸣解放", combo_name="声骸技能",
            )
            for index, role in enumerate(roles, 1)
        ]

    def default_indicators(self) -> list[HudIndicatorSpec]:
        return [
            HudIndicatorSpec(
                id="target_alive",
                label="无音区还没清完",
                kind="ocr_text",
                region="0.0 0.15 0.35 0.35",
                pattern="清理无音区",
                check_interval_seconds=1.0,
            ),
            HudIndicatorSpec(
                id="low_hp",
                label="场上角色血条变红",
                kind="hsv_ratio",
                region="0.419 0.954 0.012 0.008",
                color_preset="red",
                threshold=0.4,
            ),
        ]

    def resolve_step(self, expr: str, profile: CombatProfile, *, tempo: float = 1.0) -> list[str]:
        parsed = _parse_call(expr)
        if parsed is None:
            return [expr]
        name, pos, kw = parsed
        if name == "switch_slot":
            return self._keys(str(int(kw.get("slot") or (pos[0] if pos else "1"))), self._SWITCH_SECONDS, tempo)
        if name == "combo_link":
            return self._keys(kw.get("key") or (pos[0] if pos else "Q"), self._AFTER_SECONDS["combo"], tempo)
        return super().resolve_step(expr, profile, tempo=tempo)

    def _keys(self, key: str, after: float, tempo: float, before: str = "") -> list[str]:
        return [f'combo(keys="{before}{key} {after * tempo:.2f}")']

    def _translate_slot_action(self, target: CombatSquadSlot, action_type: str, *, tempo: float) -> list[str]:
        action = action_type if action_type in self._AFTER_SECONDS else "skill"
        key = {"skill": target.skill_key or "E", "ultimate": target.ultimate_key or "R", "combo": target.combo_key or "Q"}[action]
        if action == "ultimate" and target.prefer_hold_ultimate:
            key = f"{key}:0.6"
        return self._keys(key, self._AFTER_SECONDS[action], tempo, before=f"{target.slot} {self._SWITCH_SECONDS * tempo:.2f} ")

    def _translate_basic_attack(self, seconds: float) -> list[str]:
        return [f'combo(keys="左键*{min(100, max(1, round(seconds / 0.3)))}@0.3")']

    def build_default_profile(self, game_id: str) -> CombatProfile:
        return CombatProfile(
            id="wuwa_default",
            game_id=game_id,
            name="鸣潮-三人队通用轴",
            description="主力站场，副手和辅助轮流上场放技能；血条变红就切 3 号位补血，无音区清完自动停手。",
            adapter=self.info.id,
            squad=self.default_squad(),
            opener_steps=['cast_slot(3, "skill")', 'cast_slot(3, "combo")'],
            loop_steps=[
                'cast_slot(2, "skill")',
                'cast_slot(2, "ultimate")',
                'cast_slot(1, "skill")',
                "basic_attack(2.4)",
                'cast_slot(1, "ultimate")',
                "basic_attack(2.4)",
                'cast_slot(3, "skill")',
            ],
            indicators=self.default_indicators(),
            triggers=[
                CombatTriggerRule(
                    id="heal_low_hp",
                    name="血条变红就补血",
                    indicator_id="low_hp",
                    priority=200,
                    cooldown_seconds=12.0,
                    steps=['cast_slot(3, "skill")', 'cast_slot(3, "ultimate")', "switch_slot(1)"],
                )
            ],
            completion=CombatCompletionSpec(target_indicator_id="target_alive", absent_confirmations=3, absent_seconds=8.0, max_loops=20, max_duration_seconds=180.0),
        )


_ADAPTERS: dict[str, CombatAdapter] = {
    "generic": CombatAdapter(),
    "endfield": EndfieldCombatAdapter(),
    "starrail": StarRailCombatAdapter(),
    "wuwa": WutheringCombatAdapter(),
}


def adapter_for_game(game_id: str, name: str = "") -> CombatAdapter:
    """按编号或名字认游戏；认不出用通用的。"""
    known = f"{game_id} {name}".lower()
    return next((item for item in _ADAPTERS.values() if any(hint in known for hint in item.info.game_hints)), _ADAPTERS["generic"])


def list_combat_adapters() -> list[dict[str, Any]]:
    return [adapter.info.json() for adapter in _ADAPTERS.values()]


def get_combat_adapter(adapter_id: str) -> CombatAdapter:
    return _ADAPTERS.get((adapter_id or "").strip().lower(), _ADAPTERS["generic"])
