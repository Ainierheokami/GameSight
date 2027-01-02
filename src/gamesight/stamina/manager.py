"""游戏体力配置、校准持久化与实时回复倒计时管理。"""

from __future__ import annotations

from pathlib import Path
import threading
import time
from typing import Any

from gamesight.stamina.models import GameStaminaConfig, StaminaTargetOption, default_stamina_configs, stamina_preset
from gamesight.storage import AppPaths, app_paths, read_json, write_json


class StaminaManager:
    """持久化与推算各个游戏的体力状态、刷取去向及下次触发计划。"""

    def __init__(self, path: Path | None = None, *, paths: AppPaths | None = None, read_only: bool = False) -> None:
        self._read_only = read_only  # 只借配置算一算，什么都不存
        self.paths = paths or app_paths
        self.path = path or self.paths.config_dir / "stamina.json"
        self._lock = threading.Lock()
        self._ensure_loaded()

    def _read_raw(self) -> dict[str, dict[str, Any]]:
        doc = read_json(self.path, {"schema_version": 2, "games": {}})
        games = doc.get("games") if isinstance(doc, dict) else {}
        return dict(games) if isinstance(games, dict) else {}

    def _write_raw(self, games: dict[str, dict[str, Any]]) -> None:
        if self._read_only:
            return
        write_json(self.path, {"schema_version": 2, "games": games})

    def _ensure_loaded(self) -> None:
        with self._lock:
            raw = self._read_raw()
            defaults = default_stamina_configs()
            changed = False
            for gid, cfg in defaults.items():
                if gid not in raw:
                    raw[gid] = cfg.json()
                    changed = True
                    continue
                existing_opts = raw[gid].get("target_options")
                if not isinstance(existing_opts, list):
                    raw[gid]["target_options"] = [opt.json() for opt in cfg.target_options]
                    changed = True
                    continue
                existing_ids = {str(item.get("id", "")).strip() for item in existing_opts if isinstance(item, dict)}
                prepended: list[dict[str, Any]] = []
                appended: list[dict[str, Any]] = []
                for opt in cfg.target_options:
                    if opt.id not in existing_ids:
                        if opt.category == "培养目标":
                            prepended.append(opt.json())
                        else:
                            appended.append(opt.json())
                        changed = True
                if prepended or appended:
                    raw[gid]["target_options"] = prepended + existing_opts + appended
                for item in raw[gid]["target_options"]:
                    if not isinstance(item, dict):
                        continue
                    if item.get("id") == "cavern_relic" and int(item.get("max_batch", 1) or 1) == 1:
                        item["max_batch"] = 6
                        changed = True
                    # 防止 endfield_script_06 改为 smart_clear_stamina 后与 protocol_exp 产生递归调用
                    if item.get("id") == "protocol_exp" and item.get("script_id") == "endfield_script_06":
                        item["script_id"] = "endfield_helper_protocol_clear"
                        changed = True
                    if item.get("id") == "protocol_gold" and int(item.get("entry_nth", 1) or 1) == 1 and not item.get("script_id"):
                        item["entry_nth"] = 2
                        changed = True
                    if item.get("id") == "protocol_weapon" and int(item.get("entry_nth", 1) or 1) == 1 and not item.get("script_id"):
                        item["entry_nth"] = 3
                        changed = True
            if changed:
                self._write_raw(raw)

    def get(self, game_id: str) -> GameStaminaConfig:
        clean_gid = game_id.strip()
        with self._lock:
            raw = self._read_raw()
            if clean_gid in raw:
                return GameStaminaConfig.from_dict(raw[clean_gid], game_id=clean_gid)
            defaults = default_stamina_configs()
            if clean_gid in defaults:
                raw[clean_gid] = defaults[clean_gid].json()
                self._write_raw(raw)
                return defaults[clean_gid]
            preset = self._preset(clean_gid)
            if preset is not None:
                raw[clean_gid] = preset.json()
                self._write_raw(raw)
                return preset
            return GameStaminaConfig(game_id=clean_gid)

    def _preset(self, game_id: str) -> GameStaminaConfig | None:
        folder = self.paths.game_dir(game_id) if game_id else None
        doc = read_json(folder / "game.json", {}) if folder is not None else {}
        return stamina_preset(game_id, str(doc.get("name", ""))) if isinstance(doc, dict) else None

    def list_all(self, *, game_ids: list[str] | None = None) -> list[GameStaminaConfig]:
        with self._lock:
            raw = self._read_raw()
        ids = list(game_ids) if game_ids is not None else list(raw.keys())
        seen: set[str] = set()
        result: list[GameStaminaConfig] = []
        for gid in ids:
            if not gid or gid in seen:
                continue
            seen.add(gid)
            result.append(self.get(gid))
        return result

    def upsert(self, config: GameStaminaConfig) -> GameStaminaConfig:
        clean = GameStaminaConfig.from_dict(config.json(), game_id=config.game_id)
        if not clean.game_id:
            raise ValueError("game_id is required")
        with self._lock:
            raw = self._read_raw()
            # 保留校准与最近运行时间戳除非显式覆盖
            prev = raw.get(clean.game_id, {})
            if clean.last_calibrated_at <= 0 and prev.get("last_calibrated_at"):
                clean.last_known_stamina = int(prev.get("last_known_stamina", clean.last_known_stamina))
                clean.last_calibrated_at = float(prev.get("last_calibrated_at", 0.0))
                clean.cycle_anchor_at = float(prev.get("cycle_anchor_at", prev.get("last_calibrated_at", 0.0)))
                clean.phase_locked = bool(prev.get("phase_locked", False))
                clean.last_synced_at = float(prev.get("last_synced_at", 0.0))
                clean.last_prediction_error = prev.get("last_prediction_error")
                clean.avg_abs_error = float(prev.get("avg_abs_error", 0.0) or 0.0)
                clean.sync_samples = int(prev.get("sync_samples", 0) or 0)
            if clean.overflow_at <= 0 and prev.get("overflow_at"):
                clean.last_known_overflow = int(prev.get("last_known_overflow", 0) or 0)
                clean.overflow_at = float(prev["overflow_at"])
            if clean.last_run_at <= 0 and prev.get("last_run_at"):
                clean.last_run_at = float(prev.get("last_run_at", 0.0))
                clean.last_run_status = str(prev.get("last_run_status", ""))
                clean.last_run_summary = str(prev.get("last_run_summary", ""))
            raw[clean.game_id] = clean.json()
            self._write_raw(raw)
        return clean

    def select_target(self, game_id: str, target_id: str) -> GameStaminaConfig:
        cfg = self.get(game_id)
        if target_id.strip() and cfg.target_options and not any(o.id == target_id.strip() for o in cfg.target_options):
            raise KeyError(f"Unknown stamina target option: {target_id}")
        cfg.selected_target_id = target_id.strip()
        with self._lock:
            raw = self._read_raw()
            raw[cfg.game_id] = cfg.json()
            self._write_raw(raw)
        return cfg

    def add_target_option(self, game_id: str, option: StaminaTargetOption) -> GameStaminaConfig:
        cfg = self.get(game_id)
        replaced = False
        next_opts: list[StaminaTargetOption] = []
        for opt in cfg.target_options:
            if opt.id == option.id:
                next_opts.append(option)
                replaced = True
            else:
                next_opts.append(opt)
        if not replaced:
            next_opts.append(option)
        cfg.target_options = next_opts
        if not cfg.selected_target_id:
            cfg.selected_target_id = option.id
        with self._lock:
            raw = self._read_raw()
            raw[cfg.game_id] = cfg.json()
            self._write_raw(raw)
        return cfg

    def calibrate(
        self,
        game_id: str,
        current_stamina: int,
        *,
        max_stamina: int | None = None,
        next_point_in_seconds: float | None = None,
        overflow: int | None = None,
        preserve_phase: bool = True,
        track_prediction_error: bool = True,
        now: float | None = None,
    ) -> GameStaminaConfig:
        """校准游戏当前体力并做高精周期对齐，自动保留回复相位与记录离线预测偏差。"""
        ts = time.time() if now is None else float(now)
        cfg = self.get(game_id)
        if overflow is not None:
            cfg.last_known_overflow, cfg.overflow_at = max(0, int(overflow)), ts
        elif cfg.overflow_at > 0:  # 改体力的起点之前，先把已经攒下的算进去
            cfg.last_known_overflow, cfg.overflow_at = cfg.estimate_overflow(now=ts), ts
        had_baseline = cfg.last_calibrated_at > 0
        prev_est = cfg.estimate_stamina(now=ts) if had_baseline else None
        prev_known = cfg.last_known_stamina
        prev_anchor = cfg.effective_anchor()

        if max_stamina is not None and max_stamina >= 60:
            cfg.max_stamina = int(max_stamina)
        observed = max(0, int(current_stamina))  # 用了恢复道具会超过上限，照实记
        step_sec = cfg.recovery_seconds_per_point

        if track_prediction_error and had_baseline and prev_est is not None:
            err = observed - prev_est
            cfg.last_prediction_error = err
            n = cfg.sync_samples
            cfg.avg_abs_error = round(((cfg.avg_abs_error * n) + abs(err)) / (n + 1), 2)
            cfg.sync_samples = n + 1

        if observed >= cfg.max_stamina:
            cfg.cycle_anchor_at = ts
            cfg.phase_locked = False
        elif next_point_in_seconds is not None and 0 < float(next_point_in_seconds) <= step_sec + 1.0:
            rem = min(step_sec, max(0.5, float(next_point_in_seconds)))
            cfg.cycle_anchor_at = ts - (step_sec - rem)
            cfg.phase_locked = True
        elif (
            preserve_phase
            and had_baseline
            and prev_anchor > 0
            and prev_est is not None
            and prev_est < cfg.max_stamina
            and abs(observed - prev_est) <= 1
        ):
            elapsed = max(0.0, ts - prev_anchor)
            elapsed_mod = elapsed % step_sec
            if observed == prev_est:
                # 推算与实际完全吻合，严格延续原来的秒级周期相位（0 额外漂移）
                cfg.cycle_anchor_at = ts - elapsed_mod
            elif observed == prev_known + 1 and 0.15 * step_sec <= elapsed <= 1.85 * step_sec:
                # 若正好在刚跳 +1 时抓到，把跳变点收敛为周期起点，提升后续预测精度
                cfg.cycle_anchor_at = ts
                cfg.phase_locked = True
            else:
                cfg.cycle_anchor_at = ts - elapsed_mod
        else:
            cfg.cycle_anchor_at = ts
            cfg.phase_locked = False

        cfg.last_known_stamina = observed
        cfg.last_calibrated_at = ts
        cfg.last_synced_at = ts
        with self._lock:
            raw = self._read_raw()
            raw[cfg.game_id] = cfg.json()
            self._write_raw(raw)
        return cfg

    def record_consumption(self, game_id: str, spent_stamina: int, *, now: float | None = None) -> GameStaminaConfig:
        """在消耗体力（如清完一波副本）后扣减点数，若未曾满仓则无损继承原本的回复时钟相位。"""
        ts = time.time() if now is None else float(now)
        cfg = self.get(game_id)
        spent = max(0, int(spent_stamina))
        before = cfg.estimate_stamina(now=ts)
        if cfg.overflow_at > 0:
            cfg.last_known_overflow, cfg.overflow_at = cfg.estimate_overflow(now=ts), ts
        after = max(0, before - spent)
        step_sec = cfg.recovery_seconds_per_point
        prev_anchor = cfg.effective_anchor()

        if before >= cfg.max_stamina or prev_anchor <= 0:
            # 满仓状态之前是停表状态，消耗后从此瞬间起重新开始计时恢复
            cfg.cycle_anchor_at = ts
            cfg.phase_locked = True if before >= cfg.max_stamina else False
        else:
            # 未满仓时服务端恢复计时器不会重置，保留亚点级余数进度
            elapsed_mod = max(0.0, ts - prev_anchor) % step_sec
            cfg.cycle_anchor_at = ts - elapsed_mod

        cfg.last_known_stamina = after
        cfg.last_calibrated_at = ts
        with self._lock:
            raw = self._read_raw()
            raw[cfg.game_id] = cfg.json()
            self._write_raw(raw)
        return cfg

    def record_run_result(self, game_id: str, *, status: str, summary: str, now: float | None = None) -> GameStaminaConfig:
        ts = time.time() if now is None else float(now)
        cfg = self.get(game_id)
        cfg.last_run_at = ts
        cfg.last_run_status = status.strip()
        cfg.last_run_summary = summary.strip()
        with self._lock:
            raw = self._read_raw()
            raw[cfg.game_id] = cfg.json()
            self._write_raw(raw)
        return cfg

    def telemetry(self, game_id: str, *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        cfg = self.get(game_id)
        est = cfg.estimate_stamina(now=ts)
        sec_full = cfg.seconds_until_stamina(cfg.max_stamina, now=ts)
        sec_next = cfg.next_point_in_seconds(now=ts)
        sec_trigger = cfg.seconds_until_stamina(cfg.trigger_stamina, now=ts)
        next_run_at = next_scheduled_timestamp(cfg, now=ts)
        offline_elapsed = round(max(0.0, ts - cfg.last_calibrated_at)) if cfg.last_calibrated_at > 0 else 0
        return {
            **cfg.json(),
            "estimated_stamina": est,
            "seconds_to_next_point": round(sec_next),
            "seconds_to_full": round(sec_full),
            "full_at": round(ts + sec_full, 1) if est < cfg.max_stamina else ts,
            "estimated_overflow": cfg.estimate_overflow(now=ts),
            "overflow_known": cfg.overflow_max > 0 and cfg.overflow_at > 0,
            "seconds_to_overflow_full": round(cfg.seconds_until_overflow_full(now=ts)),
            "seconds_to_trigger": round(sec_trigger),
            "trigger_at": round(ts + sec_trigger, 1) if est < cfg.trigger_stamina else ts,
            "next_run_at": round(next_run_at, 1) if next_run_at else None,
            "seconds_to_next_run": round(max(0.0, next_run_at - ts)) if next_run_at else None,
            "offline_elapsed_seconds": offline_elapsed,
            "in_quiet_hours": in_quiet_hours(cfg.quiet_hours, now=ts),
        }


def _parse_hhmm(value: str) -> tuple[int, int] | None:
    parts = (value or "").strip().split(":")
    if len(parts) != 2:
        return None
    try:
        h, m = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h, m


def in_quiet_hours(quiet_hours: str, *, now: float | None = None) -> bool:
    """判断当前本地时间是否处于免打扰时段（支持跨午夜格式如 01:00-07:30）。"""
    text = (quiet_hours or "").strip()
    if "-" not in text:
        return False
    left, right = text.split("-", 1)
    start_hm = _parse_hhmm(left)
    end_hm = _parse_hhmm(right)
    if start_hm is None or end_hm is None:
        return False
    lt = time.localtime(time.time() if now is None else float(now))
    cur_m = lt.tm_hour * 60 + lt.tm_min
    s_m = start_hm[0] * 60 + start_hm[1]
    e_m = end_hm[0] * 60 + end_hm[1]
    if s_m <= e_m:
        return s_m <= cur_m < e_m
    return cur_m >= s_m or cur_m < e_m


def next_scheduled_timestamp(cfg: GameStaminaConfig, *, now: float | None = None) -> float | None:
    """综合体力阈值回复倒计时与每日定点策略，计算最近一次自动触发时间戳。"""
    if not cfg.schedule_enabled:
        return None
    ts = time.time() if now is None else float(now)
    candidates: list[float] = []

    if cfg.schedule_mode in {"stamina_threshold", "hybrid"}:
        sec_trig = cfg.seconds_until_stamina(cfg.trigger_stamina, now=ts)
        # 若刚完成过运行且不到 20 分钟冷却期，防止已经到达或未校准时立即重触发
        cooldown_until = cfg.last_run_at + 1200.0 if cfg.last_run_at > 0 else 0.0
        candidates.append(max(ts + sec_trig, cooldown_until))

    if cfg.schedule_mode in {"daily_time", "hybrid"}:
        hm = _parse_hhmm(cfg.daily_time)
        if hm is not None:
            lt = time.localtime(ts)
            today_target = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hm[0], hm[1], 0, lt.tm_wday, lt.tm_yday, lt.tm_isdst))
            already_ran_today = cfg.last_run_at > 0 and cfg.last_run_at >= today_target - 300.0
            missed_window = (ts - today_target) > 900.0
            if already_ran_today or missed_window:
                today_target += 86400.0
            candidates.append(today_target)

    return min(candidates) if candidates else None
