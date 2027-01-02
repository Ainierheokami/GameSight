"""画面体力数值 OCR 读取、批次数动态规划及体力文字解析工具。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import re
from typing import Any, Callable

import numpy as np

from gamesight.stamina.models import GameStaminaConfig, StaminaTargetOption


_STAMINA_PAIR_RE = re.compile(r"(\d{1,4})\s*/\s*(\d{2,4})")
_COUNTDOWN_HMS_RE = re.compile(r"(\d{1,2})\s*[:：]\s*(\d{2})\s*[:：]\s*(\d{2})")
_COUNTDOWN_MS_RE = re.compile(r"(\d{1,2})\s*[:：]\s*(\d{2})")
_COUNTDOWN_ZH_RE = re.compile(r"(?:(\d{1,2})\s*小时)?\s*(?:(\d{1,2})\s*分钟?)?\s*(\d{1,2})\s*秒")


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
            # 当前值不设上限：用了恢复道具会远超上限（如 986/360）
            if cap < 80 or cap > upper_bound:
                continue
            # 优先匹配与配置上限相近的结果（例如 300 / 240 / 200），排除 500 活跃度之类干扰
            dist = abs(cap - expected_max)
            candidates.append((dist, cur, cap))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    _, cur, cap = candidates[0]
    return cur, cap


def read_overflow_from_frame(frame: np.ndarray, config: GameStaminaConfig, *, lang: str = "") -> int | None:
    """读回满后另外攒的那一份，画面上只有一个数字；没配区域、认不准都返回 None。"""
    if config.overflow_max <= 0 or not config.overflow_ocr_region or frame is None or frame.size == 0:
        return None
    from gamesight.vision.ocr import parse_region, text_reader

    h, w = frame.shape[:2]
    lines = text_reader.read(frame, region=parse_region(config.overflow_ocr_region, (w, h)), lang=lang)
    numbers = [int(text) for line in lines if (text := line.text.strip()).isascii() and text.isdigit() and len(text) <= 4]
    return numbers[0] if len(numbers) == 1 else None


def parse_recovery_countdown_from_lines(lines: list[str], *, recovery_seconds: float = 360.0) -> float | None:
    """从恢复倒计时文本（如 '下一点 04:18'、'全部恢复 08:12:30'、'3分20秒'）解析距离下一点恢复的秒数。"""
    step = max(30.0, float(recovery_seconds))
    next_hint: float | None = None
    full_hint: float | None = None

    for raw in lines:
        text = (raw or "").strip()
        if not text:
            continue
        is_full_ctx = any(k in text for k in ("全部", "回满", "充满", "总计"))
        is_next_ctx = any(k in text for k in ("下一", "下次", "下1", "单点", "回复", "恢复"))

        m_hms = _COUNTDOWN_HMS_RE.search(text)
        if m_hms:
            sec = int(m_hms.group(1)) * 3600 + int(m_hms.group(2)) * 60 + int(m_hms.group(3))
            if sec > 0:
                rem = sec % step
                candidate = step if rem <= 1e-6 else rem
                if is_full_ctx or sec > step:
                    full_hint = candidate
                else:
                    next_hint = candidate
            continue

        m_ms = _COUNTDOWN_MS_RE.search(text)
        if m_ms and not re.search(r"(?:上午|下午|凌晨|晚上|今天)", text):
            mm, ss = int(m_ms.group(1)), int(m_ms.group(2))
            sec = mm * 60 + ss
            if 0 < sec <= step + 60:
                if sec <= step and (is_next_ctx or mm < 15):
                    next_hint = float(min(step, sec))
                continue

        m_zh = _COUNTDOWN_ZH_RE.search(text)
        if m_zh and (m_zh.group(1) or m_zh.group(2) or is_next_ctx or is_full_ctx):
            hh = int(m_zh.group(1) or 0)
            mm = int(m_zh.group(2) or 0)
            ss = int(m_zh.group(3) or 0)
            sec = hh * 3600 + mm * 60 + ss
            if sec > 0:
                if is_next_ctx and sec <= step:
                    next_hint = float(sec)
                else:
                    rem = sec % step
                    full_hint = step if rem <= 1e-6 else rem

    return next_hint if next_hint is not None else full_hint


def read_stamina_details_from_frame(
    frame: np.ndarray,
    *,
    region: str = "",
    expected_max: int = 300,
    recovery_seconds: float = 360.0,
    lang: str = "",
    ocr_lines_provider: Callable[[np.ndarray, str, str], list[str]] | None = None,
) -> tuple[int, int, float | None] | None:
    """从画面裁剪区提取 (当前体力, 上限体力, 距离下一点恢复秒数或None)。"""
    if frame is None or getattr(frame, "size", 0) == 0:
        return None
    if ocr_lines_provider is not None:
        lines = ocr_lines_provider(frame, region, lang)
    else:
        from gamesight.vision.ocr import parse_region, text_reader

        h, w = frame.shape[:2]
        parsed_region = parse_region(region, (w, h)) if (region and region.strip()) else None
        lines = [line.text for line in text_reader.read(frame, region=parsed_region, lang=lang)]
    parsed = parse_stamina_from_lines(lines, expected_max=expected_max)
    if parsed is None:
        return None
    next_sec = parse_recovery_countdown_from_lines(lines, recovery_seconds=recovery_seconds)
    return parsed[0], parsed[1], next_sec


def read_stamina_from_frame(
    frame: np.ndarray,
    *,
    region: str = "",
    expected_max: int = 300,
    lang: str = "",
    ocr_lines_provider: Callable[[np.ndarray, str, str], list[str]] | None = None,
) -> tuple[int, int] | None:
    """从单帧画面比例区域裁剪并通过 OCR 提取当前体力值。"""
    details = read_stamina_details_from_frame(
        frame,
        region=region,
        expected_max=expected_max,
        lang=lang,
        ocr_lines_provider=ocr_lines_provider,
    )
    if details is None:
        return None
    return details[0], details[1]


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
