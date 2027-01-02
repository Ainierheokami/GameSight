"""单游戏战斗系统长期架构的数据模型与配置契约。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(slots=True)
class HudIndicatorSpec:
    """单个 HUD 感知指标配置（基于比例 region，按低成本视觉特征或节流 OCR 判定）。"""

    id: str
    label: str = ""
    # "hsv_ratio" | "bar_fill" | "luma_threshold" | "template" | "ocr_text"
    kind: str = "hsv_ratio"
    # 比例区域 "x y w h"
    region: str = "0.0 0.0 1.0 1.0"
    # hsv_ratio / bar_fill 预设颜色 ("gold" | "cyan" | "green" | "red" | "white" | "bright" | "custom")
    color_preset: str = "gold"
    # custom HSV 范围 [h_min, s_min, v_min, h_max, s_max, v_max] (OpenCV 0-179, 0-255, 0-255)
    hsv_lower: list[int] = field(default_factory=list)
    hsv_upper: list[int] = field(default_factory=list)
    threshold: float = 0.25
    # "gte" (score >= threshold) | "lte" (score <= threshold)
    comparator: str = "gte"
    # template 匹配资源 (asset://...) 或 ocr_text 目标词 (支持 | 分隔)
    pattern: str = ""
    # OCR 节流间隔，避免每帧阻塞跑文字识别
    check_interval_seconds: float = 0.9
    # bar_fill 专用：能量/技力格数（如终末地 3 格技力设为 3），0 表示纯连续百分比
    segments: int = 0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "HudIndicatorSpec":
        return cls(
            id=str(data.get("id", "")).strip() or "indicator",
            label=str(data.get("label", "")).strip(),
            kind=str(data.get("kind", "hsv_ratio")).strip().lower() or "hsv_ratio",
            region=str(data.get("region", "0.0 0.0 1.0 1.0")).strip(),
            color_preset=str(data.get("color_preset", "gold")).strip().lower() or "gold",
            hsv_lower=[int(v) for v in (data.get("hsv_lower") or [])],
            hsv_upper=[int(v) for v in (data.get("hsv_upper") or [])],
            threshold=float(data.get("threshold", 0.25)),
            comparator=str(data.get("comparator", "gte")).strip().lower() or "gte",
            pattern=str(data.get("pattern", "")).strip(),
            check_interval_seconds=max(0.05, float(data.get("check_interval_seconds", 0.9))),
            segments=max(0, int(data.get("segments", 0) or 0)),
        )

    def json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class CombatTriggerRule:
    """高优先级反应式插轴规则（支持单一条件与多人协同合轴条件 require_all / require_any / 状态锁）。"""

    id: str
    name: str = ""
    indicator_id: str = ""
    # 当指标为 True 时触发 ("active") 或为 False 时触发 ("inactive")
    when: str = "active"
    priority: int = 100
    cooldown_seconds: float = 1.5
    steps: list[str] = field(default_factory=list)
    enabled: bool = True
    # 多条件协同门控（例：["ult_gilberta", "ult_rossi", "sp_bar>=0.34"] 表示三者同时满足才触发合轴爆发）
    require_all: list[str] = field(default_factory=list)
    require_any: list[str] = field(default_factory=list)
    # 触发后写入的状态标记 {flag_name: ttl_seconds} 与清除的状态标记
    set_flags: dict[str, float] = field(default_factory=dict)
    reset_flags: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CombatTriggerRule":
        raw_set_flags = data.get("set_flags") or {}
        set_flags = {str(k).strip(): max(0.1, float(v)) for k, v in raw_set_flags.items() if str(k).strip()} if isinstance(raw_set_flags, dict) else {}
        return cls(
            id=str(data.get("id", "")).strip() or "trigger",
            name=str(data.get("name", "")).strip(),
            indicator_id=str(data.get("indicator_id", "")).strip(),
            when=str(data.get("when", "active")).strip().lower() or "active",
            priority=int(data.get("priority", 100)),
            cooldown_seconds=max(0.0, float(data.get("cooldown_seconds", 1.5))),
            steps=[str(s) for s in (data.get("steps") or []) if str(s).strip()],
            enabled=bool(data.get("enabled", True)),
            require_all=[str(x).strip() for x in (data.get("require_all") or []) if str(x).strip()],
            require_any=[str(x).strip() for x in (data.get("require_any") or []) if str(x).strip()],
            set_flags=set_flags,
            reset_flags=[str(x).strip() for x in (data.get("reset_flags") or []) if str(x).strip()],
        )

    def json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class CombatSquadSlot:
    """配队中单个角色槽位定义，支持角色识别绑定与按人名/职能/槽位调用。"""

    slot: int
    character_id: str = ""
    character_name: str = ""
    role: str = ""
    asset_id: str = ""
    skill_key: str = ""
    ultimate_key: str = ""
    combo_key: str = "E"
    basic_attack_key: str = "mouse_left"
    prefer_hold_ultimate: bool = True
    skill_name: str = ""
    ultimate_name: str = ""
    combo_name: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any], default_slot: int = 1) -> "CombatSquadSlot":
        slot_num = int(data.get("slot", default_slot) or default_slot)
        return cls(
            slot=slot_num,
            character_id=str(data.get("character_id", "")).strip(),
            character_name=str(data.get("character_name", "")).strip(),
            role=str(data.get("role", "")).strip().lower(),
            asset_id=str(data.get("asset_id", "")).strip(),
            skill_key=str(data.get("skill_key") or str(slot_num)).strip(),
            ultimate_key=str(data.get("ultimate_key") or str(slot_num)).strip(),
            combo_key=str(data.get("combo_key", "E")).strip() or "E",
            basic_attack_key=str(data.get("basic_attack_key", "mouse_left")).strip() or "mouse_left",
            prefer_hold_ultimate=bool(data.get("prefer_hold_ultimate", True)),
            skill_name=str(data.get("skill_name", "")).strip(),
            ultimate_name=str(data.get("ultimate_name", "")).strip(),
            combo_name=str(data.get("combo_name", "")).strip(),
        )

    def json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class CombatCompletionSpec:
    """战斗结束/脱战判定策略。"""

    until_indicator_id: str = ""
    target_indicator_id: str = ""
    absent_confirmations: int = 2
    absent_seconds: float = 0.0  # 还要连续消失这么久才算打完：放大招的过场会把界面文字藏起来几秒
    min_loops: int = 1
    max_loops: int = 12
    max_duration_seconds: float = 90.0

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "CombatCompletionSpec":
        raw = data or {}
        return cls(
            until_indicator_id=str(raw.get("until_indicator_id", "")).strip(),
            target_indicator_id=str(raw.get("target_indicator_id", "")).strip(),
            absent_confirmations=max(1, int(raw.get("absent_confirmations", 2))),
            absent_seconds=max(0.0, min(30.0, float(raw.get("absent_seconds") or 0.0))),
            min_loops=max(0, int(raw.get("min_loops", 1))),
            max_loops=max(1, int(raw.get("max_loops", 12))),
            max_duration_seconds=max(5.0, float(raw.get("max_duration_seconds", 90.0))),
        )

    def json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class CombatProfile:
    """完整的可持久化单游戏配队与战斗轴档案。"""

    id: str
    game_id: str
    name: str
    description: str = ""
    enabled: bool = True
    adapter: str = "generic"
    tempo: float = 1.0
    auto_identify_squad: bool = False
    squad_scan_region: str = ""
    squad: list[CombatSquadSlot] = field(default_factory=list)
    opener_steps: list[str] = field(default_factory=list)
    loop_steps: list[str] = field(default_factory=list)
    indicators: list[HudIndicatorSpec] = field(default_factory=list)
    triggers: list[CombatTriggerRule] = field(default_factory=list)
    completion: CombatCompletionSpec = field(default_factory=CombatCompletionSpec)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CombatProfile":
        raw_squad = data.get("squad") or []
        squad = [CombatSquadSlot.from_dict(item, default_slot=idx + 1) for idx, item in enumerate(raw_squad) if isinstance(item, dict)]
        raw_indicators = data.get("indicators") or []
        indicators = [HudIndicatorSpec.from_dict(item) for item in raw_indicators if isinstance(item, dict)]
        raw_triggers = data.get("triggers") or []
        triggers = [CombatTriggerRule.from_dict(item) for item in raw_triggers if isinstance(item, dict)]
        return cls(
            id=str(data.get("id", "")).strip(),
            game_id=str(data.get("game_id", "")).strip(),
            name=str(data.get("name", "")).strip() or str(data.get("id", "")).strip(),
            description=str(data.get("description", "")).strip(),
            enabled=bool(data.get("enabled", True)),
            adapter=str(data.get("adapter", "generic")).strip().lower() or "generic",
            tempo=max(0.4, min(3.0, float(data.get("tempo", 1.0)))),
            auto_identify_squad=bool(data.get("auto_identify_squad", False)),
            squad_scan_region=str(data.get("squad_scan_region", "")).strip(),
            squad=squad,
            opener_steps=[str(s) for s in (data.get("opener_steps") or []) if str(s).strip()],
            loop_steps=[str(s) for s in (data.get("loop_steps") or []) if str(s).strip()],
            indicators=indicators,
            triggers=triggers,
            completion=CombatCompletionSpec.from_dict(data.get("completion")),
        )

    def json(self) -> dict[str, Any]:
        return {
            "schema_version": 2,
            "id": self.id,
            "game_id": self.game_id,
            "name": self.name,
            "description": self.description,
            "enabled": self.enabled,
            "adapter": self.adapter,
            "tempo": self.tempo,
            "auto_identify_squad": self.auto_identify_squad,
            "squad_scan_region": self.squad_scan_region,
            "squad": [slot.json() for slot in self.squad],
            "opener_steps": list(self.opener_steps),
            "loop_steps": list(self.loop_steps),
            "indicators": [ind.json() for ind in self.indicators],
            "triggers": [trig.json() for trig in self.triggers],
            "completion": self.completion.json(),
        }
