"""画面体力数值 OCR 读取、批次数动态规划及体力文字解析工具。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import re
from typing import Any, Callable

import numpy as np

from gamesight.stamina.models import GameStaminaConfig, StaminaTargetOption


_STAMINA_PAIR_RE = re.compile(r"(\d{1,4})\s*/\s*(\d{2,4})")


@dataclass(frozen=True, slots=True)
class StaminaPlan:
    """结合当前体力、保底留存与目标单耗计算出的智能清体力执行计划。"""

    current_stamina: int | None
    max_stamina: int
    available_stamina: int
    cost_per_unit: int
    max_batch: int
    total_units: int
    batches: list[int]
    remainder_stamina: int
    should_run: bool
    reason: str

    def json(self) -> dict[str, Any]:
        return asdict(self)


def parse_stamina_from_lines(lines: list[str], *, expected_max: int = 300) -> tuple[int, int] | None:
    """从 OCR 识别的多行文字中稳健提取 (当前体力, 上限体力)，过滤时间戳/UID 等无关数字。"""
    candidates: list[tuple[int, int, int]] = []
    upper_bound = max(600, int(expected_max) * 3)
    for raw in lines:
        text = (raw or "").strip()
        if not text:
            continue
        for m in _STAMINA_PAIR_RE.finditer(text):
            cur = int(m.group(1))
            cap = int(m.group(2))
            if cap < 80 or cap > upper_bound or cur > upper_bound:
                continue
            # 优先匹配与配置上限相近的结果（例如 300 / 240 / 200），排除 500 活跃度之类干扰
            dist = abs(cap - expected_max)
            candidates.append((dist, cur, cap))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    _, cur, cap = candidates[0]
    return cur, cap


def read_stamina_from_frame(
    frame: np.ndarray,
    *,
    region: str = "",
    expected_max: int = 300,
    lang: str = "",
    ocr_lines_provider: Callable[[np.ndarray, str, str], list[str]] | None = None,
) -> tuple[int, int] | None:
    """从单帧画面比例区域裁剪并通过 OCR 提取当前体力值。"""
    if frame is None or getattr(frame, "size", 0) == 0:
        return None
    if ocr_lines_provider is not None:
        lines = ocr_lines_provider(frame, region, lang)
        return parse_stamina_from_lines(lines, expected_max=expected_max)

    from gamesight.vision.ocr import read_screen_lines

    roi = frame
    if region and region.strip():
        h, w = frame.shape[:2]
        parts = [float(v) for v in region.replace(",", " ").split()]
        if len(parts) == 4:
            rx, ry, rw, rh = parts
            x1 = max(0, min(w - 1, int(round(rx * w))))
            y1 = max(0, min(h - 1, int(round(ry * h))))
            x2 = max(x1 + 1, min(w, int(round((rx + rw) * w))))
            y2 = max(y1 + 1, min(h, int(round((ry + rh) * h))))
            roi = frame[y1:y2, x1:x2]
    lines = [line.text for line in read_screen_lines(roi, lang=lang)]
    return parse_stamina_from_lines(lines, expected_max=expected_max)


def build_stamina_clear_plan(
    config: GameStaminaConfig,
    target: StaminaTargetOption,
    *,
    observed_stamina: int | None,
    observed_max: int | None = None,
) -> StaminaPlan:
    """根据当前实际/估算体力、留存阈值与副本消耗规则，计算零浪费的挑战波次分配方案。"""
    effective_max = observed_max if (observed_max and observed_max >= 80) else config.max_stamina
    cur = observed_stamina if observed_stamina is not None else config.estimate_stamina()
    available = max(0, int(cur) - max(0, int(config.reserve_stamina)))
    cost = max(1, int(target.cost_per_unit))
    batch_cap = max(1, int(target.max_batch))

    total_units = available // cost
    if total_units <= 0:
        return StaminaPlan(
            current_stamina=cur,
            max_stamina=effective_max,
            available_stamina=available,
            cost_per_unit=cost,
            max_batch=batch_cap,
            total_units=0,
            batches=[],
            remainder_stamina=cur,
            should_run=False,
            reason=f"当前可用{config.stamina_name} {available} 点（已留存 {config.reserve_stamina}）不足单次消耗 {cost} 点，跳过清体力",
        )

    batches: list[int] = []
    remaining_units = total_units
    while remaining_units > 0:
        take = min(batch_cap, remaining_units)
        batches.append(take)
        remaining_units -= take

    spent = total_units * cost
    remainder = max(0, int(cur) - spent)
    return StaminaPlan(
        current_stamina=cur,
        max_stamina=effective_max,
        available_stamina=available,
        cost_per_unit=cost,
        max_batch=batch_cap,
        total_units=total_units,
        batches=batches,
        remainder_stamina=remainder,
        should_run=True,
        reason=f"预计消耗 {spent}/{cur} {config.stamina_name}，分 {len(batches)} 场执行（波次 {batches}），完成后预计余 {remainder} 点",
    )
