"""单游戏战斗系统包：模型契约、微区视觉感知、适配器与战斗轴调度引擎。"""

from gamesight.combat.adapters import CombatAdapter, get_combat_adapter, list_combat_adapters
from gamesight.combat.engine import CombatEngine, CombatTelemetry, quantize_macro_to_rotation
from gamesight.combat.models import (
    CombatCompletionSpec,
    CombatProfile,
    CombatSquadSlot,
    CombatTriggerRule,
    HudIndicatorSpec,
)
from gamesight.combat.perception import (
    CombatPerception,
    IndicatorReading,
    annotate_indicators_preview,
    evaluate_condition_expr,
)
from gamesight.combat.registry import CombatProfileRegistry

__all__ = [
    "CombatAdapter",
    "CombatCompletionSpec",
    "CombatEngine",
    "CombatPerception",
    "CombatProfile",
    "CombatProfileRegistry",
    "CombatSquadSlot",
    "CombatTelemetry",
    "CombatTriggerRule",
    "HudIndicatorSpec",
    "IndicatorReading",
    "annotate_indicators_preview",
    "evaluate_condition_expr",
    "get_combat_adapter",
    "list_combat_adapters",
    "quantize_macro_to_rotation",
]
