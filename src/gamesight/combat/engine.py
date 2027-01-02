"""单游戏战斗轴调度引擎与宏录制转战斗轴工具。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import re
import time
from typing import Any, Callable

import numpy as np

from gamesight.combat.adapters import CombatAdapter, get_combat_adapter
from gamesight.combat.models import CombatProfile, CombatTriggerRule
from gamesight.combat.perception import (
    CombatPerception,
    IndicatorReading,
    evaluate_condition_expr,
    evaluate_single_condition,
)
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


def _split_top_args(raw_args: str) -> list[str]:
    """按顶层逗号拆分参数列表，忽略引号内的逗号。"""
    args: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escaped = False
    for ch in raw_args:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\":
            buf.append(ch)
            escaped = True
            continue
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            continue
        if ch == ",":
            token = "".join(buf).strip()
            if token:
                args.append(token)
            buf.clear()
            continue
        buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        args.append(tail)
    return args


def _parse_control_step(expr: str) -> tuple[str, dict[str, str]] | None:
    """解析 if_state / wait_until / set_flag 控制原语参数。"""
    m = re.match(r"^(if_state|wait_until|set_flag)\((.*)\)$", expr.strip())
    if not m:
        return None
    name = m.group(1).lower()
    kv: dict[str, str] = {}
    for idx, part in enumerate(_split_top_args(m.group(2))):
        if "=" in part and not (part.startswith('"') or part.startswith("'")):
            eq_idx = part.index("=")
            key_candidate = part[:eq_idx].strip()
            if re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", key_candidate):
                val = part[eq_idx + 1 :].strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                    val = val[1:-1]
                kv[key_candidate.lower()] = val
                continue
        val = part.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        kv[f"_{idx}"] = val
    return name, kv


class _CombatCompleted(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class CombatEngine:
    """结合微区感知、配队槽位、状态条件门控、起手/循环轴与反应式触发规则执行一场战斗。"""

    def __init__(
        self,
        *,
        paths: AppPaths,
        frame_provider: Callable[[], np.ndarray | None],
        step_executor: Callable[[str], bool],
        control_check: Callable[[], None] | None = None,
        ocr_lang: str = "",
        ocr_provider: Callable[[np.ndarray, str, str], tuple[bool, str]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """``clock``：战斗计时用的钟；安静模式下等用户停手的时间不算进去。"""
        self.clock = clock
        self.paths = paths
        self.frame_provider = frame_provider
        self.step_executor = step_executor
        self.control_check = control_check or (lambda: None)
        self.ocr_lang = ocr_lang
        self.ocr_provider = ocr_provider
        self._absent_since: float | None = None

    def _safe_sleep(self, seconds: float) -> None:
        deadline = self.clock() + max(0.0, float(seconds))
        while self.clock() < deadline:
            self.control_check()
            time.sleep(min(0.08, max(0.0, deadline - self.clock())))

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
                    absent_streak, self._absent_since = 0, None
                else:
                    now = self.clock()
                    if absent_streak == 0 or self._absent_since is None:
                        self._absent_since = now
                    absent_streak += 1
                    if absent_streak >= comp.absent_confirmations and now - self._absent_since >= comp.absent_seconds:
                        return True, f"目标消失连续确认 {absent_streak} 次 ({comp.target_indicator_id})", absent_streak
        return False, "", absent_streak

    def _rule_matches(
        self,
        rule: CombatTriggerRule,
        readings: dict[str, IndicatorReading],
        blackboard: dict[str, float],
        *,
        now: float,
    ) -> bool:
        if not rule.steps:
            return False
        if rule.require_all:
            if not all(evaluate_single_condition(cond, readings, blackboard, now=now) for cond in rule.require_all):
                return False
        if rule.require_any:
            if not any(evaluate_single_condition(cond, readings, blackboard, now=now) for cond in rule.require_any):
                return False
        if rule.indicator_id:
            r = readings.get(rule.indicator_id)
            if r is None:
                return False
            want_active = rule.when != "inactive"
            if r.active != want_active:
                return False
        return bool(rule.require_all or rule.require_any or rule.indicator_id)

    def _fire_triggers(
        self,
        profile: CombatProfile,
        adapter: CombatAdapter,
        readings: dict[str, IndicatorReading],
        blackboard: dict[str, float],
        last_fired: dict[str, float],
        trigger_counts: dict[str, int],
        *,
        tempo: float,
        now: float,
    ) -> None:
        ordered = sorted((t for t in profile.triggers if t.enabled), key=lambda t: t.priority, reverse=True)
        for rule in ordered:
            if not self._rule_matches(rule, readings, blackboard, now=now):
                continue
            if (now - last_fired.get(rule.id, -1e9)) < rule.cooldown_seconds:
                continue
            last_fired[rule.id] = now
            trigger_counts[rule.id] = trigger_counts.get(rule.id, 0) + 1
            log_service.info("SCRIPT", f"⚡ 触发战斗插轴 [{rule.name or rule.id}]")
            for k, ttl in rule.set_flags.items():
                blackboard[k] = self.clock() + max(0.1, float(ttl))
            for k in rule.reset_flags:
                blackboard.pop(k, None)
            for step_expr in rule.steps:
                self._run_translated(step_expr, adapter, profile, tempo)

    def _execute_combat_step(
        self,
        expr: str,
        *,
        profile: CombatProfile,
        adapter: CombatAdapter,
        perception: CombatPerception,
        blackboard: dict[str, float],
        last_fired: dict[str, float],
        trigger_counts: dict[str, int],
        tempo: float,
        deadline: float,
        loops_completed: int,
        absent_streak: int,
    ) -> int:
        """执行单条战斗步骤，支持状态条件门控(if_state)、条件等待(wait_until)与状态标记(set_flag)。"""
        ctrl = _parse_control_step(expr)
        if ctrl is None:
            self._run_translated(expr, adapter, profile, tempo)
            return absent_streak

        name, kv = ctrl
        if name == "set_flag":
            flag_name = kv.get("name") or kv.get("_0", "")
            ttl = float(kv.get("ttl") or kv.get("_1") or "8.0")
            if flag_name:
                blackboard[flag_name] = self.clock() + max(0.1, ttl)
            return absent_streak

        if name == "if_state":
            cond_expr = kv.get("cond") or kv.get("condition") or kv.get("_0", "")
            then_raw = kv.get("then") or kv.get("_1", "")
            else_raw = kv.get("else") or kv.get("_2", "")
            now = self.clock()
            frame = self.frame_provider()
            readings: dict[str, IndicatorReading] = {}
            if frame is not None and profile.indicators:
                readings = perception.evaluate_all(frame, profile.indicators, now=now)
                done, reason, absent_streak = self._check_completion(
                    profile, readings, loops_completed=loops_completed, absent_streak=absent_streak
                )
                if done:
                    raise _CombatCompleted(reason)
            branch = then_raw if evaluate_condition_expr(cond_expr, readings, blackboard, now=now) else else_raw
            if branch:
                for sub in [s.strip() for s in branch.split(";") if s.strip()]:
                    absent_streak = self._execute_combat_step(
                        sub,
                        profile=profile,
                        adapter=adapter,
                        perception=perception,
                        blackboard=blackboard,
                        last_fired=last_fired,
                        trigger_counts=trigger_counts,
                        tempo=tempo,
                        deadline=deadline,
                        loops_completed=loops_completed,
                        absent_streak=absent_streak,
                    )
            return absent_streak

        if name == "wait_until":
            cond_expr = kv.get("cond") or kv.get("condition") or kv.get("_0", "")
            wait_sec = max(0.2, float(kv.get("timeout") or kv.get("timeout_seconds") or kv.get("_1") or "5.0"))
            while_waiting = kv.get("while_waiting") or kv.get("while") or kv.get("_2", "")
            wait_deadline = min(deadline, self.clock() + wait_sec)
            while True:
                now = self.clock()
                self.control_check()
                frame = self.frame_provider()
                readings = {}
                if frame is not None and profile.indicators:
                    readings = perception.evaluate_all(frame, profile.indicators, now=now)
                    done, reason, absent_streak = self._check_completion(
                        profile, readings, loops_completed=loops_completed, absent_streak=absent_streak
                    )
                    if done:
                        raise _CombatCompleted(reason)
                    self._fire_triggers(
                        profile, adapter, readings, blackboard, last_fired, trigger_counts, tempo=tempo, now=now
                    )
                if evaluate_condition_expr(cond_expr, readings, blackboard, now=self.clock()):
                    return absent_streak
                if self.clock() >= wait_deadline:
                    return absent_streak
                if while_waiting:
                    for sub in [s.strip() for s in while_waiting.split(";") if s.strip()]:
                        self._run_translated(sub, adapter, profile, tempo)
                else:
                    self._safe_sleep(0.25)

        return absent_streak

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

        start = self.clock()
        deadline = start + max(1.0, max_duration)
        initial_frame = self.frame_provider()
        identified_squad = self._maybe_identify_squad(profile, initial_frame)
        if identified_squad:
            log_service.info("SCRIPT", f"🧑‍🤝‍🧑 已识别战斗阵容：{', '.join(identified_squad)}")

        blackboard: dict[str, float] = {}
        loops_completed = 0
        absent_streak = 0
        last_fired: dict[str, float] = {}
        trigger_counts: dict[str, int] = {}
        opener_executed = False
        stop_reason = f"达到最大循环上限 ({profile.completion.max_loops})"
        loop_body = profile.loop_steps or ['cast_slot(1, "skill")', "combo_link()", "basic_attack(1.0)"]

        try:
            if profile.opener_steps:
                for expr in profile.opener_steps:
                    if self.clock() >= deadline:
                        break
                    absent_streak = self._execute_combat_step(
                        expr,
                        profile=profile,
                        adapter=adapter,
                        perception=perception,
                        blackboard=blackboard,
                        last_fired=last_fired,
                        trigger_counts=trigger_counts,
                        tempo=tempo,
                        deadline=deadline,
                        loops_completed=loops_completed,
                        absent_streak=absent_streak,
                    )
                opener_executed = True

            while loops_completed < profile.completion.max_loops:
                now = self.clock()
                if now >= deadline:
                    stop_reason = f"达到战斗超时上限 ({max_duration:.1f}s)"
                    break
                self.control_check()

                for step_expr in loop_body:
                    now = self.clock()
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
                            raise _CombatCompleted(reason)
                        self._fire_triggers(
                            profile,
                            adapter,
                            readings,
                            blackboard,
                            last_fired,
                            trigger_counts,
                            tempo=tempo,
                            now=now,
                        )
                    absent_streak = self._execute_combat_step(
                        step_expr,
                        profile=profile,
                        adapter=adapter,
                        perception=perception,
                        blackboard=blackboard,
                        last_fired=last_fired,
                        trigger_counts=trigger_counts,
                        tempo=tempo,
                        deadline=deadline,
                        loops_completed=loops_completed,
                        absent_streak=absent_streak,
                    )
                else:
                    loops_completed += 1
                    frame = self.frame_provider()
                    if frame is not None and profile.indicators:
                        readings = perception.evaluate_all(frame, profile.indicators, now=self.clock())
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
        except _CombatCompleted as done_exc:
            stop_reason = done_exc.reason

        telemetry = CombatTelemetry(
            profile_id=profile.id,
            profile_name=profile.name,
            adapter=adapter.info.id,
            duration_seconds=round(self.clock() - start, 2),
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
