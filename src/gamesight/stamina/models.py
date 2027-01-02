"""智能清体力目标选项、体力回复推算与定时调度数据契约。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math
import time
from typing import Any


@dataclass(slots=True)
class StaminaTargetOption:
    """“把体力花到什么地方”的具体副本/材料去向选项。"""

    id: str
    label: str
    category: str = ""
    entry_text: str = ""
    entry_nth: int = 1
    cost_per_unit: int = 10
    max_batch: int = 24
    script_id: str = ""
    region_hint: str = ""
    description: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StaminaTargetOption":
        return cls(
            id=str(data.get("id", "")).strip() or "target",
            label=str(data.get("label", "")).strip() or str(data.get("id", "")).strip(),
            category=str(data.get("category", "")).strip(),
            entry_text=str(data.get("entry_text", "")).strip(),
            entry_nth=max(1, int(data.get("entry_nth", 1) or 1)),
            cost_per_unit=max(1, int(data.get("cost_per_unit", 10) or 10)),
            max_batch=max(1, int(data.get("max_batch", 1) or 1)),
            script_id=str(data.get("script_id", "")).strip(),
            region_hint=str(data.get("region_hint", "")).strip(),
            description=str(data.get("description", "")).strip(),
        )

    def json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class GameStaminaConfig:
    """单个游戏的体力上限、回复速率、去向选择与定时自动清体力策略。"""

    game_id: str
    stamina_name: str = "体力"
    max_stamina: int = 240
    recovery_minutes_per_point: float = 6.0
    selected_target_id: str = ""
    reserve_stamina: int = 0
    ocr_region: str = ""
    target_options: list[StaminaTargetOption] = field(default_factory=list)

    # 体力回满后继续攒的那一份（鸣潮的结晶单质）；上限为 0 表示这个游戏没有
    overflow_name: str = ""
    overflow_max: int = 0
    overflow_minutes_per_point: float = 12.0
    overflow_ocr_region: str = ""
    last_known_overflow: int = 0
    overflow_at: float = 0.0

    # 定时与防溢出调度配置
    schedule_enabled: bool = False
    # "stamina_threshold" (达到设定体力自动执行) | "daily_time" (每天固定时间执行) | "hybrid" (固定时间+防溢出双保险)
    schedule_mode: str = "stamina_threshold"
    trigger_stamina: int = 240
    daily_time: str = "19:00"
    task_id: str = ""
    quiet_hours: str = ""  # 如 "01:00-07:30"，免打扰区间
    use_virtual_display: bool = True

    # 运行时校准与离线高精相位状态
    last_known_stamina: int = 0
    last_calibrated_at: float = 0.0
    cycle_anchor_at: float = 0.0
    phase_locked: bool = False
    last_synced_at: float = 0.0
    last_prediction_error: int | None = None
    avg_abs_error: float = 0.0
    sync_samples: int = 0
    last_run_at: float = 0.0
    last_run_status: str = ""
    last_run_summary: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, game_id: str = "") -> "GameStaminaConfig":
        gid = str(data.get("game_id") or game_id).strip()
        opts = [
            StaminaTargetOption.from_dict(item)
            for item in (data.get("target_options") or [])
            if isinstance(item, dict)
        ]
        max_st = max(10, int(data.get("max_stamina", 240) or 240))
        trig_st = int(data.get("trigger_stamina", max_st) or max_st)
        trig_st = max(10, min(max_st, trig_st))
        mode = str(data.get("schedule_mode", "stamina_threshold")).strip().lower()
        if mode not in {"stamina_threshold", "daily_time", "hybrid"}:
            mode = "stamina_threshold"
        return cls(
            game_id=gid,
            stamina_name=str(data.get("stamina_name", "体力")).strip() or "体力",
            max_stamina=max_st,
            recovery_minutes_per_point=max(0.5, float(data.get("recovery_minutes_per_point", 6.0) or 6.0)),
            selected_target_id=str(data.get("selected_target_id", "")).strip(),
            reserve_stamina=max(0, int(data.get("reserve_stamina", 0) or 0)),
            ocr_region=str(data.get("ocr_region", "")).strip(),
            target_options=opts,
            overflow_name=str(data.get("overflow_name", "")).strip(),
            overflow_max=max(0, int(data.get("overflow_max", 0) or 0)),
            overflow_minutes_per_point=max(0.5, float(data.get("overflow_minutes_per_point", 12.0) or 12.0)),
            overflow_ocr_region=str(data.get("overflow_ocr_region", "")).strip(),
            last_known_overflow=max(0, int(data.get("last_known_overflow", 0) or 0)),
            overflow_at=max(0.0, float(data.get("overflow_at", 0.0) or 0.0)),
            schedule_enabled=bool(data.get("schedule_enabled", False)),
            schedule_mode=mode,
            trigger_stamina=trig_st,
            daily_time=str(data.get("daily_time", "19:00")).strip() or "19:00",
            task_id=str(data.get("task_id", "")).strip(),
            quiet_hours=str(data.get("quiet_hours", "")).strip(),
            use_virtual_display=bool(data.get("use_virtual_display", True)),
            last_known_stamina=max(0, int(data.get("last_known_stamina", 0) or 0)),
            last_calibrated_at=float(data.get("last_calibrated_at", 0.0) or 0.0),
            cycle_anchor_at=float(data.get("cycle_anchor_at", data.get("last_calibrated_at", 0.0)) or 0.0),
            phase_locked=bool(data.get("phase_locked", False)),
            last_synced_at=float(data.get("last_synced_at", 0.0) or 0.0),
            last_prediction_error=(
                int(data["last_prediction_error"])
                if data.get("last_prediction_error") is not None
                else None
            ),
            avg_abs_error=max(0.0, float(data.get("avg_abs_error", 0.0) or 0.0)),
            sync_samples=max(0, int(data.get("sync_samples", 0) or 0)),
            last_run_at=float(data.get("last_run_at", 0.0) or 0.0),
            last_run_status=str(data.get("last_run_status", "")).strip(),
            last_run_summary=str(data.get("last_run_summary", "")).strip(),
        )

    @property
    def recovery_seconds_per_point(self) -> float:
        return max(30.0, float(self.recovery_minutes_per_point) * 60.0)

    def effective_anchor(self) -> float:
        return self.cycle_anchor_at if self.cycle_anchor_at > 0 else self.last_calibrated_at

    def current_target(self, target_id: str = "") -> StaminaTargetOption | None:
        wanted = (target_id or self.selected_target_id or "").strip()
        if wanted:
            for opt in self.target_options:
                if opt.id == wanted:
                    return opt
        return self.target_options[0] if self.target_options else None

    def estimate_stamina(self, *, now: float | None = None) -> int:
        """基于恢复周期相位锚点按连续时间推算当前即时体力（支持跨服务重启/关机离线计算）。"""
        ts = time.time() if now is None else float(now)
        anchor = self.effective_anchor()
        if anchor <= 0 or self.last_known_stamina >= self.max_stamina:
            return max(0, self.last_known_stamina)
        elapsed_sec = max(0.0, ts - anchor)
        gained = int(math.floor((elapsed_sec + 1e-6) / self.recovery_seconds_per_point))
        return max(0, min(self.max_stamina, self.last_known_stamina + gained))

    def _full_since(self) -> float:
        """体力从什么时候起是满的；没校准过返回 0。"""
        anchor = self.effective_anchor()
        if anchor <= 0:
            return 0.0
        return anchor + max(0, self.max_stamina - self.last_known_stamina) * self.recovery_seconds_per_point

    def estimate_overflow(self, *, now: float | None = None) -> int:
        """推算回满后另外攒下的那一份。体力没满时它不涨。"""
        ts = time.time() if now is None else float(now)
        known, full_since = self.last_known_overflow, self._full_since()
        if self.overflow_max <= 0 or self.overflow_at <= 0 or full_since <= 0 or known >= self.overflow_max:
            return known
        gained = int(max(0.0, ts - max(full_since, self.overflow_at)) // (self.overflow_minutes_per_point * 60.0))
        return min(self.overflow_max, known + gained)

    def seconds_until_overflow_full(self, *, now: float | None = None) -> float:
        """什么都不做的话，多久以后连这一份也攒满、再回复就白白浪费。"""
        ts = time.time() if now is None else float(now)
        full_since = self._full_since()
        if self.overflow_max <= 0 or self.overflow_at <= 0 or full_since <= 0:
            return 0.0
        missing = max(0, self.overflow_max - self.last_known_overflow)
        return max(0.0, max(full_since, self.overflow_at) + missing * self.overflow_minutes_per_point * 60.0 - ts)

    def next_point_in_seconds(self, *, now: float | None = None) -> float:
        """返回距离下一整点 +1 恢复还剩多少秒（已满仓或未校准则返回 0.0）。"""
        ts = time.time() if now is None else float(now)
        anchor = self.effective_anchor()
        est = self.estimate_stamina(now=ts)
        if anchor <= 0 or est >= self.max_stamina:
            return 0.0
        step_sec = self.recovery_seconds_per_point
        elapsed_sec = max(0.0, ts - anchor)
        rem = step_sec - (elapsed_sec % step_sec)
        return step_sec if rem <= 1e-6 else rem

    def seconds_until_stamina(self, target: int, *, now: float | None = None) -> float:
        """基于周期锚点精确计算距离到达指定体力点数还需多少秒（0 表示已达到或超出）。"""
        ts = time.time() if now is None else float(now)
        est = self.estimate_stamina(now=ts)
        capped_target = max(0, min(self.max_stamina, int(target)))
        if est >= capped_target:
            return 0.0
        anchor = self.effective_anchor()
        step_sec = self.recovery_seconds_per_point
        if anchor <= 0:
            return float(capped_target * step_sec)
        exact_target_time = anchor + (capped_target - self.last_known_stamina) * step_sec
        return max(0.0, exact_target_time - ts)

    def json(self) -> dict[str, Any]:
        return {
            "game_id": self.game_id,
            "stamina_name": self.stamina_name,
            "max_stamina": self.max_stamina,
            "recovery_minutes_per_point": self.recovery_minutes_per_point,
            "selected_target_id": self.selected_target_id,
            "reserve_stamina": self.reserve_stamina,
            "ocr_region": self.ocr_region,
            "target_options": [opt.json() for opt in self.target_options],
            "overflow_name": self.overflow_name,
            "overflow_max": self.overflow_max,
            "overflow_minutes_per_point": self.overflow_minutes_per_point,
            "overflow_ocr_region": self.overflow_ocr_region,
            "last_known_overflow": self.last_known_overflow,
            "overflow_at": self.overflow_at,
            "schedule_enabled": self.schedule_enabled,
            "schedule_mode": self.schedule_mode,
            "trigger_stamina": self.trigger_stamina,
            "daily_time": self.daily_time,
            "task_id": self.task_id,
            "quiet_hours": self.quiet_hours,
            "use_virtual_display": self.use_virtual_display,
            "last_known_stamina": self.last_known_stamina,
            "last_calibrated_at": self.last_calibrated_at,
            "cycle_anchor_at": self.cycle_anchor_at,
            "phase_locked": self.phase_locked,
            "last_synced_at": self.last_synced_at,
            "last_prediction_error": self.last_prediction_error,
            "avg_abs_error": self.avg_abs_error,
            "sync_samples": self.sync_samples,
            "last_run_at": self.last_run_at,
            "last_run_status": self.last_run_status,
            "last_run_summary": self.last_run_summary,
        }


def default_stamina_configs() -> dict[str, GameStaminaConfig]:
    """为星铁与终末地提供开箱即用的体力模型及副本材料去向清单。"""
    starrail = GameStaminaConfig(
        game_id="starrail",
        stamina_name="开拓力",
        max_stamina=300,
        recovery_minutes_per_point=6.0,
        selected_target_id="calyx_gold_exp",
        reserve_stamina=0,
        ocr_region="0.68 0.02 0.25 0.14",
        schedule_enabled=False,
        schedule_mode="hybrid",
        trigger_stamina=240,
        daily_time="04:15",
        task_id="starrail_task_01",
        target_options=[
            StaminaTargetOption(
                id="cultivate_relic_1",
                label="角色培养 · 推荐隧洞遗器（第1套）",
                category="培养目标",
                entry_text="隧洞遗器推荐",
                entry_nth=1,
                cost_per_unit=40,
                max_batch=6,
                region_hint="0.72 0.40 0.22 0.42",
                description="自动进入游戏「培养目标」当前角色的推荐隧洞遗器第1套（40体力/次，支持6连刷）",
            ),
            StaminaTargetOption(
                id="cultivate_relic_2",
                label="角色培养 · 推荐隧洞遗器（第2套）",
                category="培养目标",
                entry_text="隧洞遗器推荐",
                entry_nth=2,
                cost_per_unit=40,
                max_batch=6,
                region_hint="0.72 0.40 0.22 0.42",
                description="自动进入游戏「培养目标」当前角色的推荐隧洞遗器第2套（40体力/次，支持6连刷）",
            ),
            StaminaTargetOption(
                id="cultivate_ornament_1",
                label="角色培养 · 推荐位面饰品（第1套）",
                category="培养目标",
                entry_text="位面饰品推荐",
                entry_nth=1,
                cost_per_unit=40,
                max_batch=6,
                region_hint="0.72 0.58 0.22 0.30",
                description="滚动并进入「培养目标」当前角色的推荐差分宇宙位面饰品第1套（40体力/次，支持6连刷）",
            ),
            StaminaTargetOption(
                id="cultivate_growth",
                label="角色培养 · 等级/行迹材料（未满时自动前往）",
                category="培养目标",
                entry_text="角色培养",
                entry_nth=1,
                cost_per_unit=10,
                max_batch=24,
                region_hint="0.72 0.24 0.22 0.14",
                description="检测「角色培养」若等级或行迹未满则自动点击「前往」开刷；已毕业则自动跳过",
            ),
            StaminaTargetOption(
                id="calyx_gold_exp",
                label="拟造花萼（金）· 漫游指南（角色经验）",
                category="拟造花萼（金）",
                entry_text="拟造花萼（金）",
                entry_nth=1,
                cost_per_unit=10,
                max_batch=24,
                description="进入生存索引第 1 个拟造花萼（金），每次按需加满波次自动清体力",
            ),
            StaminaTargetOption(
                id="calyx_gold_lc",
                label="拟造花萼（金）· 提纯以太（光锥经验）",
                category="拟造花萼（金）",
                entry_text="拟造花萼（金）",
                entry_nth=2,
                cost_per_unit=10,
                max_batch=24,
                description="刷取光锥强化狗粮，适合拉新光锥等级",
            ),
            StaminaTargetOption(
                id="calyx_gold_credit",
                label="拟造花萼（金）· 信用点",
                category="拟造花萼（金）",
                entry_text="拟造花萼（金）",
                entry_nth=3,
                cost_per_unit=10,
                max_batch=24,
                description="刷取信用点缓解角色晋阶和行迹消耗",
            ),
            StaminaTargetOption(
                id="calyx_crimson_trace",
                label="拟造花萼（赤）· 行迹晋阶材料（第1项）",
                category="拟造花萼（赤）",
                entry_text="拟造花萼（赤）",
                entry_nth=1,
                cost_per_unit=10,
                max_batch=24,
                description="切换生存索引至拟造花萼（赤）刷取行迹养成材料",
            ),
            StaminaTargetOption(
                id="stagnant_shadow",
                label="凝滞虚影 · 角色突破素材（30体力/次）",
                category="凝滞虚影",
                entry_text="凝滞虚影",
                entry_nth=1,
                cost_per_unit=30,
                max_batch=1,
                description="每次消耗 30 开拓力刷取角色突破晋阶核心材料",
            ),
            StaminaTargetOption(
                id="cavern_relic",
                label="侵蚀隧洞 · 遗器刷取（40体力/次）",
                category="侵蚀隧洞",
                entry_text="侵蚀隧洞",
                entry_nth=1,
                cost_per_unit=40,
                max_batch=6,
                description="每次消耗 40 开拓力刷取五星遗器与残骸狗粮（支持6连刷）",
            ),
        ],
    )

    endfield = GameStaminaConfig(
        game_id="game_02",
        stamina_name="理智",
        max_stamina=200,
        recovery_minutes_per_point=6.0,
        selected_target_id="protocol_exp",
        reserve_stamina=0,
        ocr_region="0.72 0.02 0.25 0.12",
        schedule_enabled=False,
        schedule_mode="hybrid",
        trigger_stamina=160,
        daily_time="04:00",
        task_id="endfield_task_01",
        target_options=[
            StaminaTargetOption(
                id="protocol_exp",
                label="协议空间 · 干员经验（1倍80/2倍160理智）",
                category="索引",
                entry_text="干员经验|协议空间",
                entry_nth=1,
                cost_per_unit=80,
                max_batch=2,
                script_id="endfield_helper_protocol_clear",
                description="进入行动手册-索引刷取干员经验本，理智>=160 自动 2 倍消耗",
            ),
            StaminaTargetOption(
                id="protocol_gold",
                label="协议空间 · 折金票（货币）",
                category="索引",
                entry_text="折金票|信用",
                entry_nth=2,
                cost_per_unit=80,
                max_batch=2,
                description="刷取基建与养成所需的大量折金票",
            ),
            StaminaTargetOption(
                id="protocol_weapon",
                label="协议空间 · 武器与技能进阶材料",
                category="索引",
                entry_text="武器|技能|突破",
                entry_nth=3,
                cost_per_unit=80,
                max_batch=2,
                description="刷取干员武器与技能升级关键材料",
            ),
        ],
    )

    return {"starrail": starrail, "game_02": endfield}


def _wuwa_stamina(game_id: str) -> GameStaminaConfig:
    return GameStaminaConfig(
        game_id=game_id,
        stamina_name="结晶波片",
        max_stamina=240,
        recovery_minutes_per_point=6.0,
        selected_target_id="tacet_field",
        ocr_region="0.60 0.02 0.20 0.08",
        overflow_name="结晶单质",
        overflow_max=480,
        overflow_minutes_per_point=12.0,
        overflow_ocr_region="0.50 0.02 0.11 0.08",
        target_options=[
            StaminaTargetOption(
                id="tacet_field",
                label="无音清剿 · 声骸与密音筒",
                category="素材获取",
                entry_text="无音清剿",
                cost_per_unit=60,
                max_batch=2,
                description="每次领奖 60 波片，够 120 时可以双倍领取。刷本的脚本在这里绑定。",
            ),
        ],
    )


# 添加游戏时编号是自动给的，这些游戏按名字认
_PRESETS_BY_NAME = ((("鸣潮", "wuthering waves"), _wuwa_stamina),)


def stamina_preset(game_id: str, name: str) -> GameStaminaConfig | None:
    clean = name.strip().lower()
    return next((build(game_id) for words, build in _PRESETS_BY_NAME if any(word in clean for word in words)), None)
