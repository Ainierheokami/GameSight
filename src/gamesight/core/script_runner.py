"""Execute parsed atomic action steps and multi-script task pipelines."""

from __future__ import annotations

import ctypes
import re
import sys
import time
from threading import Event, Thread
from typing import Any

from gamesight.core.logging_service import log_service
from gamesight.core.overlay import LogOverlay
from gamesight.input.contracts import InputController
from gamesight.input.sendinput import SendInputController
from gamesight.profiles import ScriptProfile, TaskProfile

# Windows Scan Code map for common keys
_KEY_NAME_TO_SCANCODE: dict[str, int] = {
    "ESC": 1, "ESCAPE": 1, "1": 2, "2": 3, "3": 4, "4": 5, "5": 6, "6": 7, "7": 8, "8": 9, "9": 10, "0": 11,
    "-": 12, "=": 13, "BACKSPACE": 14, "TAB": 15,
    "Q": 16, "W": 17, "E": 18, "R": 19, "T": 20, "Y": 21, "U": 22, "I": 23, "O": 24, "P": 25,
    "[": 26, "]": 27, "ENTER": 28, "RETURN": 28,
    "CTRL": 29, "CONTROL": 29, "LCTRL": 29, "RCTRL": 0xE01D,
    "A": 30, "S": 31, "D": 32, "F": 33, "G": 34, "H": 35, "J": 36, "K": 37, "L": 38,
    ";": 39, "'": 40, "`": 41,
    "SHIFT": 42, "LSHIFT": 42, "RSHIFT": 54,
    "\\": 43, "Z": 44, "X": 45, "C": 46, "V": 47, "B": 48, "N": 49, "M": 50,
    ",": 51, ".": 52, "/": 53,
    "ALT": 56, "LALT": 56, "RALT": 0xE038, "SPACE": 57, "CAPSLOCK": 58,
    "F1": 59, "F2": 60, "F3": 61, "F4": 62, "F5": 63, "F6": 64, "F7": 65, "F8": 66, "F9": 67, "F10": 68,
    "F11": 87, "F12": 88,
    "UP": 0xE048, "DOWN": 0xE050, "LEFT": 0xE04B, "RIGHT": 0xE04D,
    "HOME": 0xE047, "END": 0xE04F, "PAGEUP": 0xE049, "PAGEDOWN": 0xE051,
    "INSERT": 0xE052, "DELETE": 0xE053, "WIN": 0xE05B,
}


def _resolve_scancode(key_name: str) -> int:
    clean = key_name.strip().upper()
    if clean in _KEY_NAME_TO_SCANCODE:
        return _KEY_NAME_TO_SCANCODE[clean]
    if clean.isdigit():
        return int(clean)
    if sys.platform == "win32" and len(clean) == 1:
        # VkKeyScanW fallback
        vk = ctypes.windll.user32.VkKeyScanW(ord(clean[0])) & 0xFF
        sc = ctypes.windll.user32.MapVirtualKeyW(vk, 0)
        if sc > 0:
            return sc
    return 0


def _parse_step_expression(expr: str) -> tuple[str, dict[str, str]]:
    match = re.match(r"^(\w+)(?:\((.*)\))?$", expr.strip())
    if not match:
        return expr.strip(), {}
    kind, raw_args = match.group(1), match.group(2) or ""
    if not raw_args:
        return kind, {}
    params: dict[str, str] = {}
    for part in raw_args.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            k, v = part.split("=", 1)
            params[k.strip()] = v.strip().strip('"').strip("'")
        else:
            clean_val = part.strip('"').strip("'")
            if kind == "press_chord":
                params["keys"] = clean_val
            elif kind == "type_text":
                params["text"] = clean_val
            elif kind == "sleep":
                params["seconds"] = clean_val
            elif kind in {"press_scan_codes", "input_key_down", "input_key_up"}:
                params["scan_code"] = clean_val
            elif kind == "click":
                params["target"] = clean_val
    return kind, params


class ScriptRunner:
    def __init__(self, overlay: LogOverlay | None = None) -> None:
        self._overlay = overlay
        self._controller: InputController | None = None

    def _get_controller(self) -> InputController:
        if self._controller is None:
            self._controller = SendInputController() if sys.platform == "win32" else None
        return self._controller

    def execute_step(self, step_expr: str, stop_event: Event | None = None) -> bool:
        if stop_event and stop_event.is_set():
            return False

        kind, params = _parse_step_expression(step_expr)
        controller = self._get_controller()

        if kind == "foreground_window":
            if sys.platform == "win32":
                user32 = ctypes.windll.user32
                hwnd = user32.GetForegroundWindow()
                length = user32.GetWindowTextLengthW(hwnd)
                title = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, title, len(title))
                log_service.info("SCRIPT", f"聚焦前台窗口: [{hwnd}] {title.value}")
            return True

        elif kind == "press_chord":
            keys_str = params.get("keys", params.get("chord", ""))
            tokens = [k.strip() for k in keys_str.split("+") if k.strip()]
            scancodes = [_resolve_scancode(k) for k in tokens if _resolve_scancode(k) > 0]
            if not scancodes:
                log_service.warn("SCRIPT", f"未识别的按键组合: {keys_str}")
                return True
            log_service.info("SCRIPT", f"按键组合: {'+'.join(tokens)} (扫描码: {scancodes})")
            if controller:
                for sc in scancodes:
                    controller.key_down(sc)
                time.sleep(0.04)
                for sc in reversed(scancodes):
                    controller.key_up(sc)
            return True

        elif kind == "type_text":
            text = params.get("text", "")
            log_service.info("SCRIPT", f"输入文本: \"{text}\"")
            if controller:
                controller.type_text(text)
            return True

        elif kind == "press_scan_codes":
            raw_code = params.get("scan_code", params.get("code", "0"))
            sc = _resolve_scancode(raw_code)
            if sc > 0 and controller:
                log_service.info("SCRIPT", f"敲击按键: {raw_code} (扫描码: {sc})")
                controller.key_down(sc)
                time.sleep(0.03)
                controller.key_up(sc)
            return True

        elif kind == "sleep":
            secs = float(params.get("seconds", "1.0"))
            log_service.info("SCRIPT", f"延时等待: {secs:.2f} 秒")
            end_t = time.monotonic() + secs
            while time.monotonic() < end_t:
                if stop_event and stop_event.is_set():
                    return False
                time.sleep(min(0.05, max(0.001, end_t - time.monotonic())))
            return True

        elif kind in {"click", "input_click"}:
            x = int(params.get("x", "0"))
            y = int(params.get("y", "0"))
            btn = params.get("button", "left")
            log_service.info("SCRIPT", f"点击坐标: ({x}, {y}) 键: {btn}")
            if controller:
                controller.move_to(x, y)
                time.sleep(0.02)
                controller.mouse_down(btn)
                time.sleep(0.02)
                controller.mouse_up(btn)
            return True

        elif kind == "input_move":
            x = int(params.get("x", "0"))
            y = int(params.get("y", "0"))
            if controller:
                controller.move_to(x, y)
            return True

        elif kind == "input_mouse_down":
            btn = params.get("button", "left")
            if controller:
                controller.mouse_down(btn)
            return True

        elif kind == "input_mouse_up":
            btn = params.get("button", "left")
            if controller:
                controller.mouse_up(btn)
            return True

        elif kind == "input_scroll":
            dx = int(params.get("dx", "0"))
            dy = int(params.get("dy", "0"))
            if controller:
                controller.scroll(dx, dy)
            return True

        elif kind == "input_key_down":
            sc = _resolve_scancode(params.get("scan_code", "0"))
            if sc > 0 and controller:
                controller.key_down(sc)
            return True

        elif kind == "input_key_up":
            sc = _resolve_scancode(params.get("scan_code", "0"))
            if sc > 0 and controller:
                controller.key_up(sc)
            return True

        else:
            log_service.info("SCRIPT", f"执行动作: {step_expr}")
            return True

    def run_script(self, script: ScriptProfile, stop_event: Event | None = None) -> bool:
        log_service.info("SCRIPT", f"====== 开始执行脚本「{script.name}」({len(script.steps)} 个动作) ======")
        if self._overlay:
            self._overlay.write(f"正在执行: {script.name}")
        for idx, step_expr in enumerate(script.steps, 1):
            if stop_event and stop_event.is_set():
                log_service.warn("SCRIPT", f"脚本「{script.name}」已由用户中止。")
                return False
            log_service.debug("SCRIPT", f"[{idx:02d}/{len(script.steps):02d}] {step_expr}")
            try:
                self.execute_step(step_expr, stop_event)
            except Exception as e:
                log_service.error("SCRIPT", f"步骤 [{idx}] 执行失败: {e}", {"step": step_expr, "error": str(e)})
                if self._overlay:
                    self._overlay.write(f"执行失败: {script.name}")
                return False
        log_service.info("SCRIPT", f"====== 脚本「{script.name}」全部动作执行完成 ======")
        if self._overlay:
            self._overlay.write(f"已完成: {script.name}")
        return True

    def run_task(
        self,
        task: TaskProfile,
        scripts_map: dict[str, ScriptProfile],
        stop_event: Event | None = None,
    ) -> bool:
        log_service.info("TASK", f"====== 开始执行任务流水线「{task.name}」({len(task.scripts)} 个步骤) ======")
        if self._overlay:
            self._overlay.write(f"流水线启动: {task.name}")

        for idx, item in enumerate(task.scripts, 1):
            if stop_event and stop_event.is_set():
                log_service.warn("TASK", f"任务「{task.name}」已中止。")
                return False
            script_id = item.get("script_id") if isinstance(item, dict) else str(item)
            enabled = item.get("enabled", True) if isinstance(item, dict) else True
            if not enabled:
                log_service.info("TASK", f"流水线步骤 [{idx:02d}] 已跳过: {script_id}")
                continue
            script = scripts_map.get(script_id)
            if not script:
                log_service.warn("TASK", f"流水线步骤 [{idx:02d}] 引用了不存在的脚本: {script_id}")
                continue
            success = self.run_script(script, stop_event)
            if not success:
                log_service.error("TASK", f"任务流水线「{task.name}」在步骤 [{idx}] 失败并终止。")
                return False

        log_service.info("TASK", f"====== 任务流水线「{task.name}」全部步骤执行成功 ======")
        if self._overlay:
            self._overlay.write(f"任务完成: {task.name}")
        return True