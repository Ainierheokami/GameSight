"""Global execution hotkey listener for pausing, resuming, and stopping scripts/tasks."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any

from gamesight.core.logging_service import log_service

if TYPE_CHECKING:
    from gamesight.core.script_runner import ScriptRunner


@dataclass
class ExecutionHotkeyConfig:
    enabled: bool = True
    pause_hotkey: str = "<f7>"
    pause_label: str = "F7"
    stop_hotkey: str = "<f12>"
    stop_label: str = "F12"

    def json(self) -> dict[str, Any]:
        return asdict(self)


class ExecutionHotkeyManager:
    """Manages global hotkeys (e.g. F7 to pause/resume, F12 to emergency stop)."""

    def __init__(
        self,
        config_path: Path | None = None,
        script_runner: ScriptRunner | None = None,
    ) -> None:
        self._config_path = config_path
        self._script_runner = script_runner
        self._lock = Lock()
        self._config = ExecutionHotkeyConfig()
        self._listener: Any | None = None
        self._load_config()

    def set_script_runner(self, runner: ScriptRunner) -> None:
        self._script_runner = runner

    def get_config(self) -> ExecutionHotkeyConfig:
        with self._lock:
            return self._config

    def _load_config(self) -> None:
        if not self._config_path or not self._config_path.is_file():
            return
        try:
            data = json.loads(self._config_path.read_text(encoding="utf-8"))
            self._config = ExecutionHotkeyConfig(
                enabled=data.get("enabled", True),
                pause_hotkey=data.get("pause_hotkey", "<f7>"),
                pause_label=data.get("pause_label", "F7"),
                stop_hotkey=data.get("stop_hotkey", "<f12>"),
                stop_label=data.get("stop_label", "F12"),
            )
        except Exception as e:
            log_service.debug("SYSTEM", f"加载热键配置失败，使用默认值: {e}")

    def save_config(self, config: ExecutionHotkeyConfig) -> None:
        with self._lock:
            self._config = config
            if self._config_path:
                try:
                    self._config_path.parent.mkdir(parents=True, exist_ok=True)
                    self._config_path.write_text(
                        json.dumps(asdict(config), indent=2, ensure_ascii=False),
                        encoding="utf-8",
                    )
                except Exception as e:
                    log_service.warn("SYSTEM", f"保存热键配置失败: {e}")
        self.restart()

    def start(self) -> None:
        with self._lock:
            if not self._config.enabled:
                return
            if self._listener is not None:
                return
            try:
                from pynput import keyboard

                bindings: dict[str, Any] = {}
                if self._config.pause_hotkey:
                    bindings[self._config.pause_hotkey] = self._on_pause_triggered
                if self._config.stop_hotkey:
                    bindings[self._config.stop_hotkey] = self._on_stop_triggered

                if bindings:
                    self._listener = keyboard.GlobalHotKeys(bindings)
                    self._listener.start()
                    log_service.info(
                        "SYSTEM",
                        f"全局执行控制快捷键已激活 (暂停/恢复: {self._config.pause_label}, 停止: {self._config.stop_label})",
                    )
            except Exception as e:
                log_service.warn("SYSTEM", f"启动全局执行快捷键监听失败: {e}")

    def stop(self) -> None:
        with self._lock:
            if self._listener is not None:
                try:
                    self._listener.stop()
                except Exception:
                    pass
                self._listener = None

    def restart(self) -> None:
        self.stop()
        self.start()

    def _on_pause_triggered(self) -> None:
        if self._script_runner:
            status = self._script_runner.get_status()
            if status.is_running:
                self._script_runner.toggle_pause()

    def _on_stop_triggered(self) -> None:
        if self._script_runner:
            status = self._script_runner.get_status()
            if status.is_running:
                self._script_runner.stop()
            # 无论脚本是否在跑，按下 F12 都顺手解除锁鼠并切回主屏工作窗口
            try:
                self._script_runner.escape_focus()
            except Exception as error:
                log_service.debug("SYSTEM", f"F12 归位焦点略过: {error}")
