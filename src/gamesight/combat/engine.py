"""单游戏战斗轴调度引擎与宏录制转战斗轴工具。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import re
import time
from typing import Any, Callable

import numpy as np

from gamesight.combat.adapters import CombatAdapter, get_combat_adapter
from gamesight.combat.models import CombatProfile
from gamesight.combat.perception import CombatPerception, IndicatorReading
from gamesight.core.logging_service import log_service
from gamesight.storage import AppPaths
from gamesight.vision.character_matcher import identify_characters_on_frame


@dataclass(slots=True)
class CombatTelemetry:
    profile_id: str
    profile_name: str
    adapter: str
    duration_seconds: float
    loops_completed: int
    opener_executed: bool
    stop_reason: str
    trigger_counts: dict[str, int] = field(default_factory=dict)
    vision_ticks: int = 0
    ocr_calls: int = 0
    identified_squad: list[str] = field(default_factory=list)

    def json(self) -> dict[str, Any]:
        return asdict(self)


class CombatEngine:
    """结合微区感知、配队槽位、起手/循环轴与反应式触发规则执行一场战斗。"""

    def __init__(
        self,
        *,
        paths: AppPaths,
        frame_provider: Callable[[], np.ndarray | None],
        step_executor: Callable[[str], bool],
        control_check: Callable[[], None] | None = None,
        ocr_lang: str = "",
        ocr_provider: Callable[[np.ndarray, str, str], tuple[bool, str]] | None = None,
    ) -> None:
        self.paths = paths
        self.frame_provider = frame_provider
        self.step_executor = step_executor
        self.control_check = control_check or (lambda: None)
        self.ocr_lang = ocr_lang
        self.ocr_provider = ocr_provider

    def _safe_sleep(self, seconds: float) -> None:
        deadline = time.monotonic() + max(0.0, float(seconds))
        while time.monotonic() < deadline:
            self.control_check()
            time.sleep(min(0.08, max(0.0, deadline - time.monotonic())))

    def _run_translated(self, expr: str, adapter: CombatAdapter, profile: CombatProfile, tempo: float) -> None:
        for atomic in adapter.resolve_step(expr, profile, tempo=tempo):
            self.control_check()
            m_sleep = re.match(r"^sleep\(\s*seconds\s*=\s*([0-9.]+)\s*\)$", atomic.strip())
            if m_sleep:
                self._safe_sleep(float(m_sleep.group(1)))
            else:
                self.step_executor(atomic)

    def _maybe_identify_squad(self, profile: CombatProfile, frame: np.ndarray | None) -> list[str]:
        if not profile.auto_identify_squad or frame is None:
            return []
        try:
            res = identify_characters_on_frame(
                frame,
                paths=self.paths,
                game_id=profile.game_id,
                region=profile.squad_scan_region,
            )
            matched = res.get("matched") or []
            if matched and profile.squad:
                for idx, hit in enumerate(matched):
                    if idx < len(profile.squad):
                        profile.squad[idx].character_id = str(hit.get("character_id", ""))
                        profile.squad[idx].character_name = str(hit.get("character_name", ""))
                        profile.squad[idx].asset_id = str(hit.get("asset_id", ""))
                        if hit.get("role"):
                            profile.squad[idx].role = str(hit["role"])
            return list(res.get("squad_ids") or [])
        except Exception as exc:
            log_service.warn("SCRIPT", f"战斗前自动识别配队失败（继续沿用预设槽位）：{exc}")
            return []

    def _check_completion(
        self,
        profile: CombatProfile,
        readings: dict[str, IndicatorReading],
        *,
        loops_completed: int,
        absent_streak: int,
    ) -> tuple[bool, str, int]:
        comp = profile.completion
        if comp.until_indicator_id:
            r_until = readings.get(comp.until_indicator_id)
            if r_until is not None and r_until.active:
                return True, f"命中完成标志 ({comp.until_indicator_id})", absent_streak

        if comp.target_indicator_id and loops_completed >= comp.min_loops:
            r_target = readings.get(comp.target_indicator_id)
            if r_target is not None:
                if r_target.active:
                    absent_streak = 0
                else:
                    absent_streak += 1
                    if absent_streak >= comp.absent_confirmations:
                        return True, f"目标消失连续确认 {absent_streak} 次 ({comp.target_indicator_id})", absent_streak
        return False, "", absent_streak

    def _fire_triggers(
        self,
        profile: CombatProfile,
        adapter: CombatAdapter,
        readings: dict[str, IndicatorReading],
        last_fired: dict[str, float],
        trigger_counts: dict[str, int],
        *,
        tempo: float,
        now: float,
    ) -> None:
        ordered = sorted((t for t in profile.triggers if t.enabled), key=lambda t: t.priority, reverse=True)
        for rule in ordered:
            if not rule.indicator_id or not rule.steps:
                continue
            reading = readings.get(rule.indicator_id)
            if reading is None:
                continue
            want_active = rule.when != "inactive"
            if reading.active != want_active:
                continue
            if (now - last_fired.get(rule.id, -1e9)) < rule.cooldown_seconds:
                continue
            last_fired[rule.id] = now
            trigger_counts[rule.id] = trigger_counts.get(rule.id, 0) + 1
            log_service.info("SCRIPT", f"⚡ 触发战斗插轴 [{rule.name or rule.id}]")
            for step_expr in rule.steps:
                self._run_translated(step_expr, adapter, profile, tempo)

    def run(
        self,
        profile: CombatProfile,
        *,
        adapter_override: str = "",
        timeout_seconds: float | None = None,
        tempo_override: float | None = None,
    ) -> CombatTelemetry:
        adapter_id = adapter_override.strip().lower() or profile.adapter
        adapter = get_combat_adapter(adapter_id)
        tempo = max(0.4, min(3.0, float(tempo_override if tempo_override is not None else profile.tempo)))
        max_duration = float(timeout_seconds if timeout_seconds is not None else profile.completion.max_duration_seconds)

        perception = CombatPerception(
            paths=self.paths,
            game_id=profile.game_id,
            ocr_lang=self.ocr_lang,
            ocr_provider=self.ocr_provider,
        )

        start = time.monotonic()
        deadline = start + max(1.0, max_duration)
        initial_frame = self.frame_provider()
        identified_squad = self._maybe_identify_squad(profile, initial_frame)
        if identified_squad:
            log_service.info("SCRIPT", f"🧑‍🤝‍🧑 已识别战斗阵容：{', '.join(identified_squad)}")

        opener_executed = False
        if profile.opener_steps:
            for expr in profile.opener_steps:
                if time.monotonic() >= deadline:
                    break
                self._run_translated(expr, adapter, profile, tempo)
            opener_executed = True

        loops_completed = 0
        absent_streak = 0
        last_fired: dict[str, float] = {}
        trigger_counts: dict[str, int] = {}
        stop_reason = f"达到最大循环上限 ({profile.completion.max_loops})"

        loop_body = profile.loop_steps or ['cast_slot(1, "skill")', "combo_link()", "basic_attack(1.0)"]

        while loops_completed < profile.completion.max_loops:
            now = time.monotonic()
            if now >= deadline:
                stop_reason = f"达到战斗超时上限 ({max_duration:.1f}s)"
                break
            self.control_check()

            for step_expr in loop_body:
                now = time.monotonic()
                if now >= deadline:
                    stop_reason = f"达到战斗超时上限 ({max_duration:.1f}s)"
                    break
                frame = self.frame_provider()
                if frame is not None and profile.indicators:
                    readings = perception.evaluate_all(frame, profile.indicators, now=now)
                    done, reason, absent_streak = self._check_completion(
                        profile,
                        readings,
                        loops_completed=loops_completed,
                        absent_streak=absent_streak,
                    )
                    if done:
                        stop_reason = reason
                        return CombatTelemetry(
                            profile_id=profile.id,
                            profile_name=profile.name,
                            adapter=adapter.info.id,
                            duration_seconds=round(time.monotonic() - start, 2),
                            loops_completed=loops_completed,
                            opener_executed=opener_executed,
                            stop_reason=stop_reason,
                            trigger_counts=trigger_counts,
                            vision_ticks=perception.vision_ticks,
                            ocr_calls=perception.ocr_calls,
                            identified_squad=identified_squad,
                        )
                    self._fire_triggers(
                        profile,
                        adapter,
                        readings,
                        last_fired,
                        trigger_counts,
                        tempo=tempo,
                        now=now,
                    )
                self._run_translated(step_expr, adapter, profile, tempo)
            else:
                loops_completed += 1
                frame = self.frame_provider()
                if frame is not None and profile.indicators:
                    readings = perception.evaluate_all(frame, profile.indicators, now=time.monotonic())
                    done, reason, absent_streak = self._check_completion(
                        profile,
                        readings,
                        loops_completed=loops_completed,
                        absent_streak=absent_streak,
                    )
                    if done:
                        stop_reason = reason
                        break
                continue
            break

        telemetry = CombatTelemetry(
            profile_id=profile.id,
            profile_name=profile.name,
            adapter=adapter.info.id,
            duration_seconds=round(time.monotonic() - start, 2),
            loops_completed=loops_completed,
            opener_executed=opener_executed,
            stop_reason=stop_reason,
            trigger_counts=trigger_counts,
            vision_ticks=perception.vision_ticks,
            ocr_calls=perception.ocr_calls,
            identified_squad=identified_squad,
        )
        log_service.info(
            "SCRIPT",
            f"⚔️ 战斗结束 [{profile.name}] | 耗时={telemetry.duration_seconds}s | 循环={telemetry.loops_completed} | "
            f"插轴={sum(trigger_counts.values())}次 | 视觉检测={telemetry.vision_ticks}次(OCR {telemetry.ocr_calls}次) | 原因={stop_reason}",
        )
        return telemetry


def quantize_macro_to_rotation(raw_steps: list[str], *, quantize_grid: float = 0.05) -> list[str]:
    """将宏录制的原始键鼠序列去抖并量化为可读性更强的战斗轴动作列表。"""
    cleaned: list[str] = []
    pending_sleep = 0.0

    def flush_sleep() -> None:
        nonlocal pending_sleep
        rounded = round(round(pending_sleep / quantize_grid) * quantize_grid, 2)
        if rounded >= 0.08:
            cleaned.append(f"sleep(seconds={rounded})")
        pending_sleep = 0.0

    attack_clicks = 0
    for raw in raw_steps:
        step = raw.strip()
        if not step:
            continue
        m_sleep = re.match(r"^sleep\(\s*(?:seconds\s*=\s*)?([0-9.]+)\s*\)$", step)
        if m_sleep:
            pending_sleep += float(m_sleep.group(1))
            continue

        if re.match(r"^click\(", step) or "input_mouse_" in step:
            attack_clicks += 1
            if "input_mouse_up" in step:
                continue
            if attack_clicks == 1:
                flush_sleep()
                cleaned.append("basic_attack(0.6)")
            continue

        attack_clicks = 0
        flush_sleep()
        m_key = re.search(r'scan_code\s*=\s*["\']([1-4eEqQrR]|Shift)["\']', step)
        if m_key and "press_scan_codes" in step:
            code = m_key.group(1).upper()
            if code in {"1", "2", "3", "4"}:
                cleaned.append(f'cast_slot({code}, "skill")')
                continue
            if code == "E":
                cleaned.append("combo_link()")
                continue
        cleaned.append(step)

    flush_sleep()
    return cleaned
