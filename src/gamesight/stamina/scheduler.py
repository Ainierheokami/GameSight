"""基于体力回复时间与每日定点的后台自动清体力调度守护线程。"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

from gamesight.core.logging_service import log_service
from gamesight.stamina.manager import StaminaManager, in_quiet_hours, next_scheduled_timestamp
from gamesight.stamina.models import GameStaminaConfig


class StaminaScheduler:
    """周期巡检各游戏体力恢复进度与定时策略，到期自动触发对应后台清体力任务。"""

    def __init__(
        self,
        *,
        manager: StaminaManager,
        game_ids_provider: Callable[[], list[str]],
        is_busy_provider: Callable[[], bool],
        trigger_callback: Callable[[GameStaminaConfig], tuple[bool, str]],
        poll_interval_seconds: float = 20.0,
    ) -> None:
        self.manager = manager
        self.game_ids_provider = game_ids_provider
        self.is_busy_provider = is_busy_provider
        self.trigger_callback = trigger_callback
        self.poll_interval_seconds = max(1.0, float(poll_interval_seconds))
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False
        self._retry_after: dict[str, float] = {}

    def check_once(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """执行一轮调度检查，返回本轮触发记录（供后台线程及单测调用）。"""
        ts = time.time() if now is None else float(now)
        triggered: list[dict[str, Any]] = []
        game_ids = self.game_ids_provider()
        for cfg in self.manager.list_all(game_ids=game_ids):
            if not cfg.schedule_enabled:
                continue
            retry_at = self._retry_after.get(cfg.game_id, 0.0)
            if ts < retry_at:
                continue
            next_at = next_scheduled_timestamp(cfg, now=ts)
            if next_at is None or ts < next_at:
                continue
            if in_quiet_hours(cfg.quiet_hours, now=ts):
                continue
            if self.is_busy_provider():
                self._retry_after[cfg.game_id] = ts + 120.0
                log_service.info("SYSTEM", f"⏳ 体力定时已到期 [{cfg.game_id}]，当前有任务正在执行，延后 2 分钟重试。")
                continue

            est = cfg.estimate_stamina(now=ts)
            log_service.info(
                "SYSTEM",
                f"⏰ 体力定时触发 [{cfg.game_id}] | 推算{cfg.stamina_name}: {est}/{cfg.max_stamina} | 去向: {cfg.selected_target_id}",
            )
            ok, summary = self.trigger_callback(cfg)
            self.manager.record_run_result(
                cfg.game_id,
                status="triggered" if ok else "failed",
                summary=summary,
                now=ts,
            )
            triggered.append({"game_id": cfg.game_id, "ok": ok, "summary": summary, "estimated_stamina": est})
            break  # 单轮只拉起一个游戏任务，其余排队下轮避免互相抢窗口
        return triggered

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="gamesight-stamina-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        with self._lock:
            self._started = False
            self._thread = None

    def _loop(self) -> None:
        # 启动后稍作延迟再首次巡检，让各模块初始化完毕
        self._stop_event.wait(3.0)
        while not self._stop_event.is_set():
            try:
                self.check_once()
            except Exception as exc:
                log_service.warn("SYSTEM", f"体力定时器巡检异常（不影响主服务）：{exc}")
            self._stop_event.wait(self.poll_interval_seconds)
