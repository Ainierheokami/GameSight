"""智能清体力去向配置、OCR 体力读数与自动回复定时调度包。"""

from gamesight.stamina.manager import StaminaManager, in_quiet_hours, next_scheduled_timestamp
from gamesight.stamina.models import GameStaminaConfig, StaminaTargetOption, default_stamina_configs
from gamesight.stamina.ocr_reader import (
    StaminaPlan,
    build_stamina_clear_plan,
    parse_recovery_countdown_from_lines,
    parse_stamina_from_lines,
    read_overflow_from_frame,
    read_stamina_details_from_frame,
    read_stamina_from_frame,
)
from gamesight.stamina.scheduler import StaminaScheduler

__all__ = [
    "GameStaminaConfig",
    "StaminaManager",
    "StaminaPlan",
    "StaminaScheduler",
    "StaminaTargetOption",
    "build_stamina_clear_plan",
    "default_stamina_configs",
    "in_quiet_hours",
    "next_scheduled_timestamp",
    "parse_recovery_countdown_from_lines",
    "parse_stamina_from_lines",
    "read_overflow_from_frame",
    "read_stamina_details_from_frame",
    "read_stamina_from_frame",
]
