"""游戏体力配置、校准持久化与实时回复倒计时管理。"""

from __future__ import annotations

from pathlib import Path
import threading
import time
from typing import Any

from gamesight.stamina.models import GameStaminaConfig, StaminaTargetOption, default_stamina_configs
from gamesight.storage import AppPaths, app_paths, read_json, write_json


class StaminaManager:
    """持久化与推算各个游戏的体力状态、刷取去向及下次触发计划。"""

    def __init__(self, path: Path | None = None, *, paths: AppPaths | None = None) -> None:
        self.paths = paths or app_paths
        self.path = path or self.paths.config_dir / "stamina.json"
        self._lock = threading.Lock()
        self._ensure_loaded()

    def _read_raw(self) -> dict[str, dict[str, Any]]:
        doc = read_json(self.path, {"schema_version": 2, "games": {}})
        games = doc.get("games") if isinstance(doc, dict) else {}
        return dict(games) if isinstance(games, dict) else {}

    def _write_raw(self, games: dict[str, dict[str, Any]]) -> None:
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
            return GameStaminaConfig(game_id=clean_gid)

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

    def calibrate(self, game_id: str, current_stamina: int, *, max_stamina: int | None = None, now: float | None = None) -> GameStaminaConfig:
        """校准游戏当前体力读数并记录此刻时间戳作为恢复推算零点。"""
        ts = time.time() if now is None else float(now)
        cfg = self.get(game_id)
        if max_stamina is not None and max_stamina >= 60:
            cfg.max_stamina = int(max_stamina)
        cfg.last_known_stamina = max(0, min(cfg.max_stamina, int(current_stamina)))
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
        sec_trigger = cfg.seconds_until_stamina(cfg.trigger_stamina, now=ts)
        next_run_at = next_scheduled_timestamp(cfg, now=ts)
        return {
            **cfg.json(),
            "estimated_stamina": est,
            "seconds_to_full": round(sec_full),
            "full_at": round(ts + sec_full, 1) if est < cfg.max_stamina else ts,
            "seconds_to_trigger": round(sec_trigger),
            "trigger_at": round(ts + sec_trigger, 1) if est < cfg.trigger_stamina else ts,
            "next_run_at": round(next_run_at, 1) if next_run_at else None,
            "seconds_to_next_run": round(max(0.0, next_run_at - ts)) if next_run_at else None,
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
