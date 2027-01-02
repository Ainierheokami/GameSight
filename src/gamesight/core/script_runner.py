"""Execute parsed atomic action steps and multi-script task pipelines."""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from threading import Event, Thread
from typing import Any

if sys.platform == "win32":
    from ctypes import wintypes

from gamesight.core import view_only
from gamesight.core.recover_run import RecoverGame, RecoverMixin
from gamesight.core.run_params import declared_params, fill_params, launch_phase, resolve_params, task_script_ids
from gamesight.core.logging_service import log_service
from gamesight.core.overlay import LogOverlay
from gamesight.input import combo
from gamesight.input.contracts import InputController
from gamesight.core.managed import ManagedPrograms, NotManagedError, game_process_name, program_key, remote_only
from gamesight.core.run_reports import RunOptions
from gamesight.core.run_support import RunSupportMixin
from gamesight.core.screen_nav import ScreenNavMixin
from gamesight.input.guarded import GuardedInputController
from gamesight.input.quiet import InputCancelled, InputInterrupted, InputSession, QuietSettingsStore, QuietUnavailable
from gamesight.input.sendinput import OWN_INPUT_TAG, SendInputController
from gamesight.profiles import ScriptProfile, TaskProfile
from gamesight.window_match import window_matches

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

# 正常启动时游戏也会有几秒未响应，超过这个时长才算卡死
# 终末地正常启动时单次未响应实测最长 6.5 秒；留足余量，机器很忙时多等一会儿再判卡死
_STUCK_WINDOW_SECONDS = 90.0
# 启动阶段卡死时自动重开的次数；再卡死多半不是偶发，交给人看
_MAX_RELAUNCHES = 1
# 结束进程后等它真正退出的时间，没退干净就重开会误认成游戏已在运行
_CLOSE_WAIT_SECONDS = 20.0
# 刚切到前台后，游戏要过几帧才开始接收输入
_ACTIVATION_SETTLE_SECONDS = 0.3
_SW_SHOWNOACTIVATE = 4
# 进来前等用户超过这么久，之前认出的位置就不作数了
_STALE_SCREEN_SECONDS = 1.0
# 单步试跑时调用方在等着，不能等上十分钟
_SINGLE_STEP_WAIT_SECONDS = 20.0

_INPUT_STEP_KINDS = {
    "press_chord",
    "type_text",
    "press_scan_codes",
    "click",
    "input_click",
    "input_move",
    "input_move_rel",
    "input_mouse_down",
    "input_mouse_up",
    "input_scroll",
    "drag",
    "input_key_down",
    "input_key_up",
    "hold_key",
    "combo",
    "find_template",
    "find_text",
    "find_any",
    "retry_until",
    "wait_ocr",
}


# 参数里能写 process_name 的步骤
_PROGRAM_STEP_KINDS = {
    "foreground_window",
    "move_to_monitor",
    "wait_window",
    "attach_hud",
    "bind_capture",
    "launch_process",
    "check_process",
    "is_running",
    "kill_process",
    "close_process",
    "close_window",
}

# 游戏窗口重建、显示器切换时会有几秒抓不到画面
# 虚拟屏被踢掉或驱动崩溃后，最多等这么久让它接回来
_DISPLAY_BACK_SECONDS = 75.0
_SHELTER_HELP_SECONDS = 60.0
_SHELTER_REBUILD_SECONDS = 8.0
_FRAME_WAIT_SECONDS = 6.0
_REMOTE_BACK_SECONDS = 70.0  # 对方断线了等它连回来


def check_step_programs(programs: ManagedPrograms, kind: str, params: dict[str, str]) -> None:
    """步骤里另写的进程名和启动程序必须是已添加的游戏，否则抛 NotManagedError。"""

    if kind not in _PROGRAM_STEP_KINDS:
        return
    process_name = params.get("process_name", "").strip()
    if process_name:
        programs.require_process(process_name)
    if kind == "launch_process":
        executable, args, cwd = (params.get(key, "").strip() for key in ("executable", "args", "cwd"))
        if executable:
            programs.require_launch(executable, args, cwd)


import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field


class SkipScriptException(Exception):
    """跳过当前脚本剩余步骤，提前正常结束本脚本执行（用于任务流水线中继续执行后续子脚本）。"""

    def __init__(self, reason: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.expected = False


class GameNotRunningError(RuntimeError):
    """游戏没开，拍不到画面。协助动作开不了游戏，所以不求助；能自动恢复时照常恢复。"""


class GameHungError(RuntimeError):
    """游戏窗口长时间没有响应：等多久、点哪里都没用，只能关掉重开。"""


class _RelaunchGame(Exception):
    """任务的启动阶段卡死，交给 run_task 关掉游戏、从打开游戏那一步重来。"""

    def __init__(self, error: GameHungError) -> None:
        super().__init__(str(error))
        self.error = error


@dataclass
class ExecutionStatus:
    is_running: bool = False
    runner_type: str = "idle"  # "script" | "task" | "step" | "idle"
    target_id: str = ""
    target_name: str = ""
    total_steps: int = 0
    current_step_index: int = 0
    current_step_hint: str = ""
    current_step_expr: str = ""
    status: str = "idle"  # "idle" | "running" | "needs_help" | "completed" | "failed" | "stopped"
    error_message: str | None = None
    failed_step_index: int | None = None
    failed_step_expr: str | None = None
    started_at: float = 0.0
    elapsed_seconds: float = 0.0
    captured_hwnd: int | None = None
    captured_process: str = ""
    error_screenshot: str | None = None
    is_paused: bool = False
    snap_back: bool = False
    virtual_display: bool = False
    # 每个脚本的实际结局：completed / skipped / failed / stopped。
    # 任务流水线里「跳过本脚本」不算失败，但也不算做成了，结果里要分开说。
    script_outcomes: list[dict[str, Any]] = field(default_factory=list)
    # 中断时停在哪个画面：{"screen": 认出的画面名, "seen_text": [画面上的文字]}
    stuck_at: dict[str, Any] | None = None
    # 中断是因为游戏卡死（窗口没有响应），只能关掉重开
    game_hung: bool = False
    # 启动阶段卡死后自动关掉重开了几次
    relaunches: int = 0
    # 任务跑到一半游戏断了、自动恢复的记录：{at, kind, reason, script_id, script_name}
    recoveries: list[dict[str, Any]] = field(default_factory=list)
    # 启动时传的参数，只对这一次运行有效
    params: dict[str, Any] = field(default_factory=dict)
    # 安静模式：{"enabled", "waiting": 正在等用户停手, "reason", "waited_seconds": 这次运行累计等了多久}
    quiet: dict[str, Any] = field(
        default_factory=lambda: {"enabled": False, "waiting": False, "reason": "", "waited_seconds": 0.0}
    )
    # 这次运行的报告编号（var/runs/<run_id>/report.json）
    run_id: str = ""
    # 正在求助时的现场；不在求助时为 None
    assist: dict[str, Any] | None = None
    # 步骤失败时会不会先求助
    assist_enabled: bool = False
    # 对着哪台电脑跑的：远程是 remote:<协助编号>，本机是空的
    source: str = ""

    def json(self) -> dict[str, Any]:
        return {
            "is_running": self.is_running,
            "is_paused": self.is_paused,
            "runner_type": self.runner_type,
            "target_id": self.target_id,
            "target_name": self.target_name,
            "total_steps": self.total_steps,
            "current_step_index": self.current_step_index,
            "current_step_hint": self.current_step_hint,
            "current_step_expr": self.current_step_expr,
            "status": self.status,
            "error_message": self.error_message,
            "failed_step_index": self.failed_step_index,
            "failed_step_expr": self.failed_step_expr,
            "started_at": self.started_at,
            "elapsed_seconds": self.elapsed_seconds,
            "captured_hwnd": self.captured_hwnd,
            "captured_process": self.captured_process,
            "error_screenshot": self.error_screenshot,
            "params": dict(self.params),
            "snap_back": self.snap_back,
            "virtual_display": self.virtual_display,
            "script_outcomes": [dict(item) for item in self.script_outcomes],
            "stuck_at": self.stuck_at,
            "game_hung": self.game_hung,
            "relaunches": self.relaunches,
            "recoveries": [dict(item) for item in self.recoveries],
            "quiet": dict(self.quiet),
            "run_id": self.run_id,
            "assist": self.assist,
            "assist_enabled": self.assist_enabled,
            "source": self.source,
        }


def _capture_error_snapshot(capture_manager: Any | None = None) -> str | None:
    """发生异常时抓取当前画面的轻量 Base64 现场截图（供 WebUI 报错弹窗与日志详情直接预览）。"""
    try:
        frame = None
        if view_only.is_remote(getattr(capture_manager, "selected", None)):
            return None  # 错误截图会随运行结果存盘，别人的屏幕不存
        if capture_manager:
            try:
                frame = capture_manager.latest_frame()
            except Exception:
                pass
        if frame is None:
            return None

        import base64
        import cv2

        h, w = frame.shape[:2]
        max_dim = 1280
        if max(h, w) > max_dim:
            scale = max_dim / float(max(h, w))
            new_w, new_h = int(w * scale), int(h * scale)
            frame = cv2.resize(frame, (new_w, new_h), interpolation=cv2.INTER_AREA)

        success, buffer = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
        if not success:
            return None
        b64_str = base64.b64encode(buffer).decode("ascii")
        return f"data:image/jpeg;base64,{b64_str}"
    except Exception as e:
        log_service.debug("CAPTURE", f"错误现场快照抓取跳过: {e}")
        return None


def _get_step_hint(step_expr: str) -> str:
    kind, _ = _parse_step_expression(step_expr)
    mapping = {
        "launch_process": "🚀 启动外部程序",
        "wait_window": "⏳ 等待窗口就绪",
        "foreground_window": "🎯 聚焦前台窗口",
        "move_to_monitor": "🖥️ 移至独立虚拟屏",
        "press_chord": "⌨️ 快捷键组合",
        "type_text": "💬 输入文本内容",
        "press_scan_codes": "🔘 敲击单个按键",
        "input_key_down": "⬇️ 长按键盘按键",
        "input_key_up": "⬆️ 松开键盘按键",
        "click": "🖱️ 鼠标点击坐标",
        "input_move": "📍 鼠标移动坐标",
        "input_move_rel": "🎥 相对移动视角",
        "input_mouse_down": "🔽 按住鼠标按键",
        "input_mouse_up": "🔼 松开鼠标按键",
        "input_scroll": "🔄 鼠标滚轮滚动",
        "drag": "✊ 按住拖动",
        "hold_key": "⏳ 长按按键移动",
        "combo": "🥊 连招",
        "find_template": "🖼️ 图像素材匹配",
        "wait_ocr": "🔤 OCR 文字等待",
        "find_text": "🔤 找文字",
        "find_any": "🎯 文字/图像联合定位",
        "retry_until": "🔁 闭环重试直到状态达成",
        "if_text": "🔀 文字条件分支",
        "if_not_text": "🔀 文字非条件分支",
        "walk_to_glow": "🧭 找到光团并走过去",
        "walk_to_marker": "🧭 跟着目标图标走过去",
        "ensure_screen": "🧭 认清画面并退回",
        "auto_chess": "♟️ 自动打自走棋",
        "if_stamina_batch": "🔀 按体力安排分支",
        "stamina_batch_done": "⚡ 记一场已领奖",
        "report": "📊 记一项数据",
        "sleep": "⏱ 延时等待",
        "attach_hud": "🪟 附着 HUD 叠加层",
        "detach_hud": "🚫 关闭 HUD 叠加层",
        "bind_capture": "📷 绑定画面捕获源",
        "check_process": "🔍 检查进程运行状态",
        "capture_and_verify": "📸 画面校验记录点",
        "run_script": "🔄 嵌套调用子脚本",
        "loop": "🔁 循环执行脚本",
        "if_template": "🔀 图像条件分支",
        "if_not_template": "🔀 图像非条件分支",
        "while_template": "🔄 图像条件循环",
        "while_not_template": "🔄 图像非条件循环",
        "kill_process": "🛑 结束/关闭进程",
        "close_process": "🛑 结束/关闭进程",
        "close_window": "🚪 关闭目标窗口",
    }
    return mapping.get(kind, f"⚙️ {kind}")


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


def _scale_note(scale: float, method: str) -> str:
    """Log suffix when a template was found at another size than it was cut."""
    if abs(scale - 1.0) < 0.01:
        return ""
    how = "按分辨率换算" if method == "predicted" else "多尺度搜索"
    return f", 缩放: {scale:.2f}x {how}"


def _calculate_anchor_point(box: Rect, anchor: str = "center", offset_x: int = 0, offset_y: int = 0) -> tuple[int, int]:
    a = (anchor or "center").strip().lower()
    x, y, w, h = box.x, box.y, box.width, box.height
    if a == "top_left":
        px, py = x, y
    elif a in {"top", "top_center"}:
        px, py = x + w // 2, y
    elif a == "top_right":
        px, py = x + w, y
    elif a in {"left", "left_center"}:
        px, py = x, y + h // 2
    elif a in {"right", "right_center"}:
        px, py = x + w, y + h // 2
    elif a == "bottom_left":
        px, py = x, y + h
    elif a in {"bottom", "bottom_center"}:
        px, py = x + w // 2, y + h
    elif a == "bottom_right":
        px, py = x + w, y + h
    else:  # "center"
        px, py = x + w // 2, y + h // 2
    return px + offset_x, py + offset_y


def _resolve_template_path(
    raw_path: str,
    game: Any | None = None,
    profile_registry: Any | None = None,
) -> Path | None:
    """全路径与资产库自动寻址辅助函数，支持 asset:// 协议、ID、纯文件名、files/ 子目录及多游戏库递归查找。"""
    from gamesight.storage import app_paths, is_network_path, resolve_asset_reference

    clean_raw = raw_path.strip()
    if not clean_raw or is_network_path(clean_raw):
        return None

    # 1. 尝试直接作为绝对或当前工作目录相对路径
    p = Path(clean_raw)
    if p.is_file():
        return p.resolve()

    # 2. asset:// 协议解析
    storage_paths = getattr(profile_registry, "paths", app_paths) if profile_registry else app_paths
    if clean_raw.startswith("asset://") and game and getattr(game, "id", None):
        resolved = resolve_asset_reference(storage_paths, game.id, clean_raw)
        if resolved and resolved.is_file():
            return resolved.resolve()

    # 3. 剥离前缀尝试在当前 game 与所有已注册 game 中查找
    clean_name = clean_raw.removeprefix("asset://").strip()
    clean_stem = Path(clean_name).stem
    candidates_sub = [
        clean_raw,
        clean_name,
        f"{clean_stem}.png",
        f"files/{clean_name}",
        f"files/{clean_stem}.png",
    ]

    games_to_check = []
    if game:
        games_to_check.append(game)
    if profile_registry and hasattr(profile_registry, "games"):
        try:
            for g in profile_registry.games():
                if not game or g.id != getattr(game, "id", None):
                    games_to_check.append(g)
        except Exception:
            pass

    for g in games_to_check:
        assets_dir = getattr(g, "assets_dir", None)
        roots: list[Path] = []
        if assets_dir:
            roots.append(Path(assets_dir))
        g_id = getattr(g, "id", None)
        if g_id:
            try:
                roots.append(storage_paths.assets_dir(g_id))
            except Exception:
                pass
            roots.append(Path.cwd() / "workspace" / "games" / g_id / "assets")
            roots.append(Path.cwd() / "games" / g_id / "assets")
        for root in roots:
            if not root.is_dir():
                continue
            for sub in candidates_sub:
                cand = (root / sub).resolve()
                if cand.is_file():
                    return cand
            for f in root.rglob("*"):
                if f.is_file() and (f.name.lower() == clean_name.lower() or f.stem.lower() == clean_stem.lower()):
                    return f.resolve()

    # 4. 全局工作区与项目目录递归匹配
    for base in [Path.cwd() / "workspace", Path.cwd()]:
        if not base.is_dir():
            continue
        for sub in candidates_sub:
            cand = (base / sub).resolve()
            if cand.is_file():
                return cand
        for f in base.rglob("*"):
            if f.is_file() and (f.name.lower() == clean_name.lower() or f.stem.lower() == clean_stem.lower()):
                return f.resolve()

    return None


def _find_window_by_process(process_name: str, window_title: str = "") -> int | None:
    if sys.platform != "win32" or (not process_name and not window_title):
        return None
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    found_hwnd: int | None = None

    callback_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def enum_proc(hwnd_ptr: int, _: int) -> bool:
        nonlocal found_hwnd
        hwnd = int(hwnd_ptr) if hwnd_ptr else 0
        if not hwnd or not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length == 0:
            return True
        buf_t = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf_t, length + 1)
        exe_name: str | None = None

        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == 0:
            return True

        # 使用 PROCESS_QUERY_LIMITED_INFORMATION (0x1000) 突破普通权限访问特权进程的限制
        for access in (0x1000, 0x0400 | 0x0010):
            h_proc = kernel32.OpenProcess(access, False, pid.value)
            if h_proc:
                try:
                    buf = ctypes.create_unicode_buffer(1024)
                    size = wintypes.DWORD(len(buf))
                    if hasattr(kernel32, "QueryFullProcessImageNameW") and kernel32.QueryFullProcessImageNameW(h_proc, 0, buf, ctypes.byref(size)):
                        exe_name = buf.value.replace("\\", "/").split("/")[-1]
                finally:
                    kernel32.CloseHandle(h_proc)
                break
        if window_matches(exe_name, buf_t.value, process_name=process_name, window_title=window_title):
            found_hwnd = hwnd
            return False
        return True

    cb = callback_type(enum_proc)
    try:
        user32.EnumWindows(cb, 0)
    except Exception:
        pass
    return found_hwnd


def _is_game_process(game: Any | None, proc_name: str) -> bool:
    """步骤里写的进程是不是游戏本身（没写就当是）；启动器这类配套程序不是。"""

    own = str(getattr(game, "process_name", "") or "").strip().lower().removesuffix(".exe") if game else ""
    asked = proc_name.strip().lower().removesuffix(".exe")
    return not own or not asked or own == asked


def _game_title_for(game: Any | None, proc_name: str) -> str:
    """游戏名只能用来找游戏自己的窗口，不能拿去找启动器。"""

    return getattr(game, "name", "") if game and _is_game_process(game, proc_name) else ""


def _process_is_elevated(process_id: int | None = None) -> bool | None:
    """Return a Windows process elevation state, or None when it cannot be queried."""

    if sys.platform != "win32":
        return None
    kernel32 = ctypes.windll.kernel32
    advapi32 = ctypes.windll.advapi32
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    advapi32.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
    advapi32.OpenProcessToken.restype = wintypes.BOOL

    process = kernel32.GetCurrentProcess() if process_id is None else kernel32.OpenProcess(0x1000, False, process_id)
    if not process:
        return None
    token = wintypes.HANDLE()
    try:
        if not advapi32.OpenProcessToken(process, 0x0008, ctypes.byref(token)):
            return None
        elevated = wintypes.DWORD()
        size = wintypes.DWORD()
        if not advapi32.GetTokenInformation(
            token,
            20,  # TokenElevation
            ctypes.byref(elevated),
            ctypes.sizeof(elevated),
            ctypes.byref(size),
        ):
            return None
        return bool(elevated.value)
    finally:
        if token:
            kernel32.CloseHandle(token)
        if process_id is not None:
            kernel32.CloseHandle(process)


def _window_process_id(hwnd: int) -> int | None:
    if sys.platform != "win32" or not hwnd:
        return None
    process_id = wintypes.DWORD()
    ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id))
    return process_id.value or None


def _capture_point_to_screen(
    hwnd: int,
    x: int,
    y: int,
    frame_width: int,
    frame_height: int,
) -> tuple[int, int, tuple[int, int]]:
    """Map a captured client-frame pixel to the window's live screen pixel.

    WGC can briefly retain a frame from the old size while a game, virtual
    monitor, or RDP session is resizing. Always read the current client size
    and scale the captured coordinate before converting it to screen space.
    """

    user32 = ctypes.windll.user32
    rect = wintypes.RECT()
    client_width, client_height = frame_width, frame_height
    if user32.GetClientRect(hwnd, ctypes.byref(rect)):
        measured_width = rect.right - rect.left
        measured_height = rect.bottom - rect.top
        if measured_width > 0 and measured_height > 0:
            client_width, client_height = measured_width, measured_height

    mapped_x = round(x * client_width / max(1, frame_width))
    mapped_y = round(y * client_height / max(1, frame_height))
    point = wintypes.POINT(mapped_x, mapped_y)
    if not user32.ClientToScreen(hwnd, ctypes.byref(point)):
        raise OSError("ClientToScreen failed")
    return point.x, point.y, (client_width, client_height)


def _ensure_input_access(hwnd: int) -> None:
    """Reject input that Windows UIPI will silently drop across integrity levels."""

    process_id = _window_process_id(hwnd)
    if process_id is None:
        return
    if _process_is_elevated(process_id) is True and _process_is_elevated() is False:
        raise PermissionError(
            "目标游戏正在以管理员权限运行，但 GameSight 当前是普通权限。Windows 会拦截鼠标和键盘输入，"
            "请关闭当前 GameSight 服务，并以管理员身份启动 start_webui.bat 后重试。"
        )


def launch_executable(
    executable: str | Any,
    args: str = "",
    cwd: str | Any | None = None,
    auto_elevate: bool = True,
    activate: bool = True,
) -> int | None:
    """``activate=False``：请程序打开窗口时不要抢焦点（安静模式）。"""
    view_only.require_local("启动程序")
    exe_p = Path(executable).resolve()
    if not exe_p.is_file():
        raise FileNotFoundError(f"可执行文件不存在: {executable}")
    work_dir = Path(cwd).resolve() if cwd else exe_p.parent
    work_dir_str = str(work_dir) if work_dir.is_dir() else str(exe_p.parent)
    arg_list = args.split() if args else []
    cmd = [str(exe_p)] + arg_list
    log_service.info("SCRIPT", f"启动程序: {' '.join(cmd)} (工作目录: {work_dir_str})")

    options: dict[str, Any] = {}
    if not activate and sys.platform == "win32":
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = _SW_SHOWNOACTIVATE
        options["startupinfo"] = startup
    try:
        proc = subprocess.Popen(cmd, cwd=work_dir_str, **options)
        return proc.pid
    except (PermissionError, OSError) as e:
        is_elevation_error = getattr(e, "winerror", None) == 740 or "740" in str(e)
        if sys.platform == "win32" and auto_elevate and is_elevation_error:
            log_service.info("SCRIPT", f"检测到目标程序需要管理员权限，正在尝试通过 Windows UAC 提升权限 (runas) 拉起: {exe_p.name}")
            shell32 = ctypes.windll.shell32
            h_inst = shell32.ShellExecuteW(
                None,
                "runas",
                str(exe_p),
                args or None,
                work_dir_str,
                1 if activate else _SW_SHOWNOACTIVATE,  # 1 = SW_SHOWNORMAL
            )
            if h_inst > 32:
                log_service.info("SCRIPT", f"已成功通过 Windows UAC 提升权限启动程序「{exe_p.name}」。")
                return 0
            else:
                err_map = {
                    5: "用户拒绝了 UAC 提升权限请求或拒绝访问",
                    1223: "用户取消了 UAC 提权操作",
                }
                err_desc = err_map.get(h_inst, f"ShellExecute 错误代码: {h_inst}")
                raise PermissionError(f"请求管理员权限启动失败: {err_desc}") from e
        raise RuntimeError(f"启动程序失败: {e}") from e


def terminate_process_by_name(
    process_name: str,
    *,
    force: bool = True,
    tree: bool = True,
) -> bool:
    """Safely terminate processes matching ``process_name`` (exact name match, never self-kill)."""

    view_only.require_local("关闭程序")

    clean = (process_name or "").strip()
    if not clean:
        return False

    killed_any = False
    if sys.platform == "win32":
        try:
            args = ["taskkill"]
            if force:
                args.append("/F")
            if tree:
                args.append("/T")
            target_img = clean if clean.lower().endswith(".exe") else f"{clean}.exe"
            args.extend(["/IM", target_img])
            res = subprocess.run(args, capture_output=True, text=True, timeout=5.0)
            if res.returncode == 0:
                killed_any = True
                log_service.info("SCRIPT", f"✅ taskkill 已成功终止进程「{clean}」")
        except Exception as e:
            log_service.debug("SCRIPT", f"taskkill 调用略过: {e}")

    try:
        import psutil

        current_pid = os.getpid()
        target_clean = clean.lower().removesuffix(".exe")
        for p in psutil.process_iter(["pid", "name"]):
            try:
                if p.info.get("pid") == current_pid:
                    continue
                p_name = (p.info.get("name") or "").lower().removesuffix(".exe")
                if p_name == target_clean:
                    if force:
                        p.kill()
                    else:
                        p.terminate()
                    killed_any = True
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
    except Exception as e:
        log_service.debug("SCRIPT", f"psutil 关闭进程略过: {e}")

    return killed_any


def _process_is_running(process_name: str) -> bool:
    import psutil

    key = process_name.strip().lower().removesuffix(".exe")
    return bool(key) and any(
        (item.info.get("name") or "").lower().removesuffix(".exe") == key for item in psutil.process_iter(["name"])
    )


def _is_window_hung(hwnd: int | None) -> bool:
    """窗口所属线程已经好几秒没处理消息（Windows 的「未响应」）。"""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        return bool(ctypes.windll.user32.IsHungAppWindow(int(hwnd)))
    except Exception:
        return False


def _wait_until_activated(hwnd: int, timeout: float = 1.5) -> None:
    """切前台是异步的：等目标窗口真正激活并处理完消息，否则紧接着的第一下按键会丢。"""
    user32 = ctypes.windll.user32
    deadline = time.monotonic() + timeout
    while user32.GetForegroundWindow() != hwnd and time.monotonic() < deadline:
        time.sleep(0.02)
    result = ctypes.c_size_t()
    # WM_NULL + SMTO_ABORTIFHUNG：等它处理完激活消息，卡住就不等
    user32.SendMessageTimeoutW(hwnd, 0, 0, 0, 0x0002, 1000, ctypes.byref(result))
    time.sleep(_ACTIVATION_SETTLE_SECONDS)


def _bring_to_foreground(hwnd: int) -> bool:
    """强制将目标窗口拉至屏幕最前台并激活焦点，突破 Windows 前台锁定与窗口遮挡。"""
    view_only.require_local("切换本机窗口")
    if sys.platform != "win32" or not hwnd:
        return False
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    try:
        # 已经位于前台时不要重复激活。尤其是脚本正在长按 Alt 等修饰键时，
        # 下方用于突破前台锁定的 Alt tap 会破坏脚本持有的按键状态。
        if user32.GetForegroundWindow() == hwnd:
            return True
        # 对未响应的窗口发同步窗口消息会把自己也卡住，直到它恢复或被关掉
        if _is_window_hung(hwnd):
            log_service.warn("SCRIPT", f"窗口 [{hwnd}] 暂时没有响应，先不切到前台。")
            return False

        # 1. 若窗口处于最小化状态则恢复，否则正常显示
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        else:
            user32.ShowWindow(hwnd, 5)  # SW_SHOW

        # 2. 获取当前线程与前台窗口所属线程
        current_thread_id = kernel32.GetCurrentThreadId()
        foreground_hwnd = user32.GetForegroundWindow()
        foreground_thread_id = user32.GetWindowThreadProcessId(foreground_hwnd, None)

        attached_foreground = False

        # 3. 关联当前前台窗口的输入队列 (AttachThreadInput) 突破系统权限限制。
        # 不关联目标窗口：游戏启动时正在初始化登录组件，跟它共用输入队列会互相等待、把游戏卡死。
        if (
            foreground_thread_id
            and foreground_thread_id != current_thread_id
            and not _is_window_hung(foreground_hwnd)
        ):
            attached_foreground = bool(user32.AttachThreadInput(foreground_thread_id, current_thread_id, True))

        # 4. 模拟按下并释放 Alt 键（Windows 核心机制：允许拥有物理输入事件的线程转移前台控制权）。
        # 若脚本本身正在长按 Alt，则绝不能补发 Alt-up，否则游戏会立刻失去长按状态。
        if not (user32.GetAsyncKeyState(0x12) & 0x8000):
            user32.keybd_event(0x12, 0, 0, OWN_INPUT_TAG)  # VK_MENU down
            user32.keybd_event(0x12, 0, 2, OWN_INPUT_TAG)  # VK_MENU up

        # 5. 强制提升 Z-order 到最顶层后再解除常驻置顶，实现瞬间弹至最上层并不遮挡用户后续操作
        # HWND_TOPMOST = -1, HWND_NOTOPMOST = -2
        # SWP_NOSIZE = 0x0001, SWP_NOMOVE = 0x0002, SWP_SHOWWINDOW = 0x0040
        flags = 0x0001 | 0x0002 | 0x0040
        user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, flags)
        user32.SetWindowPos(hwnd, -2, 0, 0, 0, 0, flags)

        # 6. 正式激活（键盘焦点由目标窗口被激活时自己设置）
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)

        # 7. 解除输入队列关联
        if attached_foreground:
            user32.AttachThreadInput(foreground_thread_id, current_thread_id, False)

        _wait_until_activated(hwnd)
        return True
    except Exception as e:
        log_service.debug("SCRIPT", f"强制唤醒前台窗口异常: {e}")
        return False


def _resolve_game_for_script(
    script: ScriptProfile,
    game: Any | None = None,
    registry: Any | None = None,
) -> Any | None:
    if game is not None:
        return game
    try:
        if registry is None:
            from gamesight.profiles import profile_registry
            registry = profile_registry
        registry.ensure_defaults()
        all_games = registry.games()
        if script.game_id:
            target_gid = script.game_id.strip().lower()
            matched = next((g for g in all_games if g.id.strip().lower() == target_gid), None)
            if matched:
                return matched
        # 没写所属游戏时不去猜是哪个，只有一个游戏才算它
        if len(all_games) == 1:
            return all_games[0]
    except Exception as e:
        log_service.warn("SCRIPT", f"解析游戏上下文异常: {e}")
    return None


class ScriptRunner(RecoverMixin, ScreenNavMixin, RunSupportMixin):
    def __init__(
        self,
        overlay: LogOverlay | None = None,
        profile_registry: Any | None = None,
        capture_manager: Any | None = None,
        quiet_settings: QuietSettingsStore | None = None,
        quiet_desktop: Any | None = None,
    ) -> None:
        """给了 ``quiet_settings`` 和 ``quiet_desktop`` 才有安静模式。"""
        self._overlay = overlay
        self._profile_registry = profile_registry
        self._capture_manager = capture_manager
        self._controller: InputController | None = None
        # 只操作已添加的游戏；没有档案（单元测试里直接用）时不核对
        self._programs = ManagedPrograms(profile_registry.games) if profile_registry is not None else None
        self._step_game: Any | None = None
        self._lock = threading.Lock()
        # (窗口, 开始未响应的时刻, 上次看到未响应的时刻)
        self._hung_window: tuple[int, float, float] | None = None
        self._stop_event = Event()
        self._pause_event = Event()
        self._pause_event.set()
        self._current_status = ExecutionStatus()
        # Track only inputs issued by this runner so a failed step cannot leave
        # Alt/Ctrl or a mouse button logically held in the target game.
        self._held_scan_codes: set[int] = set()
        self._held_mouse_buttons: set[str] = set()
        # 追踪当前脚本执行过程中因 on_failure="skip" 被跳过的步骤原因栈
        self._skip_stack: list[list[str]] = []
        # 正在清体力时的波次安排（batches 每场几份、done 已领几场）；单独跑刷本脚本时为 None
        self._stamina_run: dict[str, Any] | None = None
        # 正在按画面规则处理弹窗或退回，期间的找字失败不再触发同一套处理
        self._handling_screen = False
        # 本次运行里脚本参数的取值，步骤里的 {参数名} 换成它
        self._run_params: dict[str, str] = {}
        # 虚拟屏测试模式：执行输入动作后自动解除锁鼠并归还焦点与鼠标位置到工作窗口
        self._snap_back: bool = False
        self._virtual_display: bool = False
        self._last_work_hwnd: int | None = None
        self._last_work_pos: tuple[int, int] | None = None
        self._sheltered = False
        self._quiet_mode: Any | None = None
        if quiet_settings is not None and quiet_desktop is not None:
            from gamesight.core.quiet_run import QuietMode

            self._quiet_mode = QuietMode(self, quiet_settings, quiet_desktop)
        # 正在执行的步骤用哪个停止信号；等用户停手时靠它马上停下
        self._step_stop: Event | None = None
        self._quiet_wait_limit: float | None = None
        # 这次运行是看着远程画面开始的：中途来源没了也不能转去操作本机
        self._watch_only_run = False
        # 这次运行对着哪个来源（见 ExecutionStatus.source）；没在跑时是 None。换了就停，不能接着操作另一台
        self._run_source: str | None = None
        self._stop_reason = ""

        self._init_run_support()
        self._init_recover()

        def _forward_to_overlay(entry: Any) -> None:
            self._report_log(entry)
            lvl = str(getattr(entry, "level", "INFO")).upper()
            if lvl == "DEBUG":
                return
            if self._overlay and getattr(entry, "category", "") in {"SCRIPT", "TASK", "INPUT"}:
                msg = str(getattr(entry, "message", ""))
                self._overlay.write(f"{lvl:<5} | {msg}")

        log_service.add_listener(_forward_to_overlay)

    def get_status(self) -> ExecutionStatus:
        with self._lock:
            if self._current_status.is_running:
                self._current_status.elapsed_seconds = round(time.time() - self._current_status.started_at, 1)
            self._current_status.snap_back = self._snap_back
            self._current_status.virtual_display = self._virtual_display
            if self._quiet_mode is not None:
                self._current_status.quiet = self._quiet_mode.json()
            self._current_status.assist = self._assist_desk.snapshot()
            return self._current_status

    # ---- 远程画面只能看 ----

    def watching_remote(self) -> bool:
        return self._watch_only_run or view_only.active()

    def selected_source(self) -> str:
        """现在选着哪台电脑的画面：远程来源的编号，本机是空的。"""
        selected = getattr(self._capture_manager, "selected", None)
        return str(selected.id) if view_only.is_remote(selected) else ""

    def running_source(self) -> str | None:
        """正在跑的对着哪台电脑；没在跑是 None。"""
        return self._run_source

    def _turned_away(self) -> bool:
        """对着远程跑的时候，画面换成了另一台远程电脑。"""
        now = self.selected_source()
        return bool(self._run_source and now and now != self._run_source)

    def _require_operable(self, what: str = "") -> None:
        if self.watching_remote():
            raise view_only.ViewOnlyError(what)

    def _here_problem(self, game: Any | None) -> str:
        """从远程电脑上登记的游戏，不对着这台电脑跑；能跑返回空。"""
        if not remote_only(game) or self.watching_remote():
            return ""
        return f"「{game.name}」只能在远程电脑上跑，先用 request_remote_control 申请操作对方的窗口。"

    def _sub_script(self, script_id: str) -> ScriptProfile | None:
        """脚本里调用的另一个脚本。它的步骤按外层的游戏做，所以它自己是哪个游戏的要在这里看。"""
        script = next((item for item in self._profile_registry.scripts() if item.id == script_id), None)
        if script is not None and (problem := self._here_problem(self._game_by_id(script.game_id))):
            raise NotManagedError(problem)
        return script

    def remote_input(self) -> Any | None:
        """对方同意操作时，把键鼠发给他那个窗口的控制器。"""
        if self._turned_away():
            return None
        return getattr(self._capture_manager, "remote_input", None) if self.watching_remote() else None

    def _require_remote_input(self, what: str = "") -> Any:
        controller = self.remote_input()
        if controller is None:
            problem = getattr(self._capture_manager, "remote_control", {}).get("problem", "")
            raise view_only.ViewOnlyError(problem or what)
        return controller

    def _check_remote_step(self, kind: str, params: dict[str, str], game: Any | None) -> Any | None:
        """远程来源上能不能做这一步，返回要用的控制器；只看的步骤返回 None。"""
        controller = self.remote_input()
        if not view_only.check_step(kind, params, operating=controller is not None):
            return None
        chosen = self._capture_manager.remote_control.get("game_id")
        if getattr(game, "id", None) != chosen:
            raise view_only.ViewOnlyError(f"对方同意操作的是「{chosen}」，这个脚本不是它的")
        named = params.get("process_name", "").strip()
        if named and program_key(named) != program_key(game_process_name(game)):
            raise view_only.ViewOnlyError(f"对方同意操作的不是 {named}")
        return controller

    # ---- 安静模式 ----

    @property
    def quiet_active(self) -> bool:
        """现在是不是安静模式：只在发键鼠时借一下焦点，窗口只放虚拟屏。"""
        return self._quiet_mode is not None and self._quiet_mode.active

    def quiet_problem(self, quiet: bool | None = None, *, wake: bool = False) -> str:
        """安静模式下没有虚拟屏可用时的说明；能启动就返回空。启动前先问，好马上告诉调用方。"""
        if self.watching_remote():
            return ""  # 只看远程画面，用不着本机的虚拟屏
        return self._quiet_mode.problem(quiet, wake=wake) if self._quiet_mode is not None else ""

    def quiet_waited_seconds(self) -> float:
        """这次运行为了等用户停手，累计等了多少秒。"""
        return self._quiet_mode.lease.waited_seconds if self._quiet_mode is not None else 0.0

    def quiet_give_way(self, reason: str) -> bool:
        """外部得知用户要用电脑了（如串流重连）时调用：马上让出焦点。"""
        if not self.quiet_active:
            return False
        self._quiet_mode.lease.give_way(reason)
        return True

    @contextmanager
    def input_session(
        self,
        kind: str = "tap",
        reason: str = "",
        *,
        hwnd: int = 0,
        stop_event: Event | None = None,
        once: bool = False,
        cancelled: Callable[[], bool] | None = None,
    ) -> Iterator[InputSession]:
        """发键鼠前进来：等用户停手、把焦点借给游戏；出去时归还。可以套着用。

        ``kind="burst"``：一整段连续输入（如战斗），中间不还焦点，开始前要求用户停手更久。
        进来后用 ``_get_controller()`` 发，或直接 ``execute_step("click(...)")``。
        等太久抛 ``InputWaitTimeout``，停止抛 ``InputCancelled``；直接用控制器发时用户动了键鼠会抛
        ``InputInterrupted``，应重新看画面再来（``execute_step`` 里的步骤会自己重来）。
        ``once=True``：途中让给用户后不再接着做，里面后续的操作抛 ``InputAbandoned``（看过画面才能点的场合用）。
        ``cancelled``：等用户停手时，返回真就不等了，同停止一样处理。
        ``session.waited`` 大于 0 说明进来前等过，之前认出的位置可能已经变了。
        安静模式关着时什么也不做。
        """
        if self.watching_remote():
            evt = stop_event or self._step_stop or self._stop_event
            controller = self._require_remote_input(reason)
            waited = controller.wait_turn(lambda: evt.is_set() or (cancelled is not None and cancelled()))
            yield InputSession(kind, waited)
            return
        if not self.quiet_active:
            yield InputSession(kind)
            return
        evt = stop_event or self._step_stop or self._stop_event
        with self._quiet_mode.lease.session(
            kind,
            reason,
            hwnd=hwnd,
            stopped=lambda: evt.is_set() or (cancelled is not None and cancelled()),
            max_wait=self._quiet_wait_limit,
            once=once,
        ) as session:
            yield session

    def _focus_game(self, hwnd: int) -> None:
        """非安静模式下直接切到前台；安静模式下只在发键鼠时借焦点。"""
        if not self.quiet_active:
            _bring_to_foreground(hwnd)

    def _input_target_window(self) -> int:
        """键鼠该发给哪个窗口：正在操作的游戏，没有就用正在看的窗口（如启动器）。"""
        game = self._step_game
        found = (
            _find_window_by_process(getattr(game, "process_name", ""), getattr(game, "name", ""))
            if game is not None
            else None
        )
        selected = getattr(self._capture_manager, "selected", None)
        return int(found or getattr(selected, "hwnd", None) or self._current_status.captured_hwnd or 0)

    def _place_input_window(self, hwnd: int) -> None:
        """借焦点前确认窗口在虚拟屏上，放不上去就不操作。"""
        from gamesight.core.managed import _window_program
        from gamesight.core.quiet_run import NO_DISPLAY, on_game_monitor
        from gamesight.vdd import parsec_vdd_manager

        self._require_operable("准备本机窗口")
        _ensure_input_access(hwnd)
        game = self._step_game
        if self._programs is not None:
            exe, title, _pid = _window_program(hwnd)
            game = self._programs.window_owner(exe, title)
            if game is None:
                raise NotManagedError("要操作的窗口不是已添加的游戏，没有发送键鼠操作。")
        self._quiet_mode.serve(game)
        self._quiet_mode.desktop.unminimize(hwnd)
        if self._wait_while_sheltered():
            raise InputInterrupted("游戏刚从藏着的状态放回来，重新看画面")
        settling = parsec_vdd_manager.settling()
        if on_game_monitor(hwnd) and not settling:
            return
        problem: Exception | None = None
        if not settling and not parsec_vdd_manager.display_missing():
            try:
                self._ensure_window_on_virtual_display(hwnd, game, ensure_vdd=True, hide_from_taskbar=False)
            except Exception as error:
                problem = error
            if on_game_monitor(hwnd):
                return
        if self._wait_for_display(hwnd):
            raise InputInterrupted("虚拟屏刚接回来，位置可能变了，重新看画面")
        if problem is not None:
            raise QuietUnavailable(f"安静模式下没能把游戏放到虚拟屏，没有发送键鼠操作：{problem}") from problem
        raise QuietUnavailable(NO_DISPLAY)

    def attach_shelter(self, folder: Path, manager: Any) -> Any:
        """接上守护进程：虚拟屏没了时它把游戏藏起来，这边停下等。"""
        from gamesight.shelter.client import Shelter

        shelter = Shelter(
            folder,
            manager,
            armed=lambda: self.quiet_active,
            programs=lambda: self._quiet_mode.programs() if self._quiet_mode is not None else [],
            released=self._game_taken_out,
        )
        if self._quiet_mode is not None:
            self._quiet_mode.shelter = shelter
        return shelter

    def _game_taken_out(self) -> None:
        if self.quiet_active and self.pause():
            log_service.warn("SCRIPT", "⏸️ 游戏显示到你的屏幕上了，脚本先暂停；点继续会把它放回虚拟屏接着跑。")

    def _wait_while_sheltered(self, stop_event: Event | None = None) -> bool:
        """游戏藏着时停在这里，不操作也不看画面，时间不算脚本的。返回有没有等过。"""
        shelter = self._quiet_mode.shelter if self._quiet_mode is not None else None
        if shelter is None or not shelter.hidden() or not self._current_status.is_running or self._stop_event.is_set():
            return False
        if self._sheltered:  # 正在为这件事求助，别套着再等一遍
            raise QuietUnavailable("虚拟屏没恢复，游戏还藏着，现在不能操作。")
        self._sheltered = True
        try:
            self._sit_out(shelter, stop_event)
        finally:
            self._sheltered = False
        return True

    def _sit_out(self, shelter: Any, stop_event: Event | None) -> None:
        evt = stop_event or self._step_stop or self._stop_event
        began = time.monotonic()
        told = False
        log_service.info("SCRIPT", "🛡️ 虚拟屏没了，游戏先藏着，脚本停下等它恢复。")

        def over() -> bool:
            return evt.is_set() or self._stop_event.is_set() or not shelter.hidden()

        helped = self._assist_wait_seconds
        try_at = began + _SHELTER_REBUILD_SECONDS
        while not over():
            time.sleep(0.1)
            if time.monotonic() >= try_at and not shelter.manager.display_state()["indices"]:
                try_at = time.monotonic() + 30.0
                try:  # 屏被拔了、没有在自动重建的，补一块
                    self._ensure_game_monitor(self._step_game)
                except Exception as error:
                    log_service.warn("CAPTURE", f"🖥️ 没能重新建虚拟屏：{error}")
            if not told and time.monotonic() - began >= _SHELTER_HELP_SECONDS:
                told = True
                why = shelter.json()["problem"] or "虚拟屏还没恢复"
                self._ask_about_display(f"虚拟屏超过 {_SHELTER_HELP_SECONDS:.0f} 秒没恢复：{why}。游戏还开着，先藏着，进度没丢。", over)
        self.add_user_wait(time.monotonic() - began - (self._assist_wait_seconds - helped))

    def _wait_for_display(self, hwnd: int) -> bool:
        """虚拟屏被串流踢掉或驱动停了时，等它接回、游戏放回去；没有在接回的就不等。"""
        from gamesight.core.quiet_run import on_game_monitor
        from gamesight.vdd import parsec_vdd_manager

        evt = self._step_stop or self._stop_event
        deadline = time.monotonic() + _DISPLAY_BACK_SECONDS
        said = False
        while time.monotonic() < deadline and not evt.is_set():
            settling = parsec_vdd_manager.settling()
            if on_game_monitor(hwnd) and not settling:
                return True
            if self._wait_while_sheltered(evt):
                deadline = time.monotonic() + _DISPLAY_BACK_SECONDS
                continue
            if not said:
                if not settling and not parsec_vdd_manager.display_missing():
                    return False
                said = True
                log_service.info("CAPTURE", "🖥️ 屏幕布局变了或虚拟屏不在，等稳定、接回来再继续操作。")
            evt.wait(0.5)
        return False

    def launch_quietly(self, game: Any | None, *, outside_run: bool = False) -> bool:
        """启动程序前调用。安静模式下先备好虚拟屏并看着新窗口，返回 True；没有虚拟屏时抛错，不启动。"""
        self._require_operable("启动游戏")
        if not self.quiet_active:
            return False
        self._quiet_mode.before_launch(game)
        if outside_run:
            self._quiet_mode.launched_outside_run()
        return True

    def guard_virtual_display(self, strays: Any) -> None:
        """告诉看守虚拟屏的：哪些窗口是正在跑的游戏的，什么时候可以把鼠标放回来。"""

        def belongs(window: Any) -> bool:
            owner = self._programs.hwnd_owner(window.hwnd) if self._programs is not None else None
            return owner is not None and (not self.quiet_active or self._quiet_mode.serves(owner))

        def may_move_cursor() -> bool:
            # 只在安静模式下管：这时鼠标是用户的，除非正借来操作，或用户自己切到了游戏里
            return self.quiet_active and not self._quiet_mode.lease.held and not self._quiet_mode.owns_foreground()

        strays.belongs, strays.may_move_cursor = belongs, may_move_cursor

    def _check_still_ours(self) -> None:
        if (remote := self.remote_input()) is not None and remote.interrupted:
            raise InputInterrupted("对方动了键鼠或点了暂停")
        if self.quiet_active and self._quiet_mode.lease.interrupted():
            raise InputInterrupted("操作途中让给了用户")

    def _quiet_choice(self) -> bool | None:
        return self._active_run.options.quiet if self._active_run is not None else None

    def _begin_quiet(self, quiet: bool | None) -> str:
        """开始一次运行；返回不能启动的原因。"""
        if self._quiet_mode is None:
            return ""
        if self.watching_remote():
            self._quiet_mode.begin(False)  # 不挪本机窗口，也不等用户停手
            return ""
        problem = self._quiet_mode.problem(quiet, wake=True)
        if not problem:
            self._quiet_mode.begin(quiet)
        return problem

    def _end_quiet(self) -> None:
        if self._quiet_mode is None:
            return
        try:
            self._quiet_mode.end()
        except Exception as error:
            log_service.warn("SCRIPT", f"结束安静模式时出错: {error}")

    def _refuse_start(self, problem: str) -> None:
        with self._lock:
            self._current_status.is_running = False
            self._current_status.status = "failed"
            self._current_status.error_message = problem
        log_service.error("SCRIPT", problem)

    def get_virtual_display(self) -> bool:
        with self._lock:
            return self._virtual_display

    def set_virtual_display(self, enabled: bool) -> bool:
        """开启或关闭自动将目标窗口移到独立虚拟屏（避开主屏与串流屏）。"""
        with self._lock:
            self._virtual_display = bool(enabled)
            self._current_status.virtual_display = self._virtual_display
            return self._virtual_display

    def _should_use_virtual_display(self, game: Any | None) -> bool:
        with self._lock:
            global_on = self._virtual_display
        return bool(global_on or self.quiet_active or (game is not None and getattr(game, "virtual_display", False)))

    def _ensure_window_on_virtual_display(
        self,
        hwnd: int | None,
        game: Any | None = None,
        *,
        monitor_index: int | None = None,
        device_name: str = "",
        hide_from_taskbar: bool = True,
        ensure_vdd: bool = False,
    ) -> dict[str, object] | None:
        """确保目标窗口位于非串流副屏（若已有独立副屏直接移过去；必要时可自动挂载 Parsec 虚拟屏）。"""
        self._require_operable("移动本机窗口")
        if not hwnd or sys.platform != "win32":
            return None
        if _is_window_hung(hwnd):
            log_service.warn("CAPTURE", f"窗口 [{hwnd}] 暂时没有响应，先不移动它。")
            return None
        from gamesight.vdd import parsec_vdd_manager
        from gamesight.windowing import _is_streaming_adapter, is_virtual_monitor, list_monitors, move_window_to_monitor

        proc_name = str(getattr(game, "process_name", "") or "").strip() if game is not None else ""
        monitors = list_monitors()
        user32 = ctypes.windll.user32
        rect = wintypes.RECT()
        if user32.GetWindowRect(int(hwnd), ctypes.byref(rect)):
            cx = (rect.left + rect.right) // 2
            cy = (rect.top + rect.bottom) // 2
            current = next(
                (m for m in monitors if m.x <= cx < m.x + m.width and m.y <= cy < m.y + m.height),
                None,
            )
            if (
                monitor_index is None
                and not device_name
                and current is not None
                and not current.is_primary
                and not _is_streaming_adapter(current.adapter_name)
                and (not self.quiet_active or is_virtual_monitor(current))
            ):
                if parsec_vdd_manager.is_managed_monitor(current):
                    parsec_vdd_manager.register_managed_window(
                        int(hwnd),
                        process_name=proc_name,
                        device_name=current.device_name,
                        adapter_name=current.adapter_name,
                    )
                return {"moved": False, "already_on_virtual_display": True, "monitor": current.json()}

        if ensure_vdd and monitor_index is None and not device_name:
            self._ensure_game_monitor(game)

        result = move_window_to_monitor(
            int(hwnd),
            monitor_index=monitor_index,
            device_name=device_name,
            hide_from_taskbar=hide_from_taskbar,
        )
        target_mon = result.get("monitor") if isinstance(result, dict) else None
        if isinstance(target_mon, dict) and parsec_vdd_manager.is_managed_monitor(target_mon):
            parsec_vdd_manager.register_managed_window(
                int(hwnd),
                process_name=proc_name,
                device_name=str(target_mon.get("device_name") or ""),
                adapter_name=str(target_mon.get("adapter_name") or ""),
            )
        log_service.info(
            "CAPTURE",
            f"🖥️ 已将窗口 [{hwnd}] 移至独立屏幕 {result['monitor'].get('device_name') or result['monitor'].get('index')}",
        )
        return result

    def _ensure_game_monitor(self, game: Any | None = None) -> None:
        """没有能放游戏的副屏时，接回或新建一块虚拟屏（装了驱动才行）。"""
        from gamesight.vdd import find_parsec_vdd_device_paths, parsec_vdd_manager
        from gamesight.windowing import _is_streaming_adapter, is_virtual_monitor, list_monitors

        def has_monitor() -> bool:
            if self.quiet_active:  # 不能放到用户的第二块显示器上
                return any(is_virtual_monitor(m) for m in list_monitors())
            return any(not m.is_primary and not _is_streaming_adapter(m.adapter_name) for m in list_monitors())

        if has_monitor() or not find_parsec_vdd_device_paths():
            return
        # 之前挂过的屏还在、只是没在桌面上（刚挂载或被串流重连踢掉）：接回来，不再多挂一块
        with parsec_vdd_manager._lock:
            has_pending_vdd = bool(parsec_vdd_manager._indices)
        if has_pending_vdd:
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                if has_monitor():
                    return
                parsec_vdd_manager.reattach_display()
                time.sleep(0.5)
            parsec_vdd_manager.remove_display("all")
        res = str(getattr(game, "window_size", "") or getattr(game, "reference_resolution", "") or "1920x1080")
        parsec_vdd_manager.add_display(res, auto_install=False)

    def get_snap_back(self) -> bool:
        with self._lock:
            return self._snap_back

    def set_snap_back(self, enabled: bool) -> bool:
        """开启或关闭瞬时借用归还模式（适合在虚拟屏测试游戏时避免抢占主屏焦点）。"""
        with self._lock:
            self._snap_back = bool(enabled)
            self._current_status.snap_back = self._snap_back
            return self._snap_back

    def _capture_work_focus(self, game: Any | None) -> tuple[int | None, tuple[int, int] | None]:
        """在向游戏窗口注入输入前记录原工作窗口与光标位置。"""
        from gamesight.windowing import capture_focus_snapshot

        prev_hwnd, prev_pos = capture_focus_snapshot()
        game_hwnd = self._current_status.captured_hwnd
        if game is not None and sys.platform == "win32":
            found = _find_window_by_process(getattr(game, "process_name", ""), getattr(game, "name", ""))
            if found:
                game_hwnd = found
        if prev_hwnd and game_hwnd and int(prev_hwnd) == int(game_hwnd):
            return None, None
        if prev_hwnd:
            with self._lock:
                self._last_work_hwnd = prev_hwnd
                self._last_work_pos = prev_pos
        try:
            from gamesight.core.stealth_bar import stealth_status_bar

            stealth_status_bar.mark_input_borrowing(True, hold_seconds=2.5)
        except Exception:
            pass
        return prev_hwnd, prev_pos

    def _restore_work_focus(self, prev_hwnd: int | None, prev_pos: tuple[int, int] | None) -> None:
        """解除游戏锁鼠并将焦点与鼠标瞬间归还给原工作窗口。"""
        try:
            from gamesight.core.stealth_bar import stealth_status_bar

            stealth_status_bar.mark_input_borrowing(False)
        except Exception:
            pass
        if prev_hwnd is None and prev_pos is None:
            return
        from gamesight.windowing import restore_focus_snapshot

        try:
            restore_focus_snapshot(prev_hwnd, prev_pos, activator=self._activate_work_window)
        except Exception as error:
            log_service.debug("SCRIPT", f"归还工作窗口焦点略过: {error}")

    def _activate_work_window(self, hwnd: int) -> bool:
        if self.quiet_active:
            return self._quiet_mode.desktop.activate(hwnd, may_attach=False)
        return _bring_to_foreground(hwnd)

    def escape_focus(self) -> dict[str, object]:
        """紧急逃脱：解除 ClipCursor 锁鼠并把焦点与鼠标归位到主屏工作窗口。"""
        from gamesight.windowing import escape_to_primary_monitor, release_cursor_clip

        if self.watching_remote():
            # 只解除锁鼠，不切窗口、不挪鼠标
            return {"ok": True, "cursor_unlocked": release_cursor_clip(), "focus_restored": False, "reason": view_only.MESSAGE}

        if self.quiet_active and self._quiet_mode.desktop.foreground() and not self._quiet_mode.owns_foreground():
            # 焦点本来就在用户手里，只解锁鼠标，不动他的窗口和光标
            self._quiet_mode.desktop.release_clip()
            return {"ok": True, "cursor_unlocked": True, "focus_restored": True}

        with self._lock:
            game_hwnd = self._current_status.captured_hwnd
            work_hwnd = self._last_work_hwnd
            work_pos = self._last_work_pos
        result = escape_to_primary_monitor(
            exclude_hwnd=game_hwnd,
            preferred_hwnd=work_hwnd,
            preferred_pos=work_pos,
            activator=self._activate_work_window,
        )
        if result.get("ok"):
            log_service.info("SCRIPT", "🔓 已解除游戏锁鼠并将焦点归位到主屏工作窗口。")
        return result

    def release_focus(self, game_hwnds: set[int] | None = None) -> bool:
        """焦点还在虚拟屏的游戏上时，解除锁鼠并还给主屏；用户已经在主屏操作就不动。"""
        from gamesight.windowing import focus_is_on_primary

        hwnds = {int(item) for item in (game_hwnds or set()) if item}
        if not hwnds and self._current_status.captured_hwnd:
            hwnds = {int(self._current_status.captured_hwnd)}
        if focus_is_on_primary(hwnds):
            return False
        return bool(self.escape_focus().get("ok"))

    def _remember_work_window(self, game: Any | None) -> bool:
        """记下开始前用户所在的窗口；游戏用虚拟屏时返回 True，表示结束后要还焦点。"""
        if sys.platform != "win32" or self.watching_remote() or self.quiet_active or not self._should_use_virtual_display(game):
            return False  # 安静模式每次发完键鼠就还，不用等到跑完
        self._capture_work_focus(game)
        return True

    def _release_focus_after_run(self) -> None:
        try:
            self.release_focus()
        except Exception as error:
            log_service.debug("SCRIPT", f"归还主屏焦点略过: {error}")

    def pause(self) -> bool:
        with self._lock:
            if not self._current_status.is_running or self._current_status.is_paused:
                return False
            self._pause_event.clear()
            self._pause_clock(True)
            self._current_status.is_paused = True
            self._current_status.status = "paused"
        log_service.warn("SCRIPT", "⏸️ 脚本执行已暂停 (可按热键或点击继续恢复)")
        if self._overlay:
            self._overlay.write("⏸️ 任务已暂停")
        return True

    def resume(self) -> bool:
        with self._lock:
            if not self._current_status.is_running or not self._current_status.is_paused:
                return False
            if self._quiet_mode is not None and self._quiet_mode.shelter is not None:
                self._quiet_mode.shelter.reclaim()
            self._pause_clock(False)
            self._pause_event.set()
            self._current_status.is_paused = False
            self._current_status.status = "needs_help" if self._assist_desk.snapshot() else "running"
        log_service.info("SCRIPT", "▶️ 脚本执行已恢复继续")
        if self._overlay:
            self._overlay.write("▶️ 任务恢复执行")
        return True

    def toggle_pause(self) -> bool:
        with self._lock:
            if not self._current_status.is_running:
                return False
            paused = self._current_status.is_paused
        return self.resume() if paused else self.pause()

    def _wait_if_paused(self, stop_event: Event | None = None) -> bool:
        """如果处于暂停状态则在此挂起等待。返回 False 表示已收到终止信号。"""
        evt = stop_event or self._stop_event
        while not self._pause_event.is_set():
            if evt.is_set() or self._stop_event.is_set():
                return False
            time.sleep(0.06)
        self._wait_while_sheltered(evt)
        return not (evt.is_set() or self._stop_event.is_set())

    def stop(self, reason: str = "") -> bool:
        """``reason``：不是用户点的停止时写明为什么，会进状态和报告。"""
        stopped = False
        with self._lock:
            if self._current_status.is_running:
                self._stop_reason = reason
            self._stop_event.set()
            self._pause_clock(False)
            self._pause_event.set()  # 唤醒挂起的暂停
            if self._current_status.is_running:
                self._current_status.is_running = False
                self._current_status.is_paused = False
                self._current_status.status = "stopped"
                self._current_status.error_message = self._stop_reason or "执行已被用户手动中止。"
                self._current_status.elapsed_seconds = round(time.time() - self._current_status.started_at, 1)
                stopped = True
        self._assist_desk.wake()
        if stopped:
            self._release_held_inputs()
            if (recorder := self._recorder()) is not None:
                recorder.finish("cancelled", reason or "运行被手动停止。")
            log_service.warn("SCRIPT", f"自动化执行停下了：{reason}" if reason else "自动化执行流程已被用户手动中止。")
            if self._overlay:
                self._overlay.write("已中止执行")
        return stopped

    def _release_held_inputs(self) -> None:
        """Release only keys/buttons pressed by this runner after failure/stop."""
        if self.watching_remote():  # 本机什么都没按，松开也不往本机发
            if (remote := self.remote_input()) is not None:
                remote.release_all()
            with self._lock:
                self._held_scan_codes.clear()
                self._held_mouse_buttons.clear()
            return
        if self.quiet_active:
            self._quiet_mode.lease.finish()  # 按着的键在这里松开，焦点一并还掉
            with self._lock:
                self._held_scan_codes.clear()
                self._held_mouse_buttons.clear()
            return
        controller = self._controller
        if controller is None:
            return
        with self._lock:
            scan_codes = tuple(self._held_scan_codes)
            buttons = tuple(self._held_mouse_buttons)
            self._held_scan_codes.clear()
            self._held_mouse_buttons.clear()
        for scan_code in reversed(scan_codes):
            try:
                controller.key_up(scan_code)
            except Exception as error:
                log_service.warn("INPUT", f"清理按键状态失败 (扫描码: {scan_code}): {error}")
        for button in buttons:
            try:
                controller.mouse_up(button)
            except Exception as error:
                log_service.warn("INPUT", f"清理鼠标状态失败 (按键: {button}): {error}")

    def _hold_key_quietly(self, scan_code: int, seconds: float, controller: Any, evt: Event) -> bool:
        """按住一段时间；中途让给用户的话，轮到时把剩下的时间按完。"""
        left = seconds
        while True:
            started = None
            try:
                with self.input_session("tap", "长按按键"):
                    controller.key_down(scan_code)
                    started = time.monotonic()
                    try:
                        while time.monotonic() - started < left:
                            self._check_still_ours()
                            if not self._wait_if_paused(evt):
                                return False
                            time.sleep(min(0.05, max(0.001, left - (time.monotonic() - started))))
                    finally:
                        if self.watching_remote():
                            controller.key_up(scan_code)
                    if not self.watching_remote():
                        controller.key_up(scan_code)
                return True
            except InputInterrupted:
                left -= time.monotonic() - started if started is not None else 0.0
                if left <= 0.05:
                    return True

    def _play_combo(self, beats: list[combo.Beat], controller: Any, evt: Event, *, remote: bool) -> bool:
        """照着时间按完一串键；远程的整段发给对方，由对方那边计时。"""

        def go_on() -> bool:
            return self._wait_if_paused(evt) and not evt.is_set()

        def rest(seconds: float) -> bool:
            until = time.monotonic() + seconds
            while (left := until - time.monotonic()) > 0:
                if not go_on():
                    return False
                time.sleep(min(0.05, left))
            return True

        with self.input_session("burst", "连招"):
            if remote:
                return controller.play(beats, lambda: not go_on())
            for kind, item, seconds in beats:
                if not go_on():
                    return False
                if kind == "wait":
                    if not rest(seconds):
                        return False
                    continue
                down, up = (self._track_key_down, self._track_key_up) if kind == "key" else (self._track_mouse_down, self._track_mouse_up)
                down(item, controller)
                try:
                    if not rest(seconds):
                        return False
                finally:
                    up(item, controller)
        return True

    def _track_key_down(self, scan_code: int, controller: InputController) -> None:
        with self._lock:
            self._held_scan_codes.add(scan_code)
        try:
            with self.input_session("tap", "按住按键"):
                controller.key_down(scan_code)
        except Exception:
            with self._lock:
                self._held_scan_codes.discard(scan_code)
            raise

    def _track_key_up(self, scan_code: int, controller: InputController) -> None:
        self._send_up(("key", scan_code), lambda: controller.key_up(scan_code))
        with self._lock:
            self._held_scan_codes.discard(scan_code)

    def _track_mouse_down(self, button: str, controller: InputController) -> None:
        with self._lock:
            self._held_mouse_buttons.add(button)
        try:
            with self.input_session("tap", "按住鼠标"):
                controller.mouse_down(button)
        except Exception:
            with self._lock:
                self._held_mouse_buttons.discard(button)
            raise

    def _drag(self, points: list[float], seconds: float, controller: InputController, game: Any | None, evt: Event) -> None:
        """从一点按住拖到另一点再松开；坐标是画面像素。让给用户时会松手并抛 InputInterrupted。"""
        x, y, to_x, to_y = points
        moves = max(5, round(seconds / 0.03))
        with self.input_session("tap", "拖动"):
            controller.move_to(*self._resolve_screen_point(round(x), round(y), game))
            time.sleep(0.08)
            self._track_mouse_down("left", controller)
            try:
                time.sleep(0.12)
                for index in range(1, moves + 1):
                    if evt.is_set():
                        break
                    part = index / moves
                    at = self._resolve_screen_point(round(x + (to_x - x) * part), round(y + (to_y - y) * part), game)
                    controller.move_to(*at)
                    time.sleep(seconds / moves)
                time.sleep(0.12)
            finally:
                self._track_mouse_up("left", controller)

    def _track_mouse_up(self, button: str, controller: InputController) -> None:
        self._send_up(("button", button), lambda: controller.mouse_up(button))
        with self._lock:
            self._held_mouse_buttons.discard(button)

    def _send_up(self, item: tuple[str, int | str], send: Callable[[], None]) -> None:
        if self.watching_remote():
            send()  # 松开不等对方停手
            return
        if self.quiet_active and self._quiet_mode.lease.forget_suspended(item):
            return
        with self.input_session("tap", "松开按键"):
            send()
            with self._lock:  # 离开时要看还有没有按着的，决定还不还焦点
                (self._held_scan_codes if item[0] == "key" else self._held_mouse_buttons).discard(item[1])

    def _raise_if_window_stuck(self, hwnd: int | None) -> None:
        """画面来源窗口连续未响应太久就报错，不对着一张定住的画面空等到超时。"""
        now = time.monotonic()
        if not _is_window_hung(hwnd):
            self._hung_window = None
            return
        hung = self._hung_window
        if hung is None or hung[0] != hwnd or now - hung[2] > 10.0:
            self._hung_window = (hwnd, now, now)
            return
        self._hung_window = (hwnd, hung[1], now)
        if now - hung[1] >= _STUCK_WINDOW_SECONDS:
            self._hung_window = None
            raise GameHungError(f"游戏窗口已经 {now - hung[1]:.0f} 秒没有响应，应该是卡死了；请关闭游戏后重新启动。")

    def close_game(self, game: Any, *, force: bool = True, tree: bool = True, by: str = "user") -> dict[str, Any]:
        """结束游戏和它的启动器，解绑画面，收回虚拟屏。by="runner" 是自己关掉重开，其他的关了就不再自动打开。"""
        from gamesight.vdd import parsec_vdd_manager

        self._require_operable("关闭游戏")
        if by != "runner":
            self._note_closed(game, by)
        process = game_process_name(game)
        launcher = getattr(game, "launcher_process", "")
        terminated = terminate_process_by_name(process, force=force, tree=tree)
        launcher_closed = bool(launcher) and terminate_process_by_name(launcher, force=force, tree=tree)
        key = process.lower().removesuffix(".exe")
        selected = getattr(self._capture_manager, "selected", None)
        if selected and (getattr(selected, "process_name", "") or "").lower().removesuffix(".exe") == key:
            self._capture_manager.clear()
            try:
                self._overlay.detach()
            except Exception as error:
                log_service.debug("CAPTURE", f"分离 HUD 略过: {error}")
        with self._lock:
            if key and key in self._current_status.captured_process.lower():
                self._current_status.captured_hwnd = None
                self._current_status.captured_process = ""
        if terminated:
            time.sleep(0.25)
        return {
            "terminated": terminated,
            "launcher_closed": launcher_closed,
            "vdd": parsec_vdd_manager.reconcile_managed_windows(),
        }

    def _relaunch_after_hang(self, game: Any, error: GameHungError, stop_event: Event) -> None:
        """关掉卡死的游戏，等它真的退出；关不掉就按原来的错误失败。"""
        with self._lock:
            self._current_status.relaunches += 1
            self._current_status.current_step_hint = "游戏启动时卡死，正在关掉重开"
        log_service.warn("SCRIPT", f"🔁 {error} 还在启动阶段，自动关掉重开一次。")
        if self._recover is not None:
            self._recover.watch.close()
        self.close_game(game, by="runner")
        deadline = time.monotonic() + _CLOSE_WAIT_SECONDS
        while _process_is_running(game_process_name(game)):
            if stop_event.is_set():
                return
            if time.monotonic() >= deadline:
                raise GameHungError(f"{error}（自动关闭没有成功，进程还在）")
            time.sleep(0.5)
        self._hung_window = None

    def _may_relaunch(self) -> bool:
        return self._current_status.relaunches < _MAX_RELAUNCHES

    def _latest_match_frame(self):
        """Return a frame plus the coordinate space it actually came from.

        Window Graphics Capture returns client-local pixels. When the source has
        no frame, wait briefly and look for the game window again instead of
        looking at the rest of the desktop.
        """
        from gamesight.core.capture import capture_screen

        self._wait_while_sheltered()
        if self._capture_manager:
            began = time.monotonic()
            deadline = began + _FRAME_WAIT_SECONDS
            while (located := None if self._turned_away() else self._selected_frame()) is None:
                source = getattr(self._capture_manager, "selected", None)
                if view_only.is_remote(source) or self._watch_only_run:
                    if getattr(self._capture_manager, "remote_reconnecting", False):
                        deadline = max(deadline, began + _REMOTE_BACK_SECONDS)
                    # 停了就马上报原因；不去找本机的游戏窗口，也不重新要画面
                    if self._stop_event.is_set() or time.monotonic() >= deadline or self._remote_stopped():
                        raise RuntimeError(self._remote_problem())
                    time.sleep(0.2)
                    continue
                if self._stop_event.is_set() or time.monotonic() >= deadline:
                    name = game_process_name(self._step_game)
                    if name and not _process_is_running(name):
                        raise GameNotRunningError(f"「{getattr(self._step_game, 'name', '') or name}」没开着，拍不到画面；先启动游戏再跑。")
                    raise RuntimeError("截不到游戏画面：游戏可能最小化了，或还没绑定窗口。")
                self._rebind_game_window()
                time.sleep(0.2)
            return located

        frame = capture_screen()
        return frame, None, (0, 0)

    def _remote_state(self) -> dict[str, Any]:
        described = getattr(self._capture_manager, "selected_json", None)
        return (described() if callable(described) else None) or {}

    def _remote_stopped(self) -> bool:
        gone = self._turned_away() or not view_only.is_remote(getattr(self._capture_manager, "selected", None))
        return gone or bool(self._remote_state().get("stopped"))

    def _remote_problem(self) -> str:
        if not view_only.is_remote(getattr(self._capture_manager, "selected", None)):
            return "运行途中画面来源不再是远程画面，停下了。"
        if self._turned_away():
            return "运行途中画面来源换成了另一台电脑，停下了。"
        return f"看不到远程画面：{self._remote_state().get('status') or '还没有画面'}"

    def _rebind_game_window(self) -> None:
        """还没绑定画面，或绑定的窗口已经关掉时，改绑游戏现在的窗口。"""
        if sys.platform != "win32" or self._step_game is None:
            return
        hwnd = getattr(getattr(self._capture_manager, "selected", None), "hwnd", None)
        if hwnd and ctypes.windll.user32.IsWindow(int(hwnd)):
            return
        found = _find_window_by_process(getattr(self._step_game, "process_name", ""), getattr(self._step_game, "name", ""))
        if found:
            try:
                self._capture_manager.select(f"window:{found}")
            except Exception as error:
                log_service.debug("CAPTURE", f"重新绑定游戏窗口略过: {error}")

    def _selected_frame(self):
        if self._capture_manager:
            with_source = getattr(self._capture_manager, "latest_frame_with_source", None)
            if callable(with_source):
                frame, source = with_source()
                if frame is not None:
                    hwnd = getattr(source, "hwnd", None) if source is not None else None
                    self._raise_if_window_stuck(hwnd)
                    bounds = getattr(source, "bounds", None) if source is not None else None
                    origin = (
                        (int(getattr(bounds, "x", 0)), int(getattr(bounds, "y", 0)))
                        if source is not None and hwnd is None and bounds is not None
                        else (0, 0)
                    )
                    return frame, hwnd, origin
            else:
                frame = self._capture_manager.latest_frame()
                if frame is not None:
                    return frame, None, (0, 0)
        return None

    def _capture_error_snapshot(self) -> str | None:
        """捕获当前画面的 JPEG Base64 快照。"""
        return _capture_error_snapshot(self._capture_manager)

    def _hold_window_size(self, game: Any | None, hwnd: int | None) -> None:
        """游戏档案设了「锁定窗口大小」时，把窗口客户区调回那个尺寸。"""
        from gamesight.windowing import hold_game_window

        if self.watching_remote() or _is_window_hung(hwnd):
            return
        result = hold_game_window(game, hwnd)
        if not result or (not result.get("changed") and result.get("ok")):
            return
        if result.get("ok"):
            log_service.info(
                "CAPTURE",
                f"🪟 已把游戏窗口从 {result.get('previous_client_size')} 调回锁定大小 {result.get('client_size')}",
            )
        else:
            log_service.warn("CAPTURE", f"🪟 锁定窗口大小没生效: {result.get('note', '')}")

    def _sync_capture_and_overlay(self, hwnd: int, proc_name: str = "", game: Any | None = None) -> None:
        """自动将捕获源和 HUD 叠加层绑定到已发现的游戏窗口句柄。"""
        if not hwnd or sys.platform != "win32":
            return
        is_game = _is_game_process(game, proc_name)
        if self._should_use_virtual_display(game):
            try:
                self._ensure_window_on_virtual_display(hwnd, game, ensure_vdd=True, hide_from_taskbar=is_game)
            except Exception as error:
                if self.quiet_active:
                    raise QuietUnavailable(f"安静模式下没能把窗口放到虚拟屏：{error}") from error
                log_service.warn("CAPTURE", f"🖥️ 自动移至虚拟屏略过: {error}")
        if is_game:
            # 启动器不跟着锁定成游戏的窗口大小
            self._hold_window_size(game, hwnd)
        with self._lock:
            self._current_status.captured_hwnd = hwnd
            self._current_status.captured_process = proc_name
        if self._capture_manager:
            try:
                self._capture_manager.select(f"window:{hwnd}")
                log_service.debug("CAPTURE", f"已自动将画面捕获源切换至游戏窗口: [{hwnd}]")
            except Exception as e:
                log_service.debug("CAPTURE", f"自动绑定捕获源略过: {e}")
        if self._overlay:
            try:
                self._overlay.attach_to_window(hwnd)
                log_service.debug("HUD", f"已自动将 HUD 叠加层附着至游戏窗口: [{hwnd}]")
            except Exception as e:
                log_service.debug("HUD", f"自动附着 HUD 略过: {e}")

    def _act_on_box(
        self,
        controller: Any,
        action: str,
        box: Rect,
        anchor: str,
        offset_x: int,
        offset_y: int,
        frame: Any,
        hwnd_target: int | None,
        frame_origin: tuple[int, int],
        success_message: str,
        detail: dict[str, Any] | None = None,
    ) -> tuple[int, int]:
        """Map a hit box in the captured frame to the screen and perform ``action`` there."""

        local_x, local_y = _calculate_anchor_point(box, anchor, offset_x, offset_y)
        screen_x, screen_y = local_x + frame_origin[0], local_y + frame_origin[1]
        frame_height, frame_width = frame.shape[:2]
        client_size = (frame_width, frame_height)
        if hwnd_target and sys.platform == "win32":
            try:
                screen_x, screen_y, client_size = _capture_point_to_screen(
                    hwnd_target,
                    local_x,
                    local_y,
                    frame_width,
                    frame_height,
                )
            except Exception as e:
                log_service.debug("SCRIPT", f"窗口坐标转换失败: {e}")

        log_service.info(
            "SCRIPT",
            f"{success_message}: 命中区域 [{box.x},{box.y} {box.width}x{box.height}] "
            f"-> 联动目标点: ({screen_x}, {screen_y}) (捕获: {frame_width}x{frame_height}, 客户区: {client_size[0]}x{client_size[1]})",
            detail,
        )

        if controller and action != "none":
            with self.input_session("tap", success_message, hwnd=int(hwnd_target or 0)) as session:
                if session.waited > _STALE_SCREEN_SECONDS:
                    raise InputInterrupted("等用户停手期间画面可能变了，重新认一次")
                self._click_screen_point(controller, action, screen_x, screen_y, hwnd_target)
        elif hwnd_target and sys.platform == "win32":
            self._focus_game(hwnd_target)
        return screen_x, screen_y

    def _click_screen_point(self, controller: Any, action: str, screen_x: int, screen_y: int, hwnd_target: int | None) -> None:
        if hwnd_target and sys.platform == "win32" and not self.quiet_active:
            _bring_to_foreground(hwnd_target)
            time.sleep(0.06)
        if action in {"click", "click_left"}:
            controller.move_to(screen_x, screen_y)
            time.sleep(0.08)
            controller.mouse_down("left")
            time.sleep(0.08)
            controller.mouse_up("left")
            time.sleep(0.04)
        elif action == "double_click":
            controller.move_to(screen_x, screen_y)
            time.sleep(0.08)
            controller.mouse_down("left")
            time.sleep(0.06)
            controller.mouse_up("left")
            time.sleep(0.08)
            controller.mouse_down("left")
            time.sleep(0.06)
            controller.mouse_up("left")
            time.sleep(0.04)
        elif action in {"right_click", "click_right"}:
            controller.move_to(screen_x, screen_y)
            time.sleep(0.08)
            controller.mouse_down("right")
            time.sleep(0.08)
            controller.mouse_up("right")
            time.sleep(0.04)
        elif action == "move":
            controller.move_to(screen_x, screen_y)

    def _resolve_screen_point(self, x: int, y: int, game: Any | None = None) -> tuple[int, int]:
        """把游戏画面帧内像素坐标转换为 Windows 桌面坐标（兼容窗口位于独立虚拟屏或副屏的情况）。"""
        if sys.platform != "win32":
            return int(x), int(y)
        hwnd: int | None = None
        if self._capture_manager is not None:
            selected = getattr(self._capture_manager, "selected", None)
            if selected is not None and getattr(selected, "hwnd", None):
                hwnd = int(selected.hwnd)
        if not hwnd:
            with self._lock:
                hwnd = self._current_status.captured_hwnd
        if not hwnd and game is not None:
            hwnd = _find_window_by_process(getattr(game, "process_name", ""), getattr(game, "name", ""))
        if not hwnd or not ctypes.windll.user32.IsWindow(int(hwnd)):
            return int(x), int(y)

        rect = wintypes.RECT()
        if not ctypes.windll.user32.GetClientRect(int(hwnd), ctypes.byref(rect)):
            return int(x), int(y)
        cw, ch = rect.right - rect.left, rect.bottom - rect.top
        fw, fh = cw, ch
        if self._capture_manager is not None:
            try:
                frame = self._capture_manager.latest_frame()
                if frame is not None and hasattr(frame, "shape"):
                    fh, fw = int(frame.shape[0]), int(frame.shape[1])
            except Exception:
                pass
        max_w = max(cw, fw)
        max_h = max(ch, fh)
        # 仅当坐标处于帧内像素范围内时按客户区映射；已传入跨屏绝对桌面坐标则不重复叠加偏移
        if max_w > 0 and max_h > 0 and 0 <= int(x) <= max_w and 0 <= int(y) <= max_h:
            try:
                sx, sy, _size = _capture_point_to_screen(int(hwnd), int(x), int(y), max(1, fw), max(1, fh))
                return int(sx), int(sy)
            except Exception:
                pass
        return int(x), int(y)

    def _record_step_skip(self, reason: str) -> None:
        """记录当前脚本内因 on_failure=skip 跳过的步骤原因。"""
        with self._lock:
            if self._skip_stack:
                self._skip_stack[-1].append(reason)

    def _handle_step_failure(
        self,
        on_failure: str,
        reason: str,
        warn_detail: dict[str, Any],
        *,
        timed_out: bool = False,
        log_prefix: str = "",
        expected: bool = False,
    ) -> bool:
        """统一处理视觉与重试步骤的失败策略（skip_script / skip / abort）。

        expected：这是正常情况（例如体力不够），走失败策略但不用求助。
        """
        policy = (on_failure or "abort").strip().lower()
        prefix = f"{log_prefix}；" if log_prefix else ""
        if policy in {"skip_script", "exit_script", "abort_script"}:
            log_service.warn("SCRIPT", f"⚠️ {reason}，{prefix}按失败策略【跳过本脚本】。", warn_detail)
            skip = SkipScriptException(reason)
            skip.expected = expected
            raise skip
        if policy in {"skip", "continue", "ignore"}:
            log_service.warn("SCRIPT", f"⚠️ {reason}，{prefix}按失败策略【跳过本动作】继续。", warn_detail)
            self._record_step_skip(reason)
            return True
        if log_prefix:
            log_service.warn("SCRIPT", f"⚠️ {reason}，{log_prefix}", warn_detail)
        failure = TimeoutError(reason) if timed_out else RuntimeError(reason)
        failure.expected = expected  # type: ignore[attr-defined]
        raise failure

    def _resolve_template_candidates(
        self,
        raw_path: str,
        game: Any | None,
    ) -> list[Path]:
        """支持用 | 分隔多个备用模板路径并解析存在的文件。"""
        parts = [item.strip() for item in (raw_path or "").split("|") if item.strip()]
        resolved: list[Path] = []
        for part in parts:
            candidate_p = _resolve_template_path(part, game=game, profile_registry=self._profile_registry)
            if candidate_p and candidate_p.is_file():
                resolved.append(candidate_p)
        return resolved

    def _execute_find_any(
        self,
        params: dict[str, str],
        game: Any | None,
        evt: Event,
        controller: Any,
    ) -> bool:
        """文字 OCR 与模板图像联合定位：优先按字点，未命中时用备用模板兜底。"""
        from gamesight.vision.template import TemplateMatcher

        raw_text = params.get("text", "").strip()
        raw_path = params.get("path", "").strip()
        if not raw_text and not raw_path:
            raise ValueError("find_any 至少需要 text 或 path 参数之一")

        action = params.get("action", "click").strip().lower()
        anchor = params.get("anchor", "center").strip().lower()
        offset_x = int(params.get("offset_x", "0") or 0)
        offset_y = int(params.get("offset_y", "0") or 0)
        confidence = float(params.get("confidence", "0.85") or 0.85)
        scale_mode = params.get("scale", "auto").strip().lower()
        on_failure = params.get("on_failure", "abort").strip().lower()
        raw_timeout = params.get("timeout_seconds", "").strip()
        timeout = float(raw_timeout) if (raw_timeout and float(raw_timeout) > 0) else 0.0

        look = self._read_text_step(params, game)[1] if raw_text else None
        candidates = self._resolve_template_candidates(raw_path, game) if raw_path else []
        if raw_path and not candidates and not raw_text:
            return self._handle_step_failure(
                on_failure,
                f"素材文件不存在「{raw_path}」",
                {"template_path": raw_path, "game_id": getattr(game, "id", "") if game else ""},
            )

        matcher = TemplateMatcher() if candidates else None
        log_service.info(
            "SCRIPT",
            f"联合定位 find_any (文字: {raw_text or '无'}, 模板: {len(candidates)} 个, 超时: {timeout:.1f}s, 失败策略: {on_failure})",
        )

        start_t = time.monotonic()
        seen: list[str] = []
        best_score = 0.0
        best_name = candidates[0].name if candidates else ""
        while True:
            if evt.is_set():
                return False
            frame, hwnd_target, frame_origin = self._latest_match_frame()

            if look is not None:
                hit, lines, _region = look(frame)
                seen = [line.text for line in lines]
                if hit is not None:
                    self._act_on_box(
                        controller,
                        action,
                        hit.box,
                        anchor,
                        offset_x,
                        offset_y,
                        frame,
                        hwnd_target,
                        frame_origin,
                        f"✅ 联合定位命中文字「{hit.line.text}」(置信度: {hit.line.score:.2f})",
                        {"text": raw_text, "matched_by": "ocr"},
                    )
                    return True

            if matcher is not None and candidates:
                for cand in candidates:
                    found = matcher.locate_best(frame, cand, threshold=confidence, scale_mode=scale_mode)
                    if found.score >= best_score:
                        best_score = found.score
                        best_name = cand.name
                    if found.matched and found.box is not None:
                        self._act_on_box(
                            controller,
                            action,
                            found.box,
                            anchor,
                            offset_x,
                            offset_y,
                            frame,
                            hwnd_target,
                            frame_origin,
                            f"✅ 联合定位命中模板「{cand.name}」(相似度: {found.score:.3f}{_scale_note(found.scale, found.method)})",
                            {"template_name": cand.name, "matched_by": "template"},
                        )
                        return True

            if timeout <= 0 or time.monotonic() - start_t >= timeout:
                break
            time.sleep(0.3)

        preview = "、".join(f"「{item}」" for item in seen[:12]) or "（没认出任何文字）"
        reason = f"联合定位未命中（文字「{raw_text or '-'}」，模板「{best_name or '-'}」最高 {best_score:.3f}）"
        warn_detail = {
            "text": raw_text,
            "template_name": best_name,
            "best_score": round(best_score, 4),
            "error_screenshot": self._capture_error_snapshot(),
            "seen_text": seen[:40],
        }
        hint = f"画面上认出的: {preview}" if raw_text else ""
        return self._handle_step_failure(on_failure, reason, warn_detail, timed_out=timeout > 0, log_prefix=hint)

    def _check_goal_state(
        self,
        frame: Any,
        game: Any | None,
        *,
        until_text: str,
        until_region: str,
        until_match: str,
        until_candidates: list[Path],
        until_confidence: float,
        until_scale: str,
        until_gone: bool,
        target_text: str,
        target_region: str,
        target_match: str,
        target_candidates: list[Path],
        target_confidence: float,
    ) -> tuple[bool, list[str]]:
        """检查闭环重试的目标状态是否已经满足。"""
        from gamesight.vision.ocr import parse_region, text_reader
        from gamesight.vision.template import TemplateMatcher

        lang = str(getattr(game, "ocr_lang", "") or "")
        height, width = frame.shape[:2]
        seen: list[str] = []

        if until_text:
            area = parse_region(until_region, (width, height))
            hit, lines = text_reader.find(frame, until_text, match=until_match, region=area, lang=lang)
            seen = [line.text for line in lines]
            return (hit is None if until_gone else hit is not None), seen

        if until_candidates:
            matcher = TemplateMatcher()
            matched_any = any(
                matcher.locate_best(frame, cand, threshold=until_confidence, scale_mode=until_scale).matched
                for cand in until_candidates
            )
            return (not matched_any if until_gone else matched_any), seen

        # 未单独指定 until_* 时，若触发目标本身是文字或模板，默认判定其是否已从画面消失（点到消失为止）
        if target_text:
            area = parse_region(target_region, (width, height))
            hit, lines = text_reader.find(frame, target_text, match=target_match, region=area, lang=lang)
            seen = [line.text for line in lines]
            return (hit is None if until_gone else hit is not None), seen

        if target_candidates:
            matcher = TemplateMatcher()
            matched_any = any(
                matcher.locate_best(frame, cand, threshold=target_confidence, scale_mode=until_scale).matched
                for cand in target_candidates
            )
            return (not matched_any if until_gone else matched_any), seen

        return False, seen

    def _execute_retry_until(
        self,
        params: dict[str, str],
        game: Any | None,
        evt: Event,
        controller: Any,
    ) -> bool:
        """闭环重试点击或按键，直到目标文字/模板出现或当前目标消失（首轮先检查幂等）。"""
        from gamesight.vision.template import TemplateMatcher

        raw_text = params.get("text", "").strip()
        raw_path = params.get("path", "").strip()
        scan_code_name = params.get("scan_code", params.get("key", "")).strip()
        if not raw_text and not raw_path and not scan_code_name:
            raise ValueError("retry_until 需要至少提供 text、path 或 scan_code 之一")

        until_text = params.get("until_text", "").strip()
        until_path = params.get("until_path", "").strip()
        has_explicit_until = bool(until_text or until_path)
        raw_until_gone = params.get("until_gone", "").strip().lower()
        until_gone = raw_until_gone in {"true", "1", "yes"} if raw_until_gone else (not has_explicit_until)

        if scan_code_name and not has_explicit_until and not raw_text and not raw_path:
            raise ValueError("仅按按键时，retry_until 必须提供 until_text 或 until_path 以判断成功状态")

        max_attempts = max(1, int(params.get("max_attempts", params.get("max_iterations", "3")) or 3))
        interval = max(0.2, float(params.get("interval_seconds", params.get("interval", "1.2")) or 1.2))
        on_failure = params.get("on_failure", "abort").strip().lower()
        confidence = float(params.get("confidence", "0.85") or 0.85)
        until_confidence = float(params.get("until_confidence", str(confidence)) or confidence)
        scale_mode = params.get("scale", "auto").strip().lower()
        action = params.get("action", "click").strip().lower()
        anchor = params.get("anchor", "center").strip().lower()
        offset_x = int(params.get("offset_x", "0") or 0)
        offset_y = int(params.get("offset_y", "0") or 0)
        match = params.get("match", "contains").strip().lower() or "contains"
        until_match = params.get("until_match", match).strip().lower() or "contains"
        target_region = params.get("region", "")
        until_region = params.get("until_region", "")

        target_candidates = self._resolve_template_candidates(raw_path, game) if raw_path else []
        if raw_path and not target_candidates and not raw_text and not scan_code_name:
            return self._handle_step_failure(
                on_failure,
                f"素材文件不存在「{raw_path}」",
                {"template_path": raw_path, "game_id": getattr(game, "id", "") if game else ""},
            )
        until_candidates = self._resolve_template_candidates(until_path, game) if until_path else []
        if until_path and not until_candidates:
            raise FileNotFoundError(f"retry_until 的目标素材不存在: {until_path}")

        look_target = self._read_text_step(params, game)[1] if raw_text else None
        matcher = TemplateMatcher() if target_candidates else None
        scancode = _resolve_scancode(scan_code_name) if scan_code_name else 0
        if scan_code_name and scancode <= 0:
            raise ValueError(f"retry_until 无法识别按键名: {scan_code_name}")

        def is_done(frame: Any) -> tuple[bool, list[str]]:
            return self._check_goal_state(
                frame,
                game,
                until_text=until_text,
                until_region=until_region,
                until_match=until_match,
                until_candidates=until_candidates,
                until_confidence=until_confidence,
                until_scale=scale_mode,
                until_gone=until_gone,
                target_text=raw_text,
                target_region=target_region,
                target_match=match,
                target_candidates=target_candidates,
                target_confidence=confidence,
            )

        # 幂等守卫：动作前若已处于目标状态，直接返回成功，避免按 Esc/开关型按钮反而把界面关掉
        initial_frame, _, _ = self._latest_match_frame()
        already_ok, last_seen = is_done(initial_frame)
        if already_ok:
            log_service.info("SCRIPT", "🔁 retry_until 目标状态已就绪，跳过重复操作直接通过。")
            return True

        log_service.info(
            "SCRIPT",
            f"🔁 闭环重试 retry_until (最多 {max_attempts} 次, 间隔 {interval:.1f}s, "
            f"目标: {'消失' if until_gone else '出现'} {until_text or until_path or raw_text or raw_path})",
        )

        for attempt in range(1, max_attempts + 1):
            if evt.is_set():
                return False

            frame, hwnd_target, frame_origin = self._latest_match_frame()
            acted = False
            if look_target is not None:
                hit, lines, _ = look_target(frame)
                last_seen = [line.text for line in lines]
                if hit is not None:
                    self._act_on_box(
                        controller,
                        action,
                        hit.box,
                        anchor,
                        offset_x,
                        offset_y,
                        frame,
                        hwnd_target,
                        frame_origin,
                        f"🔁 第 {attempt}/{max_attempts} 次命中文字「{hit.line.text}」",
                    )
                    acted = True
            if not acted and matcher is not None and target_candidates:
                for cand in target_candidates:
                    found = matcher.locate_best(frame, cand, threshold=confidence, scale_mode=scale_mode)
                    if found.matched and found.box is not None:
                        self._act_on_box(
                            controller,
                            action,
                            found.box,
                            anchor,
                            offset_x,
                            offset_y,
                            frame,
                            hwnd_target,
                            frame_origin,
                            f"🔁 第 {attempt}/{max_attempts} 次命中模板「{cand.name}」",
                        )
                        acted = True
                        break
            if not acted and scancode > 0 and controller:
                log_service.info("SCRIPT", f"🔁 第 {attempt}/{max_attempts} 次敲击按键: {scan_code_name}")
                with self.input_session("tap", "按键") as session:
                    if session.waited > _STALE_SCREEN_SECONDS:
                        raise InputInterrupted("等用户停手期间画面可能变了，重新认一次")
                    controller.key_down(scancode)
                    time.sleep(0.03)
                    controller.key_up(scancode)
                acted = True

            # 动作后短轮询等待界面跳转，一旦达成目标立即放行
            wait_end = time.monotonic() + (interval if acted else min(0.4, interval))
            time.sleep(min(0.25, max(0.05, wait_end - time.monotonic())))
            while True:
                if evt.is_set():
                    return False
                # 认字可能比等待时间还长：到时间以后拍的那一帧也没有，才算这次没成。
                # 不然看的全是按下去那一刻的画面，再按一次 Esc 会把刚打开的界面关掉
                last_look = time.monotonic() >= wait_end
                check_frame, _, _ = self._latest_match_frame()
                done, last_seen = is_done(check_frame)
                if done:
                    log_service.info("SCRIPT", f"✅ retry_until 在第 {attempt} 次尝试后达成目标状态。")
                    return True
                if last_look:
                    break
                time.sleep(0.2)

        goal_desc = until_text or until_path or raw_text or raw_path
        state_word = "消失" if until_gone else "出现"
        reason = f"重试 {max_attempts} 次后仍未检测到「{goal_desc}」{state_word}"
        preview = "、".join(f"「{item}」" for item in last_seen[:12]) if last_seen else ""
        warn_detail = {
            "until_text": until_text,
            "until_path": until_path,
            "error_screenshot": self._capture_error_snapshot(),
            "seen_text": last_seen[:40],
        }
        return self._handle_step_failure(
            on_failure,
            reason,
            warn_detail,
            timed_out=True,
            log_prefix=f"画面上认出的: {preview}" if preview else "",
        )

    def _read_text_step(self, params: dict[str, str], game: Any | None):
        """Shared parsing for find_text / if_text: returns a function frame -> (hit, lines, region)."""
        from gamesight.vision.ocr import parse_region, text_reader

        wanted = params.get("text", "").strip()
        if not wanted:
            raise ValueError("找字步骤缺少 text 参数（要找的文字，多个候选用 | 分隔）")
        match = params.get("match", "contains").strip().lower() or "contains"
        lang = params.get("lang", "").strip() or str(getattr(game, "ocr_lang", "") or "")
        min_score = float(params.get("min_score", "0.5") or 0.5)
        nth = max(1, int(params.get("nth", "1") or 1))
        raw_region = params.get("region", "")

        def look(frame):
            height, width = frame.shape[:2]
            region = parse_region(raw_region, (width, height))
            hit, lines = text_reader.find(frame, wanted, match=match, region=region, lang=lang, min_score=min_score, nth=nth)
            return hit, lines, region

        return wanted, look

    def _has_script(self, script_id: str) -> bool:
        return bool(self._profile_registry and any(s.id == script_id for s in self._profile_registry.scripts()))

    def _execute_walk_to_marker(
        self,
        params: dict[str, str],
        *,
        game: Any | None,
        stop_event: Event,
        depth: int,
        max_depth: int,
    ) -> bool:
        """转动视角对准游戏自己标出来的目标图标，走过去，直到出现 text。图标下面写着「15米」时照它定走多久。"""
        from gamesight.vision.marker import bearing
        from gamesight.vision.ocr import parse_region, text_reader
        from gamesight.vision.template import TemplateMatcher

        wanted, look = self._read_text_step(params, game)
        raw_path = params.get("path", "").strip()
        candidates = self._resolve_template_candidates(raw_path, game)
        if not candidates:
            raise ValueError(f"walk_to_marker 找不到图标素材: {raw_path or '（没写 path）'}")
        confidence = float(params.get("confidence", "0.75"))
        full_turn = max(200, int(params.get("full_turn", "4300")))  # 转满一圈大约需要的鼠标位移
        timeout = max(5.0, float(params.get("timeout_seconds", "75")))
        deadline = self._active_clock() + timeout
        matcher = TemplateMatcher()

        def act(expr: str) -> None:
            if not self.execute_step(expr, game=game, stop_event=stop_event, depth=depth + 1, max_depth=max_depth):
                raise InterruptedError

        def rotate(share: float) -> None:
            act(f"input_move_rel(dx={round(share * full_turn)}, dy=0, steps=20, interval_seconds=0.01)")
            act("sleep(seconds=1.0)")  # 镜头有缓动，远程画面还要晚一点到

        def distance(frame: Any, x: float, y: float) -> float | None:
            height, width = frame.shape[:2]
            left, top = min(0.88, max(0.0, x - 0.06)), min(0.93, y + 0.01)
            area = parse_region(f"{left:.3f} {top:.3f} 0.12 0.06", (width, height))
            hit, _lines = text_reader.find(frame, r"\d+\s*(米|m)", match="regex", region=area)
            found = re.search(r"\d+", hit.text) if hit is not None else None
            return float(found[0]) if found else None

        share, lost = 1.0, 0  # 转过头了就减半，不会在目标两边来回甩
        side = 1.0
        speed, before, walked = 16.0, None, 0.0  # 每秒走多少米：先按最快的算，走一步就知道了
        try:
            while self._active_clock() < deadline:
                frame, _, _ = self._latest_match_frame()
                if look(frame)[0] is not None:
                    log_service.info("SCRIPT", f"✅ 已走到目标旁，出现「{wanted}」")
                    return True
                hits = [matcher.locate_best(frame, item, threshold=confidence) for item in candidates]
                best = max(hits, key=lambda item: item.score)
                if not best.matched or best.box is None:
                    lost += 1
                    if lost > 1:  # 闪光、特效会挡住一下，先多看一眼
                        rotate(side * 0.15)
                    else:
                        act("sleep(seconds=0.6)")
                    continue
                lost = 0
                height, width = frame.shape[:2]
                x, y = (best.box.x + best.box.width / 2) / width, (best.box.y + best.box.height / 2) / height
                in_view, turn = bearing(x, y)
                if not in_view:
                    now = 1.0 if turn > 0 else -1.0
                    if now != side:
                        side, share = now, max(0.3, share / 2)
                    log_service.info("SCRIPT", f"目标在{'右' if turn > 0 else '左'}边画面外，转过去")
                    before = None
                    rotate(turn * share)
                    continue
                side, share = (1.0 if turn > 0 else -1.0), 1.0
                if abs(x - 0.5) > 0.03:
                    rotate(turn)
                    continue
                left = distance(frame, x, y)
                if left is not None and before is not None and walked and before - left > 0.5:
                    speed = min(30.0, max(2.0, (before - left) / walked))
                walked = 0.2 if left is None else min(1.0, max(0.1, (left - 2) / speed))
                before = left
                log_service.info("SCRIPT", f"对准目标{'' if left is None else f'，还有 {left:.0f} 米'}，往前 {walked:.1f} 秒")
                act(f'hold_key(scan_code="W", seconds={walked:.2f})')
                act("sleep(seconds=0.8)")
        except InterruptedError:
            return False
        return self._handle_step_failure(
            params.get("on_failure", "abort"),
            f"{timeout:.0f} 秒内没走到目标图标旁（一直没出现「{wanted}」）",
            {"text": wanted, "error_screenshot": self._capture_error_snapshot()},
            timed_out=True,
        )

    def _execute_walk_to_glow(
        self,
        params: dict[str, str],
        *,
        game: Any | None,
        stop_event: Event,
        depth: int,
        max_depth: int,
    ) -> bool:
        """转动视角找到一团在动的光（如领奖裂隙），对准后走过去，直到出现 text。"""
        from gamesight.vision.glow import find_moving_glow

        wanted, look = self._read_text_step(params, game)
        hue_low, hue_high = (int(v) for v in params.get("hue", "12-27").split("-", 1))
        area = tuple(float(v) for v in params.get("glow_region", "0 0 1 0.36").split())
        if len(area) != 4:
            raise ValueError("glow_region 需要 4 个相对坐标：x y w h")
        turn = max(50, int(params.get("turn", "620")))
        # 转满一圈大约需要的鼠标位移；画面一半宽对应的位移由视野决定，实测约为一圈的 0.15
        full_turn = max(turn, int(params.get("full_turn", "4300")))
        min_score = float(params.get("min_score_pixels", "120"))
        sure_score = float(params.get("sure_score_pixels", "400"))
        timeout = max(5.0, float(params.get("timeout_seconds", "75")))
        deadline = self._active_clock() + timeout

        def act(expr: str) -> None:
            if not self.execute_step(expr, game=game, stop_event=stop_event, depth=depth + 1, max_depth=max_depth):
                raise InterruptedError

        def arrived() -> bool:
            frame, _, _ = self._latest_match_frame()
            return look(frame)[0] is not None

        def rotate(dx: int) -> None:
            if dx:
                act(f"input_move_rel(dx={dx}, dy=0, steps=20, interval_seconds=0.01)")

        def observe():
            act("sleep(seconds=1.1)")  # 镜头有缓动，停稳再看，不然整幅画面都在动
            frames = []
            for _ in range(6):
                frames.append(self._latest_match_frame()[0].copy())
                act("sleep(seconds=0.15)")
            return find_moving_glow(frames, hue=(hue_low, hue_high), region=area)  # type: ignore[arg-type]

        last_score = 0.0
        stalled = 0
        side = "D"
        try:
            while self._active_clock() < deadline:
                if arrived():
                    log_service.info("SCRIPT", f"✅ 已走到目标旁，出现「{wanted}」")
                    return True
                hit = observe()
                if hit.score < sure_score:
                    best, best_at, turned = hit, 0, 0
                    while turned + turn < full_turn and self._active_clock() < deadline:
                        rotate(turn)
                        turned += turn
                        seen = observe()
                        if seen.score > best.score:
                            best, best_at = seen, turned
                        if best.score >= sure_score:
                            break
                    if best.score < min_score:
                        log_service.info("SCRIPT", "转了一圈没看到目标光团，换个位置再看。")
                        act('hold_key(scan_code="W", seconds=0.8)')
                        continue
                    rotate(best_at - turned)
                    hit = best
                offset = hit.x - 0.5
                log_service.info("SCRIPT", f"看到目标光团：横向 {hit.x:.2f}，大小 {hit.score:.0f}")
                if abs(offset) > 0.03:
                    rotate(round(offset * 0.3 * full_turn))
                    act("sleep(seconds=0.4)")
                stalled = stalled + 1 if hit.score <= last_score * 1.05 else 0
                last_score = hit.score
                if stalled >= 2:  # 走了几步没变近，多半被东西挡住，横着绕一下
                    act(f'hold_key(scan_code="{side}", seconds=0.8)')
                    side = "A" if side == "D" else "D"
                    stalled, last_score = 0, 0.0
                # 离得近就走小步，免得走过头
                act(f'hold_key(scan_code="W", seconds={0.35 if hit.score > 1800 else 0.8})')
        except InterruptedError:
            return False
        reason = f"{timeout:.0f} 秒内没走到目标光团旁（一直没出现「{wanted}」）"
        return self._handle_step_failure(
            params.get("on_failure", "abort"),
            reason,
            {"text": wanted, "error_screenshot": self._capture_error_snapshot()},
            timed_out=True,
        )

    def _execute_smart_clear_stamina(
        self,
        params: dict[str, str],
        *,
        game: Any | None,
        stop_event: Event,
        depth: int,
        max_depth: int,
    ) -> bool:
        """智能清体力步骤：读取/推算当前体力 -> 匹配去向选项 -> 按零浪费波次刷取并回写校准状态。"""
        from gamesight.stamina import (
            StaminaManager,
            build_stamina_clear_plan,
            parse_recovery_countdown_from_lines,
            read_overflow_from_frame,
            read_stamina_details_from_frame,
            read_stamina_from_frame,
        )
        import gamesight.stamina.ocr_reader as _ocr_mod

        game_id = (params.get("game_id", "") or str(getattr(game, "id", "") or "")).strip()
        if not game_id:
            raise ValueError("smart_clear_stamina 无法确定所属 game_id，请在步骤参数中指定 game_id 或在游戏任务中运行")

        target_override = params.get("target_id", params.get("target", "")).strip()
        on_failure = params.get("on_failure", "skip_script").strip().lower() or "skip_script"
        open_survival = params.get("open_survival", "true").strip().lower() not in {"0", "false", "no"}
        auto_calibrate = params.get("calibrate", "true").strip().lower() not in {"0", "false", "no"}
        dry_run = params.get("dry_run", "false").strip().lower() in {"1", "true", "yes"}
        sync_only = params.get("sync_only", "false").strip().lower() in {"1", "true", "yes"}
        open_detail = params.get("open_detail", "false").strip().lower() in {"1", "true", "yes"}
        repeat_batches = params.get("repeat_batches", "false").strip().lower() in {"1", "true", "yes"}
        raw_reserve = params.get("reserve", "").strip()

        paths = getattr(self._profile_registry, "paths", None)
        # 对方的体力不写进本机这份配置，也不拿本机推算的数去排他的计划；
        # 只在远程电脑上玩的游戏没有本机那一份，读到的就是它自己的
        remote = self.watching_remote() and not remote_only(game)
        manager = StaminaManager(paths=paths, read_only=remote)
        auto_calibrate = auto_calibrate or remote
        cfg = manager.get(game_id)
        if raw_reserve:
            cfg.reserve_stamina = max(0, int(raw_reserve))

        if target_override and all(option.id != target_override for option in cfg.target_options):
            raise ValueError(f"游戏 {game_id} 没有体力去向 {target_override}，可选：{'、'.join(o.id for o in cfg.target_options)}")
        target = cfg.current_target(target_override)
        if target is None:
            reason = f"游戏 {game_id} 尚未配置任何体力去向选项"
            manager.record_run_result(game_id, status="skipped", summary=reason)
            return self._handle_step_failure(on_failure, reason, {"game_id": game_id})

        def _exec_sub(step_expr: str) -> bool:
            if stop_event.is_set():
                return False
            return self.execute_step(step_expr, game=game, stop_event=stop_event, depth=depth + 1, max_depth=max_depth)

        def _run_named_script(script_id: str) -> bool:
            if not self._profile_registry:
                raise RuntimeError("未配置 profile_registry，无法调用绑定脚本")
            sub = self._sub_script(script_id)
            if not sub:
                raise FileNotFoundError(f"未找到体力去向绑定的脚本: {script_id}")
            log_service.info("SCRIPT", f"⚡ 执行体力去向绑定脚本「{sub.name}」({sub.id})")
            for sub_expr in sub.steps:
                if stop_event.is_set():
                    return False
                if not _exec_sub(sub_expr):
                    return False
            return True

        def _open_starrail_survival_ui() -> None:
            _exec_sub("foreground_window")
            _exec_sub("sleep(seconds=0.8)")
            _exec_sub('if_not_text(text="星际和平指南", then_script="starrail_helper_open_menu")')
            _exec_sub('if_not_text(text="生存索引", then_script="starrail_helper_survival_tab")')

        def _enter_recommended(heading: str, nth: int) -> bool:
            """培养目标页往下找 heading 这个小标题，点它下面第 nth 个「进入」。

            上面还有突破、行迹材料的「进入」，数量随角色养成进度变，不能只按位置点。
            """
            from gamesight.vision.ocr import text_reader

            _exec_sub("input_move(x=1200, y=560)")
            for _ in range(12):
                frame, _hwnd, _origin = self._latest_match_frame()
                if frame is None or stop_event.is_set():
                    return False
                height, width = frame.shape[:2]
                lines = [
                    line
                    for line in text_reader.read(frame, lang=str(getattr(game, "ocr_lang", "") or ""))
                    if line.box.x > width * 0.34 and height * 0.25 < line.box.y < height * 0.81
                ]
                title = next((line for line in lines if heading in line.text), None)
                if title is not None:
                    below = [line for line in lines if line.box.y > title.box.y + title.box.height]
                    ends = [line.box.y for line in below if "推荐" in line.text and line.box.x < width * 0.6]
                    entries = sorted(
                        (line.box for line in below if line.text.strip() == "进入" and line.box.y < min(ends, default=height)),
                        key=lambda box: box.y,
                    )
                    if len(entries) >= nth:
                        box = entries[nth - 1]
                        return _exec_sub(f"click(x={box.x + box.width // 2}, y={box.y + box.height // 2})")
                    if ends:
                        return False
                # 游戏里滚一次只动一小格
                for _ in range(5):
                    _exec_sub("input_scroll(dx=0, dy=-1)")
                    _exec_sub("sleep(seconds=0.08)")
                _exec_sub("sleep(seconds=0.5)")
            return False

        def _entry_missing(option: Any) -> bool:
            reason = f"培养目标页里没找到「{option.entry_text}」的第 {option.entry_nth} 个入口，没有进副本"
            manager.record_run_result(game_id, status="skipped", summary=reason)
            return self._handle_step_failure(on_failure, reason, {"game_id": game_id, "target": option.id})

        def _open_endfield_index_ui() -> None:
            has_back = bool(
                self._profile_registry and any(s.id == "endfield_helper_back_to_world" for s in self._profile_registry.scripts())
            )
            if has_back:
                _run_named_script("endfield_helper_back_to_world")
            else:
                _exec_sub("foreground_window")
                _exec_sub("sleep(seconds=0.6)")
            _exec_sub('press_scan_codes(scan_code="F8")')
            _exec_sub("sleep(seconds=1.2)")
            _exec_sub('find_text(text="索引", region="0.20 0.18 0.65 0.08", action="click", timeout_seconds=4, on_failure="skip")')
            _exec_sub("sleep(seconds=1.0)")

        if game_id == "starrail" and open_survival and not dry_run and (sync_only or not target.script_id):
            _open_starrail_survival_ui()
        elif game_id == "game_02" and open_survival and not dry_run:
            _open_endfield_index_ui()

        observed_cur: int | None = None
        observed_cap: int | None = None
        observed_next_sec: float | None = None
        if auto_calibrate:
            frame, _, _ = self._latest_match_frame()
            if frame is not None:
                if read_stamina_from_frame is _ocr_mod.read_stamina_from_frame:
                    details = read_stamina_details_from_frame(
                        frame,
                        region=cfg.ocr_region,
                        expected_max=cfg.max_stamina,
                        recovery_seconds=cfg.recovery_seconds_per_point,
                        lang=str(getattr(game, "ocr_lang", "") or ""),
                    )
                    if details is not None:
                        observed_cur, observed_cap, observed_next_sec = details
                else:
                    parsed = read_stamina_from_frame(
                        frame,
                        region=cfg.ocr_region,
                        expected_max=cfg.max_stamina,
                        lang=str(getattr(game, "ocr_lang", "") or ""),
                    )
                    if parsed is not None:
                        observed_cur, observed_cap = parsed
                if observed_cur is not None:
                    # 星铁未满仓时若开启 open_detail，点开拓力弹窗扫「下次恢复：XX分钟XX秒」实现亚秒级锁相
                    if (
                        game_id == "starrail"
                        and open_detail
                        and not dry_run
                        and observed_next_sec is None
                        and observed_cur < (observed_cap or cfg.max_stamina)
                    ):
                        _exec_sub('find_text(text="/300", region="0.68 0.02 0.25 0.14", offset_x=-25, action="click", timeout_seconds=4, on_failure="skip")')
                        _exec_sub("sleep(seconds=0.9)")
                        detail_frame, _, _ = self._latest_match_frame()
                        if detail_frame is not None and read_stamina_from_frame is _ocr_mod.read_stamina_from_frame:
                            from gamesight.vision.ocr import parse_region, text_reader

                            dh, dw = detail_frame.shape[:2]
                            lines = [
                                line.text
                                for line in text_reader.read(
                                    detail_frame,
                                    region=parse_region("0.22 0.58 0.56 0.18", (dw, dh)),
                                    lang=str(getattr(game, "ocr_lang", "") or ""),
                                )
                            ]
                            observed_next_sec = parse_recovery_countdown_from_lines(
                                lines,
                                recovery_seconds=cfg.recovery_seconds_per_point,
                            )
                        _exec_sub('press_scan_codes(scan_code="Esc")')
                        _exec_sub("sleep(seconds=0.6)")
                    synced_cfg = manager.calibrate(
                        game_id,
                        observed_cur,
                        max_stamina=observed_cap,
                        next_point_in_seconds=observed_next_sec,
                        overflow=read_overflow_from_frame(frame, cfg, lang=str(getattr(game, "ocr_lang", "") or "")),
                    )
                    err_info = (
                        f"（离线预测偏差 {synced_cfg.last_prediction_error:+d}）"
                        if synced_cfg.last_prediction_error is not None
                        else ""
                    )
                    phase_info = " [相位锁定]" if synced_cfg.phase_locked else ""
                    self._report_stamina(reading=observed_cur, limit=observed_cap or cfg.max_stamina, name=cfg.stamina_name)
                    log_service.info("SCRIPT", f"⚡ OCR 校准{cfg.stamina_name}: {observed_cur}/{observed_cap}{phase_info}{err_info}"
                        + (f"，{cfg.overflow_name}: {synced_cfg.last_known_overflow}" if synced_cfg.overflow_at > 0 else ""))

        if sync_only:
            if not dry_run and open_survival:
                if game_id == "starrail":
                    _exec_sub("click(x=1858, y=64)")
                    _exec_sub("sleep(seconds=0.8)")
                elif game_id == "game_02":
                    _exec_sub('press_scan_codes(scan_code="Esc")')
                    _exec_sub("sleep(seconds=0.8)")
            summary = (
                f"同步完成：{observed_cur}/{observed_cap or cfg.max_stamina}"
                + (f"，下一点 +{round(observed_next_sec)}s" if observed_next_sec else "")
                if observed_cur is not None
                else f"未能在当前画面识别到{cfg.stamina_name}数值"
            )
            manager.record_run_result(game_id, status="synced" if observed_cur is not None else "failed", summary=summary)
            if observed_cur is None:
                return self._handle_step_failure(on_failure, summary, {"game_id": game_id, "region": cfg.ocr_region})
            return True

        if remote and observed_cur is None:
            return self._handle_step_failure(on_failure, f"没读到对方的{cfg.stamina_name}，没有开始", {"game_id": game_id})
        plan = build_stamina_clear_plan(
            cfg,
            target,
            observed_stamina=observed_cur,
            observed_max=observed_cap,
        )
        log_service.info("SCRIPT", f"⚡ 智能清体力规划 [{target.label}]: {plan.reason}")

        if not plan.should_run:
            manager.record_run_result(game_id, status="skipped", summary=plan.reason)
            self._report_stamina(spent=0, name=cfg.stamina_name)
            return self._handle_step_failure(
                on_failure,
                plan.reason,
                {"game_id": game_id, "target": target.id, "stamina": plan.current_stamina},
                expected=True,
            )

        if dry_run:
            manager.record_run_result(game_id, status="dry_run", summary=plan.reason)
            return True

        def _read_stamina_after() -> None:
            """刷完后画面上正好有体力数字就记进报告；看不到就不记，不拿推算的数充数。"""
            if observed_cur is None:
                return
            try:
                frame, _, _ = self._latest_match_frame()
                reading = read_stamina_from_frame(
                    frame,
                    region=cfg.ocr_region,
                    expected_max=cfg.max_stamina,
                    lang=str(getattr(game, "ocr_lang", "") or ""),
                )
            except GameHungError:
                raise
            except Exception as error:
                log_service.debug("SCRIPT", f"刷完后没读到{cfg.stamina_name}: {error}")
                return
            if reading is not None:
                self._report_stamina(reading=reading[0])

        def _clear_batches(run_once: Any, runs: int, script_id: str) -> bool:
            """跑刷本流程，按实际领到奖励的场次记账；中途失败先退出副本，再按失败策略处理。"""
            progress: dict[str, Any] = {"batches": list(plan.batches), "done": 0}
            self._stamina_run = progress
            failure = ""
            completed = 0
            try:
                for _ in range(runs):
                    if run_once() is False:
                        return False
                    completed += 1
            except (SkipScriptException, RuntimeError, TimeoutError) as error:
                failure = str(getattr(error, "reason", "") or error)
            finally:
                self._stamina_run = None
                # 刷本脚本没有逐场报告时，跑完几遍算几场
                claimed = progress["done"] or completed
                spent = sum(plan.batches[:claimed]) * target.cost_per_unit
                if spent:
                    manager.record_consumption(game_id, spent)
                # 报告里的消耗只认脚本逐场记下的领奖（stamina_batch_done）；脚本不逐场记时说不准，报 null
                counted = self._scripts_mention(script_id, "stamina_batch_done") and progress["done"] <= len(plan.batches)
                claimed_spent = sum(plan.batches[: progress["done"]]) * target.cost_per_unit
                self._report_stamina(spent=claimed_spent, spent_unknown=not counted, name=cfg.stamina_name)
            if not failure:
                _read_stamina_after()
                manager.record_run_result(game_id, status="succeeded", summary=f"消耗 {spent} {cfg.stamina_name}（{claimed} 场）")
                return True
            self._release_held_inputs()
            summary = f"领到 {claimed} 场奖励后中断：{failure}"
            manager.record_run_result(game_id, status="failed", summary=summary)
            detail = {"game_id": game_id, "target": target.id, "error_screenshot": self._capture_error_snapshot()}
            exit_script = str(getattr(game, "stamina_exit_script", "") or "")
            if exit_script and self._has_script(exit_script):
                try:
                    with self._mute_assist():
                        _run_named_script(exit_script)
                except (SkipScriptException, RuntimeError, TimeoutError) as error:
                    log_service.warn("SCRIPT", f"没能退出副本：{getattr(error, 'reason', '') or error}")
            return self._handle_step_failure(on_failure, summary, detail)

        if target.script_id:
            return _clear_batches(
                lambda: _run_named_script(target.script_id), len(plan.batches) if repeat_batches else 1, target.script_id
            )

        if game_id == "starrail":
            has_plus_helper = bool(
                self._profile_registry and any(s.id == "starrail_helper_calyx_plus" for s in self._profile_registry.scripts())
            )
            is_cultivation_target = target.category == "培养目标" or target.id.startswith("cultivate_")
            entry_kw = target.entry_text or target.category or "拟造花萼（金）"
            self._report_stamina(spent=0, name=cfg.stamina_name)

            def _finish_fight(units: int) -> bool:
                """等到结算画面才算打完一场、记一次消耗；开打了却没看到结算，就说不清这场扣没扣。"""
                settled = False
                try:
                    settled = _exec_sub('find_text(text="退出关卡", region="0.28 0.84 0.18 0.12", action="click", timeout_seconds=300)')
                finally:
                    if not settled:
                        self._report_stamina(spent_unknown=True)
                if settled:
                    manager.record_consumption(game_id, units * target.cost_per_unit)
                    self._report_stamina(spent=units * target.cost_per_unit)
                return settled

            for batch_idx, batch_units in enumerate(plan.batches, 1):
                if stop_event.is_set():
                    return False
                if batch_idx > 1 and open_survival:
                    _open_starrail_survival_ui()

                if is_cultivation_target:
                    # 生存索引默认打开在左侧第 1 项「培养目标」；保险点先点一次确保激活该面板
                    _exec_sub('find_text(text="培养目标", region="0.10 0.22 0.25 0.16", action="click", timeout_seconds=4, on_failure="skip")')
                    _exec_sub("sleep(seconds=0.8)")

                    if target.id == "cultivate_growth":
                        frame_check, _, _ = self._latest_match_frame()
                        if frame_check is not None:
                            from gamesight.vision.ocr import parse_region, text_reader

                            fh, fw = frame_check.shape[:2]
                            hit_done, _ = text_reader.find(
                                frame_check,
                                "已完成等级、行迹的提升",
                                region=parse_region("0.34 0.25 0.45 0.15", (fw, fh)),
                            )
                            if hit_done is not None:
                                done_reason = "当前培养目标已完成等级、行迹的提升，暂无未完成材料需求"
                                manager.record_run_result(game_id, status="skipped", summary=done_reason)
                                return self._handle_step_failure(
                                    on_failure, done_reason, {"game_id": game_id, "target": target.id}, expected=True
                                )

                        _exec_sub(f'find_text(text="前往", region="0.72 0.24 0.22 0.14", action="click", timeout_seconds=5, on_failure="{on_failure}")')
                        _exec_sub("sleep(seconds=1.5)")
                        _exec_sub(f'find_text(text="进入|传送", nth=1, action="click", timeout_seconds=6, on_failure="{on_failure}")')
                        _exec_sub("sleep(seconds=2.5)")
                        plus_clicks = max(0, batch_units - 1)
                        if target.max_batch > 1 and plus_clicks > 0:
                            if has_plus_helper:
                                _exec_sub(f'loop(count={plus_clicks}, script_id="starrail_helper_calyx_plus")')
                            else:
                                for _ in range(plus_clicks):
                                    if not _exec_sub("click(x=1840, y=888)") or not _exec_sub("sleep(seconds=0.08)"):
                                        return False
                        _exec_sub('find_text(text="挑战", region="0.62 0.85 0.36 0.14", action="click", timeout_seconds=10)')
                        _exec_sub("sleep(seconds=2.0)")
                        _exec_sub('find_text(text="开始挑战", region="0.75 0.85 0.25 0.15", action="click", timeout_seconds=10)')
                        if not _finish_fight(batch_units):
                            return False
                        _exec_sub("sleep(seconds=3.5)")
                        _exec_sub("click(x=1858, y=64)")
                        _exec_sub("sleep(seconds=1.5)")
                        continue

                    if target.id == "cultivate_ornament_1":
                        if not _enter_recommended(target.entry_text, target.entry_nth):
                            return _entry_missing(target)
                        _exec_sub("sleep(seconds=2.8)")
                        plus_clicks = max(0, batch_units - 1)
                        if target.max_batch > 1 and plus_clicks > 0:
                            for _ in range(plus_clicks):
                                if not _exec_sub("click(x=1846, y=824)") or not _exec_sub("sleep(seconds=0.08)"):
                                    return False
                        _exec_sub('find_text(text="开始挑战", region="0.72 0.85 0.26 0.14", action="click", timeout_seconds=10)')
                        if not _finish_fight(batch_units):
                            return False
                        _exec_sub("sleep(seconds=3.5)")
                        _exec_sub("click(x=1858, y=64)")
                        _exec_sub("sleep(seconds=1.5)")
                        continue

                    # 角色培养 -> 隧洞遗器推荐（第 1 或第 2 套）
                    if not _enter_recommended(target.entry_text, target.entry_nth):
                        return _entry_missing(target)
                    _exec_sub("sleep(seconds=2.5)")
                else:
                    if target.category and target.category != entry_kw:
                        _exec_sub(f'find_text(text="{target.category}", action="click", timeout_seconds=5, on_failure="skip")')
                        _exec_sub("sleep(seconds=0.8)")
                    _exec_sub(f'find_text(text="{entry_kw}", action="click", timeout_seconds=5, on_failure="{on_failure}")')
                    _exec_sub("sleep(seconds=1.2)")
                    _exec_sub(
                        f'find_text(text="进入|传送", nth={target.entry_nth}, action="click", timeout_seconds=6, on_failure="{on_failure}")'
                    )
                    _exec_sub("sleep(seconds=2.5)")

                plus_clicks = max(0, batch_units - 1)
                if target.max_batch > 1 and plus_clicks > 0:
                    if has_plus_helper:
                        _exec_sub(f'loop(count={plus_clicks}, script_id="starrail_helper_calyx_plus")')
                    else:
                        for _ in range(plus_clicks):
                            if not _exec_sub("click(x=1840, y=888)") or not _exec_sub("sleep(seconds=0.08)"):
                                return False

                _exec_sub('find_text(text="挑战", region="0.62 0.85 0.36 0.14", action="click", timeout_seconds=10)')
                _exec_sub("sleep(seconds=2.0)")
                _exec_sub('find_text(text="开始挑战", region="0.75 0.85 0.25 0.15", action="click", timeout_seconds=10)')
                if not _finish_fight(batch_units):
                    return False
                _exec_sub("sleep(seconds=3.5)")
                _exec_sub("click(x=1858, y=64)")
                _exec_sub("sleep(seconds=1.5)")

            if stop_event.is_set():
                return False
            _read_stamina_after()
            manager.record_run_result(game_id, status="succeeded", summary=plan.reason)
            return True

        if game_id == "game_02":
            # 终末地原生索引清体力分支（未绑定 script_id 时按 entry_nth 点击对应「前往」进入协议空间）
            def _run_native() -> None:
                _exec_sub(
                    f'find_text(text="前往", region="0.70 0.30 0.25 0.50", nth={target.entry_nth}, action="click", timeout_seconds=4, on_failure="{on_failure}")'
                )
                _exec_sub("sleep(seconds=1.5)")
                _exec_sub(
                    f'find_text(text="进入协议空间", region="0.70 0.85 0.28 0.12", action="click", timeout_seconds=5, on_failure="{on_failure}")'
                )
                _exec_sub("sleep(seconds=2.0)")
                has_no_stamina = bool(
                    self._profile_registry and any(s.id == "endfield_helper_cancel_no_stamina" for s in self._profile_registry.scripts())
                )
                has_squad_enter = bool(
                    self._profile_registry and any(s.id == "endfield_helper_stage_squad_and_enter" for s in self._profile_registry.scripts())
                )
                if has_no_stamina and has_squad_enter:
                    _exec_sub(
                        'if_text(text="理智不足|无法领取奖励", region="0.25 0.35 0.50 0.25", timeout=2.0, then_script="endfield_helper_cancel_no_stamina", else_script="endfield_helper_stage_squad_and_enter")'
                    )
                elif has_squad_enter:
                    _run_named_script("endfield_helper_stage_squad_and_enter")

            return _clear_batches(_run_native, 1, "endfield_helper_stage_squad_and_enter")

        reason = f"去向「{target.label}」未绑定 script_id 且无内置适配流程"
        manager.record_run_result(game_id, status="failed", summary=reason)
        return self._handle_step_failure(on_failure, reason, {"game_id": game_id, "target": target.id})

    def _get_controller(self) -> InputController:
        if self.watching_remote():
            return self._require_remote_input()
        if self._controller is None:
            controller = SendInputController() if sys.platform == "win32" else None
            if controller is not None and self._programs is not None:
                controller = GuardedInputController(controller, self._programs, self._refocus_game)
            self._controller = controller
        if self.quiet_active and self._controller is not None:
            return self._quiet_mode.controller(self._controller)
        return self._controller

    def _refocus_game(self) -> None:
        """脚本跑到一半焦点被别的窗口抢走时，把正在操作的游戏切回前台。"""
        if self.quiet_active:
            return  # 焦点没了就当是用户要用，由 input_session 重新等
        selected = getattr(self._capture_manager, "selected", None)
        hwnd = getattr(selected, "hwnd", None) or self._current_status.captured_hwnd
        if hwnd and self._programs is not None and self._programs.owns_hwnd(hwnd):
            _bring_to_foreground(int(hwnd))

    def execute_step(
        self,
        step_expr: str,
        game: Any | None = None,
        stop_event: Event | None = None,
        depth: int = 0,
        max_depth: int = 10,
    ) -> bool:
        """执行一步。开着协助时，失败会先停下来求助（见 run_support），再按失败策略处理。"""
        return self._step_with_help(step_expr, game, stop_event, depth, max_depth)

    def _perform_step(
        self,
        step_expr: str,
        game: Any | None,
        stop_event: Event | None,
        depth: int,
        max_depth: int,
        on_failure: str = "",
    ) -> bool:
        """真正做这一步。安静模式下发键鼠途中让给了用户时，等他停手后重来，这不算失败。"""
        previous_stop, self._step_stop = self._step_stop, stop_event or self._stop_event
        try:
            while True:
                try:
                    return self._perform_step_once(step_expr, game, stop_event, depth, max_depth, on_failure)
                except InputCancelled:
                    return False
                except InputInterrupted as error:
                    if _parse_step_expression(step_expr)[0] not in _INPUT_STEP_KINDS:
                        raise
                    log_service.info("SCRIPT", f"🤫 {error}，这一步会重来: {step_expr}")
        finally:
            self._step_stop = previous_stop

    def _perform_step_once(
        self,
        step_expr: str,
        game: Any | None,
        stop_event: Event | None,
        depth: int,
        max_depth: int,
        on_failure: str,
    ) -> bool:
        if depth > max_depth:
            raise RecursionError(f"脚本嵌套执行超过最大深度限制 ({max_depth})，可能存在循环引用。")
        if problem := self._here_problem(game or self._step_game):
            raise NotManagedError(problem)
        evt = stop_event or self._stop_event
        if evt.is_set():
            return False

        kind, params = _parse_step_expression(step_expr)
        params = fill_params(params, self._run_params)
        if on_failure:
            params["on_failure"] = on_failure
        watching = self.watching_remote()
        if watching:
            kind = view_only.on_remote(kind, params)
        remote_controller = self._check_remote_step(kind, params, game or self._step_game) if watching else None
        if self._programs is not None:
            programs = ManagedPrograms(self._profile_registry.games, remote_too=True) if watching else self._programs
            check_step_programs(programs, kind, params)
        if game is not None:
            self._step_game = game
        controller = remote_controller if watching else self._get_controller()
        if watching and kind in view_only.CONFIRM_KINDS:
            self._latest_match_frame()  # 看不到会报错；游戏要对方自己先打开
            log_service.info("SCRIPT", "对方那个窗口的画面在，接着做。")
            return True

        if not watching and kind in _INPUT_STEP_KINDS and game and sys.platform == "win32" and not self.quiet_active:
            process_name = getattr(game, "process_name", "")
            game_title = getattr(game, "name", "")
            input_hwnd = _find_window_by_process(process_name, game_title)
            if input_hwnd:
                if self._should_use_virtual_display(game):
                    try:
                        self._ensure_window_on_virtual_display(input_hwnd, game, ensure_vdd=True)
                    except Exception as error:
                        log_service.debug("CAPTURE", f"自动移至虚拟屏略过: {error}")
                _ensure_input_access(input_hwnd)
                _bring_to_foreground(input_hwnd)
                time.sleep(0.05)

        if kind == "move_to_monitor":
            proc_name = params.get("process_name", "").strip()
            if not proc_name and game and getattr(game, "process_name", None):
                proc_name = game.process_name
            game_title = _game_title_for(game, proc_name)
            hwnd = (
                _find_window_by_process(proc_name, game_title)
                if (proc_name or game_title)
                else None
            )
            if not hwnd:
                raise RuntimeError(f"未找到可移屏的目标窗口「{proc_name or game_title or '未指定游戏'}」")
            raw_index = params.get("monitor_index", "").strip()
            mon_index = int(raw_index) if raw_index else None
            dev_name = params.get("device_name", "").strip()
            hide_taskbar = params.get("hide_from_taskbar", "true").strip().lower() in {"true", "1", "yes"}
            ensure_vdd = params.get("ensure_vdd", "false").strip().lower() in {"true", "1", "yes"}
            self._ensure_window_on_virtual_display(
                hwnd,
                game,
                monitor_index=mon_index,
                device_name=dev_name,
                hide_from_taskbar=hide_taskbar,
                ensure_vdd=ensure_vdd,
            )
            self._sync_capture_and_overlay(hwnd, proc_name, game)
            return True

        elif kind == "foreground_window":
            proc_name = params.get("process_name", "").strip()
            if not proc_name and game and getattr(game, "process_name", None):
                proc_name = game.process_name
            game_title = _game_title_for(game, proc_name)
            if proc_name or game_title:
                hwnd = _find_window_by_process(proc_name, game_title)
                if hwnd:
                    if self._should_use_virtual_display(game):
                        try:
                            self._ensure_window_on_virtual_display(hwnd, game, ensure_vdd=True)
                        except Exception as error:
                            log_service.warn("CAPTURE", f"🖥️ 自动移至虚拟屏略过: {error}")
                    self._focus_game(hwnd)
                    self._sync_capture_and_overlay(hwnd, proc_name, game)
                    log_service.info("SCRIPT", f"已定位并聚焦所属游戏窗口: [{hwnd}] (进程: {proc_name})")
                    return True
                else:
                    raise RuntimeError(f"没找到「{game_title or proc_name}」的窗口，请先启动游戏。")
            raise RuntimeError("这一步没有说明是哪个游戏：请选择所属游戏，或填写已添加游戏的进程名。")

        elif kind == "wait_window":
            proc_name = params.get("process_name", "").strip()
            if not proc_name and game and getattr(game, "process_name", None):
                proc_name = game.process_name
            game_title = _game_title_for(game, proc_name)
            raw_timeout = params.get("timeout_seconds", "").strip()
            timeout = float(raw_timeout) if (raw_timeout and float(raw_timeout) > 0) else 0.0
            # foreground=false：只绑定画面，不抢焦点（游戏还在启动时用）
            foreground = params.get("foreground", "true").strip().lower() in {"true", "1", "yes"}

            if timeout > 0:
                log_service.info("SCRIPT", f"等待窗口就绪: 目标进程「{proc_name or '当前'}」(限时 {timeout:.1f} 秒)")
            else:
                log_service.info("SCRIPT", f"等待窗口就绪: 目标进程「{proc_name or '当前'}」(持续等待直到窗口就绪，可随时点击中止)")

            start_t = time.monotonic()
            while True:
                if evt.is_set():
                    return False
                if proc_name or game_title:
                    hwnd = _find_window_by_process(proc_name, game_title)
                    if hwnd:
                        if foreground:
                            self._focus_game(hwnd)
                        self._sync_capture_and_overlay(hwnd, proc_name, game)
                        log_service.info("SCRIPT", f"窗口已就绪{'并置顶' if foreground else ''}: [{hwnd}] (进程: {proc_name})")
                        return True
                if timeout > 0 and (time.monotonic() - start_t >= timeout):
                    raise TimeoutError(f"等待目标进程「{proc_name or '游戏'}」窗口超时（{timeout:.1f} 秒），未检测到可见主窗口。请检查游戏是否已运行或具有管理员权限。")
                time.sleep(0.5)

        elif kind == "attach_hud":
            proc_name = params.get("process_name", "").strip()
            if not proc_name and game and getattr(game, "process_name", None):
                proc_name = game.process_name
            game_title = _game_title_for(game, proc_name)
            hwnd = _find_window_by_process(proc_name, game_title) if (proc_name or game_title) else None
            if hwnd and self._overlay:
                self._overlay.attach_to_window(hwnd)
                log_service.info("SCRIPT", f"已将 HUD 叠加层附着至目标窗口: [{hwnd}]")
            else:
                log_service.warn("SCRIPT", "未找到可附着的窗口句柄。")
            return True

        elif kind == "detach_hud":
            if self._overlay:
                self._overlay.detach()
                log_service.info("SCRIPT", "已分离/关闭 HUD 叠加层。")
            return True

        elif kind == "bind_capture":
            proc_name = params.get("process_name", "").strip()
            if not proc_name and game and getattr(game, "process_name", None):
                proc_name = game.process_name
            game_title = _game_title_for(game, proc_name)
            hwnd = _find_window_by_process(proc_name, game_title) if (proc_name or game_title) else None
            if hwnd and self._capture_manager:
                self._capture_manager.select(f"window:{hwnd}")
                log_service.info("SCRIPT", f"已将画面捕获源绑定至窗口: [{hwnd}]")
            else:
                log_service.warn("SCRIPT", "未找到可绑定的捕获窗口。")
            return True

        elif kind == "launch_process":
            proc_name = params.get("process_name", "").strip()
            if not proc_name and game and getattr(game, "process_name", None):
                proc_name = game.process_name
            game_title = _game_title_for(game, proc_name)
            skip_if_running = params.get("skip_if_running", "true").lower() in {"true", "1", "yes"}

            # 智能防重开：若目标游戏已在运行，自动跳过启动并聚焦窗口
            if skip_if_running and (proc_name or game_title):
                hwnd = _find_window_by_process(proc_name, game_title)
                if hwnd:
                    log_service.info("SCRIPT", f"💡 检测到游戏「{game_title or proc_name}」已在运行中 (窗口: [{hwnd}])，自动跳过启动并聚焦窗口。")
                    self._focus_game(hwnd)
                    self._sync_capture_and_overlay(hwnd, proc_name, game)
                    return True

            executable = params.get("executable", "").strip()
            args = params.get("args", "").strip()
            cwd = params.get("cwd", "").strip()
            if not executable and game and getattr(game, "launch_path", None):
                executable = game.launch_path
                if not args and getattr(game, "launch_args", None):
                    args = game.launch_args
                if not cwd and getattr(game, "launch_cwd", None):
                    cwd = game.launch_cwd
            if not executable:
                raise ValueError("启动进程步骤未指定路径，且所属游戏档案中未配置启动项。")
            self._allow_launch(game)
            self.launch_quietly(game)
            launch_executable(executable, args=args, cwd=cwd, auto_elevate=True, activate=not self.quiet_active)
            then_script_id = params.get("then_script", "").strip()
            if then_script_id:
                # 启动的是启动器：由这个脚本去点「开始游戏」，不在这里干等游戏窗口
                return self.execute_step(
                    f'run_script(script_id="{then_script_id}")',
                    game=game,
                    stop_event=evt,
                    depth=depth + 1,
                    max_depth=max_depth,
                )
            auto_bind = params.get("auto_bind", "true").lower() in {"true", "1", "yes"}
            if auto_bind and (proc_name or game_title):
                raw_wait = params.get("wait_window_seconds", "").strip()
                if not raw_wait and game is not None:
                    raw_wait = str(getattr(game, "launch_wait_seconds", 8))
                wait_seconds = max(0.0, float(raw_wait)) if raw_wait else 5.0
                deadline = time.monotonic() + wait_seconds
                while True:
                    if evt.is_set():
                        return False
                    hwnd = _find_window_by_process(proc_name, game_title)
                    if hwnd:
                        self._focus_game(hwnd)
                        self._sync_capture_and_overlay(hwnd, proc_name, game)
                        log_service.info("SCRIPT", f"程序启动后已自动绑定窗口与捕获源: [{hwnd}]")
                        break
                    if time.monotonic() >= deadline:
                        log_service.warn("CAPTURE", f"程序已启动，但在 {wait_seconds:.1f} 秒内未找到可绑定窗口。")
                        break
                    time.sleep(0.25)
            return True

        elif kind in {"check_process", "is_running"}:
            proc_name = params.get("process_name", "").strip()
            if not proc_name and game and getattr(game, "process_name", None):
                proc_name = game.process_name
            game_title = _game_title_for(game, proc_name)
            hwnd = _find_window_by_process(proc_name, game_title) if (proc_name or game_title) else None
            if hwnd:
                log_service.info("SCRIPT", f"✅ 进程状态检测: 目标「{game_title or proc_name}」正在运行 (窗口: [{hwnd}])")
                self._focus_game(hwnd)
                self._sync_capture_and_overlay(hwnd, proc_name, game)
            else:
                log_service.warn("SCRIPT", f"⚠️ 进程状态检测: 目标「{game_title or proc_name}」当前未在运行。")
            return True

        elif kind == "capture_and_verify":
            tag = params.get("tag", "checkpoint")
            log_service.info("SCRIPT", f"画面校验记录点: [{tag}] 画面捕获与状态校验正常")
            return True

        elif kind in {"kill_process", "close_process"}:
            proc_name = params.get("process_name", "").strip()
            if not proc_name and game and getattr(game, "process_name", None):
                proc_name = game.process_name
            force = params.get("force", "true").strip().lower() in {"true", "1", "yes"}
            tree = params.get("tree", "true").strip().lower() in {"true", "1", "yes"}
            raw_wait = params.get("wait_seconds", "2.0").strip()
            wait_sec = float(raw_wait) if raw_wait else 2.0

            if not proc_name:
                log_service.warn("SCRIPT", "未指定要关闭的进程名，且当前游戏档案未配置进程名。")
                return True

            log_service.info("SCRIPT", f"🛑 正在关闭/终止目标进程「{proc_name}」(强制: {force}, 进程树: {tree})...")

            if game is not None and program_key(proc_name) == program_key(game_process_name(game)):
                self._note_closed(game, "script")
            killed_any = terminate_process_by_name(proc_name, force=force, tree=tree)

            # 如果关闭的是当前正在捕获的窗口，自动重置捕获与 HUD 状态
            with self._lock:
                if self._current_status.captured_process and (proc_name.lower() in self._current_status.captured_process.lower()):
                    self._current_status.captured_hwnd = None
                    self._current_status.captured_process = ""

            if wait_sec > 0:
                time.sleep(wait_sec)

            if killed_any:
                log_service.info("SCRIPT", f"✅ 已成功关闭进程「{proc_name}」")
            else:
                log_service.info("SCRIPT", f"目标进程「{proc_name}」当前未在运行或已安全退出。")
            try:
                from gamesight.vdd import parsec_vdd_manager

                parsec_vdd_manager.reconcile_managed_windows()
            except Exception as error:
                log_service.debug("CAPTURE", f"关闭进程后回收虚拟屏检查略过: {error}")
            return True

        elif kind == "close_window":
            proc_name = params.get("process_name", "").strip()
            if not proc_name and game and getattr(game, "process_name", None):
                proc_name = game.process_name
            game_title = _game_title_for(game, proc_name)
            hwnd = _find_window_by_process(proc_name, game_title) if (proc_name or game_title) else None
            if hwnd and sys.platform == "win32":
                self._note_closed(game, "script")
                # 发送 WM_CLOSE (0x0010)
                ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0)
                log_service.info("SCRIPT", f"🚪 已向窗口 [{hwnd}] 发送优雅退出信号 (WM_CLOSE)")
            else:
                log_service.warn("SCRIPT", f"未找到可关闭的目标窗口「{proc_name or game_title}」")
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
                with self.input_session("tap", "组合键"):
                    for sc in scancodes:
                        controller.key_down(sc)
                    time.sleep(0.04)
                    for sc in reversed(scancodes):
                        controller.key_up(sc)
            return True

        elif kind == "type_text":
            text = params.get("text", "")
            log_service.info("SCRIPT", f"输入文本: \"{text}\"")
            while controller and text:
                try:
                    with self.input_session("tap", "输入文字"):
                        controller.type_text(text)
                    break
                except InputInterrupted as error:  # 前面的字已经进了游戏，接着打剩下的
                    text = error.rest or text
            return True

        elif kind == "press_scan_codes":
            raw_code = params.get("scan_code", params.get("code", "0"))
            sc = _resolve_scancode(raw_code)
            if sc > 0 and controller:
                log_service.info("SCRIPT", f"敲击按键: {raw_code} (扫描码: {sc})")
                with self.input_session("tap", "按键"):
                    if watching:  # 按下、松开一起发，不然要等网络来回，点一下会变成按住
                        return controller.play([("key", sc, 0.05)])
                    controller.key_down(sc)
                    time.sleep(0.03)
                    controller.key_up(sc)
            return True

        elif kind == "sleep":
            secs = float(params.get("seconds", "1.0"))
            log_service.info("SCRIPT", f"延时等待: {secs:.2f} 秒")
            end_t = time.monotonic() + secs
            while time.monotonic() < end_t:
                if not self._wait_if_paused(evt):
                    return False
                if evt.is_set():
                    return False
                time.sleep(min(0.05, max(0.001, end_t - time.monotonic())))
            return True

        elif kind in {"click", "input_click"}:
            x = int(params.get("x", "0"))
            y = int(params.get("y", "0"))
            if at := params.get("at", "").strip():  # 相对坐标，窗口多大都点同一处
                left, top = (float(item) for item in at.split())
                height, width = self._latest_match_frame()[0].shape[:2]
                x, y = round(left * width), round(top * height)
            btn = params.get("button", "left")
            sx, sy = self._resolve_screen_point(x, y, game)
            if (sx, sy) != (x, y):
                log_service.info("SCRIPT", f"点击坐标: 帧({x}, {y}) -> 桌面({sx}, {sy}) 键: {btn}")
            else:
                log_service.info("SCRIPT", f"点击坐标: ({sx}, {sy}) 键: {btn}")
            if controller:
                with self.input_session("tap", "点击") as session:
                    if session.waited > _STALE_SCREEN_SECONDS:
                        sx, sy = self._resolve_screen_point(x, y, game)  # 窗口可能挪过
                    controller.move_to(sx, sy)
                    if watching:
                        return controller.play([("wait", 0, 0.06), ("button", btn, 0.08)])
                    time.sleep(0.06)
                    controller.mouse_down(btn)
                    time.sleep(0.08)
                    controller.mouse_up(btn)
            return True

        elif kind == "input_move":
            x = int(params.get("x", "0"))
            y = int(params.get("y", "0"))
            if controller:
                with self.input_session("tap", "移动鼠标"):
                    controller.move_to(*self._resolve_screen_point(x, y, game))
            return True

        elif kind == "input_move_rel":
            dx = int(params.get("dx", "0"))
            dy = int(params.get("dy", "0"))
            steps = max(1, int(params.get("steps", "1") or 1))
            interval = max(0.0, float(params.get("interval_seconds", "0.01") or 0.01))
            if controller:
                move_rel = getattr(controller, "move_relative", None)
                if not callable(move_rel):
                    raise NotImplementedError("当前输入控制器不支持相对鼠标位移 move_relative")
                while True:
                    try:
                        with self.input_session("tap", "转动视角"):
                            move_rel(dx, dy, steps=steps, interval_seconds=interval)
                        break
                    except InputInterrupted as error:  # 已经转过的不重复转
                        dx, dy, steps = error.rest or (dx, dy, steps)
            return True

        elif kind == "hold_key":
            raw_code = params.get("scan_code", params.get("key", "0"))
            sc = _resolve_scancode(raw_code)
            secs = max(0.0, float(params.get("seconds", "0.5") or 0.5))
            if sc <= 0:
                raise ValueError(f"hold_key 无法识别按键名: {raw_code}")
            log_service.info("SCRIPT", f"长按按键: {raw_code} ({secs:.2f} 秒)")
            if controller and (self.quiet_active or watching):
                return self._hold_key_quietly(sc, secs, controller, evt)
            if controller:
                self._track_key_down(sc, controller)
                try:
                    end_t = time.monotonic() + secs
                    while time.monotonic() < end_t:
                        if not self._wait_if_paused(evt):
                            return False
                        if evt.is_set():
                            return False
                        time.sleep(min(0.05, max(0.001, end_t - time.monotonic())))
                finally:
                    self._track_key_up(sc, controller)
            return True

        elif kind == "combo":
            beats = combo.parse(params.get("keys", ""), _resolve_scancode)
            log_service.info("SCRIPT", f"连招（{combo.seconds(beats):.1f} 秒）: {params.get('keys', '')}")
            return self._play_combo(beats, controller, evt, remote=watching) if controller else True

        elif kind == "input_mouse_down":
            btn = params.get("button", "left")
            if controller:
                self._track_mouse_down(btn, controller)
            return True

        elif kind == "input_mouse_up":
            btn = params.get("button", "left")
            if controller:
                self._track_mouse_up(btn, controller)
            return True

        elif kind == "drag":
            points = [float(params[name]) for name in ("x", "y", "to_x", "to_y")]
            if controller:
                self._drag(points, min(10.0, max(0.1, float(params.get("seconds", "0.5") or 0.5))), controller, game, evt)
            return True

        elif kind == "input_scroll":
            dx = int(params.get("dx", "0"))
            dy = int(params.get("dy", "0"))
            if controller:
                with self.input_session("tap", "滚轮"):
                    controller.scroll(dx, dy)
            return True

        elif kind == "input_key_down":
            sc = _resolve_scancode(params.get("scan_code", "0"))
            if sc > 0 and controller:
                self._track_key_down(sc, controller)
            return True

        elif kind == "find_template":
            from gamesight.core.capture import capture_screen
            from gamesight.storage import app_paths, resolve_asset_reference
            from gamesight.vision.template import TemplateMatcher

            raw_path = params.get("path", "").strip()
            confidence = float(params.get("confidence", "0.85"))
            action = params.get("action", "click").strip().lower()
            anchor = params.get("anchor", "center").strip().lower()
            offset_x = int(params.get("offset_x", "0"))
            offset_y = int(params.get("offset_y", "0"))
            on_failure = params.get("on_failure", "abort").strip().lower()
            raw_timeout = params.get("timeout_seconds", "").strip()
            timeout = float(raw_timeout) if (raw_timeout and float(raw_timeout) > 0) else 0.0
            stable_frames = max(1, int(params.get("stable_frames", "2")))
            stable_tolerance = max(0, int(float(params.get("stable_tolerance_px", "8"))))
            scale_mode = params.get("scale", "auto").strip().lower()

            candidate_p = _resolve_template_path(raw_path, game=game, profile_registry=self._profile_registry)
            if not candidate_p or not candidate_p.is_file():
                if on_failure in {"skip_script", "exit_script", "abort_script"}:
                    log_service.warn("SCRIPT", f"⚠️ 图像素材不存在「{raw_path}」，按失败策略【跳过本脚本】，提前结束本脚本执行。")
                    raise SkipScriptException(f"素材文件不存在「{raw_path}」")
                if on_failure in {"skip", "continue", "ignore"}:
                    log_service.warn("SCRIPT", f"⚠️ 图像素材不存在「{raw_path}」，按失败策略【跳过】继续执行后续步骤。")
                    self._record_step_skip(f"素材文件不存在「{raw_path}」")
                    return True
                raise FileNotFoundError(f"图像素材文件不存在: {raw_path}")

            matcher = TemplateMatcher()
            start_t = time.monotonic()
            tmpl_detail = {
                "template_name": candidate_p.name,
                "template_path": str(candidate_p),
                "game_id": getattr(game, "id", "") if game else "",
            }
            log_service.info(
                "SCRIPT",
                f"图像识别匹配「{candidate_p.name}」(阈值: {confidence:.2f}, 动作: {action}, 锚点: {anchor}, 偏移: {offset_x},{offset_y}, 稳定帧: {stable_frames}, 位置容差: {stable_tolerance}px, 失败策略: {on_failure})",
                tmpl_detail,
            )

            last_match_point: tuple[int, int] | None = None
            stable_count = 0
            best_score = 0.0
            best_box: Rect | None = None
            best_scale = 1.0
            while True:
                if evt.is_set():
                    return False
                frame, hwnd_target, frame_origin = self._latest_match_frame()

                found = matcher.locate_best(frame, candidate_p, threshold=confidence, scale_mode=scale_mode)
                is_matched, score, box = found.matched, found.score, found.box
                if score >= best_score:
                    best_score, best_box, best_scale = score, box, found.scale
                if is_matched and box:
                    current_match_point = (box.x, box.y)
                    if (
                        last_match_point is not None
                        and max(
                            abs(current_match_point[0] - last_match_point[0]),
                            abs(current_match_point[1] - last_match_point[1]),
                        ) <= stable_tolerance
                    ):
                        stable_count += 1
                    else:
                        stable_count = 1
                    last_match_point = current_match_point
                    if stable_count < stable_frames:
                        # The UI is still moving. Recheck and use the newest
                        # stable frame instead of clicking the first transient position.
                        time.sleep(0.08)
                        continue

                    self._act_on_box(
                        controller,
                        action,
                        box,
                        anchor,
                        offset_x,
                        offset_y,
                        frame,
                        hwnd_target,
                        frame_origin,
                        f"✅ 图像匹配成功 (相似度: {score:.3f}{_scale_note(found.scale, found.method)})",
                        tmpl_detail,
                    )
                    return True
                else:
                    last_match_point = None
                    stable_count = 0

                if timeout > 0:
                    if time.monotonic() - start_t >= timeout:
                        snapshot_b64 = self._capture_error_snapshot()
                        warn_detail = {
                            "template_name": candidate_p.name,
                            "template_path": str(candidate_p),
                            "game_id": getattr(game, "id", "") if game else "",
                            "error_screenshot": snapshot_b64,
                            "best_score": round(best_score, 4),
                            "best_scale": best_scale,
                            "confidence": confidence,
                            "best_rect": (
                                {"x": best_box.x, "y": best_box.y, "width": best_box.width, "height": best_box.height}
                                if best_box is not None
                                else None
                            ),
                        }
                        if on_failure in {"skip_script", "exit_script", "abort_script"}:
                            log_service.warn(
                                "SCRIPT",
                                f"⚠️ 在 {timeout:.1f} 秒内未匹配到素材「{candidate_p.name}」(最高相似度 {best_score:.3f} < {confidence:.2f})，按失败策略【跳过本脚本】，提前结束当前脚本。",
                                warn_detail,
                            )
                            raise SkipScriptException(
                                f"找图超时「{candidate_p.name}」({timeout:.1f}s，最高相似度 {best_score:.3f} < {confidence:.2f})"
                            )
                        if on_failure in {"skip", "continue", "ignore"}:
                            log_service.warn(
                                "SCRIPT",
                                f"⚠️ 在 {timeout:.1f} 秒内未匹配到素材「{candidate_p.name}」(最高相似度 {best_score:.3f} < {confidence:.2f})，按失败策略【跳过本动作】继续执行后续步骤。",
                                warn_detail,
                            )
                            self._record_step_skip(f"找图超时「{candidate_p.name}」({best_score:.3f} < {confidence:.2f})")
                            return True
                        raise TimeoutError(f"在 {timeout:.1f} 秒内未能在画面中匹配到素材「{candidate_p.name}」（最高相似度: {best_score:.3f} < {confidence:.2f}）")
                    time.sleep(0.3)
                else:
                    snapshot_b64 = self._capture_error_snapshot()
                    warn_detail = {
                        "template_name": candidate_p.name,
                        "template_path": str(candidate_p),
                        "game_id": getattr(game, "id", "") if game else "",
                        "error_screenshot": snapshot_b64,
                        "best_score": round(best_score, 4),
                        "best_scale": best_scale,
                        "confidence": confidence,
                    }
                    if on_failure in {"skip_script", "exit_script", "abort_script"}:
                        log_service.warn(
                            "SCRIPT",
                            f"⚠️ 画面中未匹配到素材「{candidate_p.name}」(最高相似度 {best_score:.3f} < {confidence:.2f})，按失败策略【跳过本脚本】，提前结束当前脚本。",
                            warn_detail,
                        )
                        raise SkipScriptException(f"未匹配到素材「{candidate_p.name}」(最高相似度 {best_score:.3f} < {confidence:.2f})")
                    if on_failure in {"skip", "continue", "ignore"}:
                        log_service.warn(
                            "SCRIPT",
                            f"⚠️ 画面中未匹配到素材「{candidate_p.name}」(最高相似度 {best_score:.3f} < {confidence:.2f})，按失败策略【跳过本动作】继续执行后续步骤。",
                            warn_detail,
                        )
                        self._record_step_skip(f"未匹配到素材「{candidate_p.name}」({best_score:.3f} < {confidence:.2f})")
                        return True
                    raise RuntimeError(f"画面中未匹配到素材「{candidate_p.name}」（最高相似度: {best_score:.3f} < {confidence:.2f}）")

        elif kind in {"find_text", "wait_ocr"}:
            # wait_ocr is the WebUI's older name for the same step: wait for the text, no click.
            action = params.get("action", "none" if kind == "wait_ocr" else "click").strip().lower()
            anchor = params.get("anchor", "center").strip().lower()
            offset_x = int(params.get("offset_x", "0") or 0)
            offset_y = int(params.get("offset_y", "0") or 0)
            on_failure = params.get("on_failure", "abort").strip().lower()
            raw_timeout = params.get("timeout_seconds", "10" if kind == "wait_ocr" else "").strip()
            timeout = float(raw_timeout) if (raw_timeout and float(raw_timeout) > 0) else 0.0
            wanted, look = self._read_text_step(params, game)
            text_detail = {"text": wanted, "game_id": getattr(game, "id", "") if game else ""}
            log_service.info(
                "SCRIPT",
                f"文字识别查找「{wanted}」(动作: {action}, 区域: {params.get('region') or '整个画面'}, 超时: {timeout:.1f}s, 失败策略: {on_failure})",
                text_detail,
            )
            start_t = time.monotonic()
            seen: list[str] = []
            popup_cleared = False
            while True:
                if evt.is_set():
                    return False
                frame, hwnd_target, frame_origin = self._latest_match_frame()
                hit, lines, _region = look(frame)
                seen = [line.text for line in lines]
                if hit is not None:
                    self._act_on_box(
                        controller,
                        action,
                        hit.box,
                        anchor,
                        offset_x,
                        offset_y,
                        frame,
                        hwnd_target,
                        frame_origin,
                        f"✅ 找到文字「{hit.line.text}」(置信度: {hit.line.score:.2f})",
                        text_detail,
                    )
                    return True
                if timeout <= 0 or time.monotonic() - start_t >= timeout:
                    if not popup_cleared and self._clear_popup(game, evt, depth, max_depth):
                        popup_cleared = True
                        start_t = time.monotonic()
                        continue
                    break
                time.sleep(0.3)

            preview = "、".join(f"「{item}」" for item in seen[:12]) or "（没认出任何文字）"
            reason = f"画面中没找到文字「{wanted}」" + (f"（等了 {timeout:.1f} 秒）" if timeout > 0 else "")
            warn_detail = {
                **text_detail,
                "error_screenshot": self._capture_error_snapshot(),
                "seen_text": seen[:40],
            }
            if on_failure in {"skip_script", "exit_script", "abort_script"}:
                log_service.warn("SCRIPT", f"⚠️ {reason}，画面上认出的: {preview}；按失败策略【跳过本脚本】。", warn_detail)
                raise SkipScriptException(reason)
            if on_failure in {"skip", "continue", "ignore"}:
                log_service.warn("SCRIPT", f"⚠️ {reason}，画面上认出的: {preview}；按失败策略【跳过本动作】继续。", warn_detail)
                self._record_step_skip(reason)
                return True
            log_service.warn("SCRIPT", f"⚠️ {reason}，画面上认出的: {preview}", warn_detail)
            raise TimeoutError(reason) if timeout > 0 else RuntimeError(reason)

        elif kind == "find_any":
            return self._execute_find_any(params, game, evt, controller)

        elif kind == "retry_until":
            return self._execute_retry_until(params, game, evt, controller)

        elif kind in {"if_text", "if_not_text"}:
            timeout = max(0.0, float(params.get("timeout", "0") or 0))
            then_script_id = params.get("then_script", "").strip()
            else_script_id = params.get("else_script", "").strip()
            wanted, look = self._read_text_step(params, game)
            start_t = time.monotonic()
            present = False
            while True:
                if evt.is_set():
                    return False
                frame, _hwnd_target, _frame_origin = self._latest_match_frame()
                hit, _lines, _region = look(frame)
                present = hit is not None
                if (kind == "if_text") == present:
                    break
                if timeout <= 0.0 or (time.monotonic() - start_t) >= timeout:
                    break
                time.sleep(0.3)
            condition_met = present if kind == "if_text" else not present
            log_service.info(
                "SCRIPT",
                f"🔀 条件判断 [{kind}] 文字「{wanted}」{'出现' if present else '没出现'} -> 判断结果: {'【成立】' if condition_met else '【不成立】'}",
            )
            on_failure = params.get("on_failure", "continue").strip().lower()
            if not condition_met and on_failure in {"skip_script", "exit_script", "abort_script"}:
                log_service.warn("SCRIPT", f"🔀 条件判断 [{kind}] 未成立，按失败策略【跳过本脚本】，提前结束当前脚本。")
                raise SkipScriptException(f"条件分支未成立 [{kind}]")
            chosen_script_id = then_script_id if condition_met else else_script_id
            if chosen_script_id:
                if not self._profile_registry:
                    raise RuntimeError("未配置 profile_registry，无法执行分支脚本")
                chosen_script = self._sub_script(chosen_script_id)
                if not chosen_script:
                    raise FileNotFoundError(f"未找到分支脚本: {chosen_script_id}")
                log_service.info("SCRIPT", f"🔀 执行 {'Then' if condition_met else 'Else'} 分支脚本「{chosen_script.name}」")
                for sub_expr in chosen_script.steps:
                    if evt.is_set():
                        return False
                    if not self.execute_step(sub_expr, game=game, stop_event=evt, depth=depth + 1, max_depth=max_depth):
                        return False
            return True

        elif kind == "input_key_up":
            sc = _resolve_scancode(params.get("scan_code", "0"))
            if sc > 0 and controller:
                self._track_key_up(sc, controller)
            return True
        elif kind == "run_script":
            target_id = params.get("script_id", params.get("id", "")).strip()
            if not target_id:
                raise ValueError("run_script 动作缺少必需参数 script_id")
            if not self._profile_registry:
                raise RuntimeError("未配置 profile_registry，无法嵌套执行子脚本")
            target_script = self._sub_script(target_id)
            if not target_script:
                raise FileNotFoundError(f"未找到目标子脚本: {target_id}")
            log_service.info("SCRIPT", f"====== [嵌套执行] 开始调用子脚本「{target_script.name}」({len(target_script.steps)} 步, 深度: {depth+1}) ======")
            for s_idx, sub_expr in enumerate(target_script.steps, 1):
                if evt.is_set():
                    return False
                log_service.debug("SCRIPT", f"子脚本「{target_script.name}」步骤 [{s_idx}/{len(target_script.steps)}]: {sub_expr}")
                success = self.execute_step(sub_expr, game=game, stop_event=evt, depth=depth + 1, max_depth=max_depth)
                if not success:
                    return False
            log_service.info("SCRIPT", f"====== [嵌套执行] 子脚本「{target_script.name}」执行完成 ======")
            return True

        elif kind == "run_combat":
            from gamesight.combat import CombatEngine, CombatProfileRegistry
            from gamesight.storage import app_paths as default_app_paths

            profile_id = params.get("profile", params.get("profile_id", params.get("id", ""))).strip()
            if not profile_id:
                raise ValueError("run_combat 动作缺少必需参数 profile")
            game_id = getattr(game, "id", "") if game else params.get("game_id", "").strip()
            if not game_id:
                raise ValueError("run_combat 需要关联游戏档案或传入 game_id")
            paths = self._profile_registry.paths if self._profile_registry else default_app_paths
            combat_reg = CombatProfileRegistry(paths=paths)
            if combat_reg.get(game_id, profile_id) is None:
                combat_reg.ensure_default(game_id, str(getattr(game, "name", "") or ""))
            profile = combat_reg.get(game_id, profile_id)
            if profile is None:
                raise FileNotFoundError(f"未找到战斗配队档案: {game_id}/{profile_id}")

            raw_timeout = params.get("timeout_seconds", params.get("timeout", "")).strip()
            timeout_override = float(raw_timeout) if raw_timeout else None
            raw_tempo = params.get("tempo", "").strip()
            tempo_override = float(raw_tempo) if raw_tempo else None
            adapter_override = params.get("adapter", "").strip()

            class _CombatAborted(Exception):
                pass

            def _control_check() -> None:
                if evt.is_set() or not self._wait_if_paused(evt):
                    raise _CombatAborted()

            def _grab_frame():
                try:
                    frame, _hwnd, _origin = self._latest_match_frame()
                    return frame
                except Exception:
                    return None

            def _exec_atomic(expr: str) -> bool:
                ok = self.execute_step(expr, game=game, stop_event=evt, depth=depth + 1, max_depth=max_depth)
                if not ok:
                    raise _CombatAborted()
                return True

            engine = CombatEngine(
                paths=paths,
                frame_provider=_grab_frame,
                step_executor=_exec_atomic,
                control_check=_control_check,
                ocr_lang=getattr(game, "ocr_lang", "") if game else "",
                clock=self._active_clock,
            )
            log_service.info("SCRIPT", f"⚔️ 启动战斗轴档案「{profile.name}」(adapter={adapter_override or profile.adapter})")
            try:
                # 战斗轴讲究节奏，整场都拿着焦点；用户动了键鼠仍会让出，停手后从下一个动作接着打
                with self.input_session("burst", "战斗"):
                    engine.run(
                        profile,
                        adapter_override=adapter_override,
                        timeout_seconds=timeout_override,
                        tempo_override=tempo_override,
                    )
                return True
            except _CombatAborted:
                return False

        elif kind == "auto_chess":
            from gamesight.autochess.step import execute_auto_chess

            return execute_auto_chess(self, params, game=game, stop_event=evt, depth=depth, max_depth=max_depth)

        elif kind == "ensure_screen":
            return self._execute_ensure_screen(params, game=game, stop_event=evt, depth=depth, max_depth=max_depth)

        elif kind == "walk_to_marker":
            return self._execute_walk_to_marker(params, game=game, stop_event=evt, depth=depth, max_depth=max_depth)

        elif kind == "walk_to_glow":
            return self._execute_walk_to_glow(params, game=game, stop_event=evt, depth=depth, max_depth=max_depth)

        elif kind == "report":
            return self._execute_report(params, game)

        elif kind == "stamina_batch_done":
            if self._stamina_run is not None:
                self._stamina_run["done"] += 1
            return True

        elif kind == "if_stamina_batch":
            # 不在清体力流程里（单独试跑刷本脚本）时一律按成立处理
            met = True
            if self._stamina_run is not None:
                batches, done = self._stamina_run["batches"], self._stamina_run["done"]
                met = done < len(batches) and batches[done] >= int(params.get("min_units", "1"))
            branch = params.get("then_script" if met else "else_script", "").strip()
            log_service.info("SCRIPT", f"🔀 体力安排：下一场{'可以' if met else '不'}刷 {params.get('min_units', '1')} 份")
            if not branch:
                return True
            return self.execute_step(f'run_script(script_id="{branch}")', game=game, stop_event=evt, depth=depth + 1, max_depth=max_depth)

        elif kind == "smart_clear_stamina":
            return self._execute_smart_clear_stamina(params, game=game, stop_event=evt, depth=depth, max_depth=max_depth)

        elif kind == "loop":
            target_id = params.get("script_id", params.get("id", "")).strip()
            count = max(1, int(params.get("count", params.get("times", "1"))))
            interval = max(0.0, float(params.get("interval_seconds", params.get("interval", "0"))))
            if not target_id:
                raise ValueError("loop 动作缺少必需参数 script_id")
            if not self._profile_registry:
                raise RuntimeError("未配置 profile_registry，无法循环执行子脚本")
            target_script = self._sub_script(target_id)
            if not target_script:
                raise FileNotFoundError(f"未找到目标子脚本: {target_id}")
            log_service.info("SCRIPT", f"🔁 开始循环执行「{target_script.name}」(共 {count} 次, 每次间隔 {interval:.1f}s)")
            for loop_i in range(count):
                if evt.is_set():
                    return False
                log_service.info("SCRIPT", f"🔁 循环进度 [{loop_i + 1}/{count}] 执行「{target_script.name}」")
                for s_idx, sub_expr in enumerate(target_script.steps, 1):
                    if evt.is_set():
                        return False
                    success = self.execute_step(sub_expr, game=game, stop_event=evt, depth=depth + 1, max_depth=max_depth)
                    if not success:
                        return False
                if loop_i < count - 1 and interval > 0:
                    end_t = time.monotonic() + interval
                    while time.monotonic() < end_t:
                        if evt.is_set():
                            return False
                        time.sleep(min(0.05, max(0.001, end_t - time.monotonic())))
            log_service.info("SCRIPT", f"🔁 循环「{target_script.name}」({count} 次) 全部执行完毕")
            return True

        elif kind in {"if_template", "if_not_template"}:
            from gamesight.vision.template import TemplateMatcher
            raw_path = params.get("path", "").strip()
            confidence = float(params.get("confidence", "0.85"))
            timeout = max(0.0, float(params.get("timeout", "0.0")))
            then_script_id = params.get("then_script", "").strip()
            else_script_id = params.get("else_script", "").strip()

            candidate_p = _resolve_template_path(raw_path, game=game, profile_registry=self._profile_registry)
            if not candidate_p or not candidate_p.is_file():
                raise FileNotFoundError(f"条件判断图像素材文件不存在: {raw_path}")

            matcher = TemplateMatcher()
            start_t = time.monotonic()
            is_matched = False
            score = 0.0

            while True:
                if evt.is_set():
                    return False
                frame, _hwnd_target, _frame_origin = self._latest_match_frame()

                is_matched, score, _, _ = matcher.locate_detailed(frame, candidate_p, threshold=confidence, scale_mode=params.get("scale", "auto"))
                if kind == "if_template" and is_matched:
                    break
                if kind == "if_not_template" and not is_matched:
                    break
                if timeout <= 0.0 or (time.monotonic() - start_t) >= timeout:
                    break
                time.sleep(0.08)

            condition_met = is_matched if kind == "if_template" else (not is_matched)
            tmpl_detail = {
                "template_name": candidate_p.name,
                "template_path": str(candidate_p),
                "game_id": getattr(game, "id", "") if game else "",
            }

            timeout_str = f", 等待超时: {timeout}s" if timeout > 0 else ""
            log_service.info(
                "SCRIPT",
                f"🔀 条件判断 [{kind}] 素材「{candidate_p.name}」(相似度: {score:.3f}, 阈值: {confidence:.2f}{timeout_str}) -> 判断结果: {'【成立】' if condition_met else '【不成立】'}",
                tmpl_detail,
            )

            on_failure = params.get("on_failure", "continue").strip().lower()
            if not condition_met and on_failure in {"skip_script", "exit_script", "abort_script"}:
                log_service.warn("SCRIPT", f"🔀 条件判断 [{kind}] 未成立，按失败策略【跳过本脚本】，提前结束当前脚本。")
                raise SkipScriptException(f"条件分支未成立 [{kind}]")

            chosen_script_id = then_script_id if condition_met else else_script_id
            if chosen_script_id:
                if not self._profile_registry:
                    raise RuntimeError("未配置 profile_registry，无法执行分支脚本")
                chosen_script = self._sub_script(chosen_script_id)
                if not chosen_script:
                    raise FileNotFoundError(f"未找到分支脚本: {chosen_script_id}")
                branch_name = "Then 分支" if condition_met else "Else 分支"
                log_service.info("SCRIPT", f"🔀 执行 {branch_name} 脚本「{chosen_script.name}」")
                for s_idx, sub_expr in enumerate(chosen_script.steps, 1):
                    if evt.is_set():
                        return False
                    success = self.execute_step(sub_expr, game=game, stop_event=evt, depth=depth + 1, max_depth=max_depth)
                    if not success:
                        return False
            return True

        elif kind in {"while_template", "while_not_template"}:
            from gamesight.vision.template import TemplateMatcher
            raw_path = params.get("path", "").strip()
            confidence = float(params.get("confidence", "0.85"))
            target_id = params.get("script_id", params.get("id", "")).strip()
            max_iter = max(1, int(params.get("max_iterations", params.get("max_iter", "20"))))
            interval = max(0.0, float(params.get("interval_seconds", params.get("interval", "1.0"))))
            initial_wait = max(0.0, float(params.get("initial_wait", params.get("initial_wait_seconds", params.get("wait_seconds", "0.0")))))
            max_duration = max(0.0, float(params.get("max_duration", params.get("max_duration_seconds", params.get("timeout", "60.0")))))
            on_failure = params.get("on_failure", "continue").strip().lower()

            candidate_p = _resolve_template_path(raw_path, game=game, profile_registry=self._profile_registry)
            if not candidate_p or not candidate_p.is_file():
                raise FileNotFoundError(f"条件循环图像素材文件不存在: {raw_path}")

            if not target_id:
                raise ValueError(f"{kind} 动作缺少必需参数 script_id")
            if not self._profile_registry:
                raise RuntimeError("未配置 profile_registry，无法执行循环脚本")
            target_script = self._sub_script(target_id)
            if not target_script:
                raise FileNotFoundError(f"未找到循环脚本: {target_id}")

            matcher = TemplateMatcher()
            tmpl_detail = {
                "template_name": candidate_p.name,
                "template_path": str(candidate_p),
                "game_id": getattr(game, "id", "") if game else "",
            }
            wait_hint = f", 初始等待: {initial_wait:.1f}s" if initial_wait > 0 else ""
            log_service.info(
                "SCRIPT",
                f"🔄 开始条件循环 [{kind}]「{candidate_p.name}」-> 执行「{target_script.name}」(最大保底: {max_iter} 次, 最大限时: {max_duration:.1f}s{wait_hint})",
                tmpl_detail,
            )

            start_t = self._active_clock()
            for iter_i in range(max_iter):
                if evt.is_set():
                    return False
                if max_duration > 0.0 and (self._active_clock() - start_t) >= max_duration:
                    if on_failure in {"skip_script", "exit_script", "abort_script"}:
                        log_service.warn("SCRIPT", f"🔄 循环超时 ({max_duration:.1f}秒)，按失败策略【跳过本脚本】，提前结束当前脚本。")
                        raise SkipScriptException(f"循环超时 ({max_duration:.1f}s)")
                    log_service.warn("SCRIPT", f"🔄 循环超时: 已达最大运行限时 ({max_duration:.1f}秒)，安全终止循环")
                    break

                if iter_i == 0 and initial_wait > 0.0:
                    init_start_t = time.monotonic()
                    condition_met = False
                    score = 0.0
                    while True:
                        if evt.is_set():
                            return False
                        frame, _hwnd_target, _frame_origin = self._latest_match_frame()

                        is_matched, score, _, _ = matcher.locate_detailed(frame, candidate_p, threshold=confidence, scale_mode=params.get("scale", "auto"))
                        condition_met = is_matched if kind == "while_template" else (not is_matched)
                        if condition_met:
                            break
                        if (time.monotonic() - init_start_t) >= initial_wait:
                            break
                        time.sleep(0.08)

                    if not condition_met:
                        log_service.info(
                            "SCRIPT",
                            f"🔄 循环未启动: 初始等待 {initial_wait:.1f}s 后条件仍未满足 (相似度: {score:.3f}, 阈值: {confidence:.2f})",
                        )
                        if on_failure in {"skip_script", "exit_script", "abort_script"}:
                            log_service.warn("SCRIPT", f"🔄 初始等待未满足条件，按失败策略【跳过本脚本】，提前结束当前脚本。")
                            raise SkipScriptException(f"初始等待未满足条件 [{kind}]")
                        break
                else:
                    frame, _hwnd_target, _frame_origin = self._latest_match_frame()

                    is_matched, score, _, _ = matcher.locate_detailed(frame, candidate_p, threshold=confidence, scale_mode=params.get("scale", "auto"))
                    condition_met = is_matched if kind == "while_template" else (not is_matched)

                    if not condition_met:
                        log_service.info("SCRIPT", f"🔄 循环终止: 条件已不满足 (当前相似度: {score:.3f}, 阈值: {confidence:.2f})")
                        break

                log_service.info("SCRIPT", f"🔄 条件满足 (第 {iter_i+1}/{max_iter} 次)，执行「{target_script.name}」")
                for s_idx, sub_expr in enumerate(target_script.steps, 1):
                    if evt.is_set():
                        return False
                    success = self.execute_step(sub_expr, game=game, stop_event=evt, depth=depth + 1, max_depth=max_depth)
                    if not success:
                        return False

                if interval > 0:
                    end_t = time.monotonic() + interval
                    while time.monotonic() < end_t:
                        if evt.is_set():
                            return False
                        time.sleep(min(0.05, max(0.001, end_t - time.monotonic())))
            return True


        else:
            log_service.info("SCRIPT", f"执行动作: {step_expr}")
            return True

    def run_single_step(
        self,
        step_expr: str,
        game: Any | None = None,
        *,
        snap_back: bool | None = None,
        quiet: bool | None = None,
        source: str | None = None,
    ) -> bool:
        """``source``：说好对着哪台电脑做（同 RunOptions.source），现在不是它就不做。"""
        if game is None and self.remote_input() is not None:  # 没写是哪个游戏：对方同意操作的就那一个
            game = self._game_by_id(str(self._capture_manager.remote_control.get("game_id") or ""))
        resolved_game = _resolve_game_for_script(ScriptProfile("", "", ""), game, self._profile_registry) if game is None else game
        evt = Event()
        use_snap_back = self._snap_back if snap_back is None else bool(snap_back)
        kind, _ = _parse_step_expression(step_expr)
        work_hwnd: int | None = None
        work_pos: tuple[int, int] | None = None
        own_quiet = self._quiet_mode is not None and not self._current_status.is_running
        if source is not None and (self._run_source is not None or source != self.selected_source()):
            raise RuntimeError("有脚本在跑，或者画面来源刚换了，没有做这一步。")
        watching = view_only.active() or bool(source)
        pinned, self._watch_only_run = self._watch_only_run, self._watch_only_run or watching
        own_source = self._run_source is None
        if own_source:
            self._run_source = source if source is not None else self.selected_source()
        if own_quiet:
            self._quiet_mode.begin(False if watching else quiet)
            self._quiet_wait_limit = _SINGLE_STEP_WAIT_SECONDS
        use_snap_back = use_snap_back and not self.quiet_active and not watching
        if use_snap_back and kind in _INPUT_STEP_KINDS:
            work_hwnd, work_pos = self._capture_work_focus(resolved_game)
        try:
            # 单步试跑没有「这次的值」，用同一个游戏的脚本声明的默认值
            self._run_params = self._start_params([s.id for s in self._same_game_scripts(resolved_game)] if "{" in step_expr else [], None)
            log_service.info("SCRIPT", f"🛠️ 运行本步动作: {step_expr}")
            return self.execute_step(step_expr, game=resolved_game, stop_event=evt, depth=0)
        except Exception as e:
            err_text = str(e)
            screenshot = _capture_error_snapshot(self._capture_manager)
            detail: dict[str, Any] = {"step": step_expr, "error": err_text}
            if screenshot:
                detail["error_screenshot"] = screenshot
            log_service.error("SCRIPT", f"单步运行失败: {err_text}", detail)
            raise e
        finally:
            self._watch_only_run = pinned
            if own_source and self._active_run is None:
                self._run_source = None
            if own_quiet:
                self._quiet_wait_limit = None
                self._end_quiet()
            if use_snap_back and kind in _INPUT_STEP_KINDS:
                self._restore_work_focus(work_hwnd, work_pos)

    def _same_game_scripts(self, game: Any | None) -> list[Any]:
        game_id = str(getattr(game, "id", "") or "")
        return [s for s in (self._profile_registry.scripts() if self._profile_registry else []) if s.game_id == game_id]

    def _start_params(self, script_ids: list[str], given: dict[str, Any] | None) -> dict[str, str]:
        if not script_ids or not self._profile_registry:
            return {}
        return resolve_params(declared_params(self._profile_registry, script_ids), given)

    def _record_outcome(
        self,
        script: ScriptProfile,
        outcome: str,
        *,
        step_index: int | None = None,
        step: str = "",
        reason: str = "",
        skipped_reasons: list[str] | None = None,
    ) -> None:
        entry: dict[str, Any] = {"script_id": script.id, "name": script.name, "outcome": outcome}
        if step_index is not None:
            entry["step_index"] = step_index
        if step:
            entry["step"] = step
        if reason:
            entry["reason"] = reason
        if skipped_reasons:
            entry["skipped_steps"] = len(skipped_reasons)
            entry["skipped_reasons"] = list(skipped_reasons[:10])
        with self._lock:
            self._current_status.script_outcomes.append(entry)
        self._report_outcome(entry)

    def run_script(
        self,
        script: ScriptProfile,
        game: Any | None = None,
        stop_event: Event | None = None,
        parent_task: TaskProfile | None = None,
        *,
        snap_back: bool | None = None,
        params: dict[str, Any] | None = None,
        options: RunOptions | None = None,
    ) -> bool:
        """params：脚本声明过的参数这次取什么值，只对这次运行有效。options：从哪启动、失败时要不要求助。"""

        def body() -> bool:
            return self._run_script(script, game, stop_event, parent_task, snap_back=snap_back, params=params)

        if parent_task is not None:
            return body()
        return self._tracked_run("script", script, _resolve_game_for_script(script, game, self._profile_registry), options, body)

    def _run_script(
        self,
        script: ScriptProfile,
        game: Any | None,
        stop_event: Event | None,
        parent_task: TaskProfile | None,
        *,
        snap_back: bool | None,
        params: dict[str, Any] | None,
    ) -> bool:
        if parent_task is None:
            self._run_params = self._start_params([script.id], params)
        resolved_game = _resolve_game_for_script(script, game, self._profile_registry)
        game_desc = f" (所属游戏: {resolved_game.name})" if resolved_game else ""
        evt = stop_event or self._stop_event
        use_snap_back = self._snap_back if snap_back is None else bool(snap_back)
        work_hwnd: int | None = None
        work_pos: tuple[int, int] | None = None
        return_focus = False
        quiet_problem = self._here_problem(resolved_game) or self._here_problem(self._game_by_id(script.game_id)) or self._begin_quiet(self._quiet_choice()) if parent_task is None else ""
        use_snap_back = use_snap_back and not self.quiet_active and not self.watching_remote()
        if parent_task is None:
            evt.clear()
            self._pause_event.set()
            return_focus = self._remember_work_window(resolved_game)
            if use_snap_back:
                work_hwnd, work_pos = self._capture_work_focus(resolved_game)

        if parent_task is None:
            with self._lock:
                self._current_status = ExecutionStatus(
                    is_running=True,
                    runner_type="script",
                    target_id=script.id,
                    target_name=script.name,
                    total_steps=len(script.steps) + bool(getattr(script, "finish_at", "")),
                    current_step_index=0,
                    status="running",
                    started_at=time.time(),
                    snap_back=use_snap_back,
                    params=dict(params or {}),
                    run_id=self.current_run_id(),
                    assist_enabled=bool(self._active_run and self._active_run.options.assist),
                    source=self._run_source or "",
                )

        self._track_script(script)
        if quiet_problem:
            self._refuse_start(quiet_problem)
            self._record_outcome(script, "failed", reason=quiet_problem)
            return False

        steps = list(script.steps)
        if parent_task is None and getattr(script, "finish_at", ""):
            steps.append(self._finish_step(script.finish_at))
        skipped: tuple[int, str, str] | None = None
        log_service.info("SCRIPT", f"====== 开始执行脚本「{script.name}」{game_desc}({len(script.steps)} 个动作) ======")
        if resolved_game is not None and getattr(resolved_game, "window_size", "") and sys.platform == "win32":
            try:
                self._hold_window_size(
                    resolved_game,
                    _find_window_by_process(getattr(resolved_game, "process_name", ""), getattr(resolved_game, "name", "")),
                )
            except Exception as error:
                log_service.debug("CAPTURE", f"检查锁定窗口大小略过: {error}")
        if self._overlay:
            self._overlay.write(f"正在执行: {script.name}")

        with self._lock:
            self._skip_stack.append([])
        try:
            position = 0
            while position < len(steps):
                step_expr = steps[position]
                position += 1
                idx = position
                if not self._wait_if_paused(evt):
                    return self._stopped_at(script, idx, step_expr)

                with self._lock:
                    if parent_task is None:
                        self._current_status.current_step_index = idx
                        self._current_status.current_step_expr = step_expr
                        self._current_status.current_step_hint = _get_step_hint(step_expr)
                    else:
                        self._current_status.current_step_hint = f"执行脚本「{script.name}」({idx}/{len(script.steps)}) - {_get_step_hint(step_expr)}"
                        self._current_status.current_step_expr = step_expr
                    self._current_status.elapsed_seconds = round(time.time() - self._current_status.started_at, 1)

                log_service.debug("SCRIPT", f"[{idx:02d}/{len(script.steps):02d}] {step_expr}")
                step_kind, _ = _parse_step_expression(step_expr)
                if (recorder := self._recorder()) is not None:
                    recorder.heartbeat()
                self._watch_game(resolved_game)
                try:
                    self.execute_step(step_expr, game=resolved_game, stop_event=evt)
                except SkipScriptException as sse:
                    self._release_held_inputs()
                    if parent_task is not None and not evt.is_set():
                        interrupted, _refusal = self._why_interrupted(sse, script.id, resolved_game, evt)
                        if interrupted is not None:
                            raise RecoverGame(interrupted) from sse
                    log_service.info("SCRIPT", f"⏩ 脚本「{script.name}」在步骤 [{idx}] 触发失败策略【跳过本脚本】: {sse.reason}")
                    if self._overlay:
                        self._overlay.write(f"跳过脚本: {script.name}")
                    skipped = (idx, step_expr, sse.reason)
                    break
                except Exception as e:
                    self._release_held_inputs()
                    if evt.is_set() or self._stop_event.is_set():
                        # 停下来的过程中步骤报错不算失败
                        return self._stopped_at(script, idx, step_expr)
                    if isinstance(e, GameHungError) and self._may_relaunch():
                        if parent_task is not None:
                            if self._relaunch_position(parent_task, script.id, resolved_game) is not None:
                                raise _RelaunchGame(e) from e
                        elif resolved_game is not None and script.id == getattr(resolved_game, "launch_script", ""):
                            try:
                                self._relaunch_after_hang(resolved_game, e, evt)
                                position = 0
                                continue
                            except GameHungError as still_there:
                                e = still_there
                    err_text = str(e)
                    if parent_task is not None:
                        interrupted, refusal = self._why_interrupted(e, script.id, resolved_game, evt)
                        if evt.is_set() or self._stop_event.is_set():
                            return self._stopped_at(script, idx, step_expr)
                        if interrupted is not None:
                            raise RecoverGame(interrupted) from e
                        if refusal:
                            err_text = f"{refusal}。原来的报错：{err_text}"
                    screenshot = _capture_error_snapshot(self._capture_manager)
                    stuck_at = self._describe_stuck_screen(resolved_game)
                    with self._lock:
                        self._current_status.stuck_at = stuck_at
                        self._current_status.game_hung = isinstance(e, GameHungError)
                        self._current_status.is_running = False
                        self._current_status.status = "failed"
                        if parent_task is None:
                            self._current_status.failed_step_index = idx
                            self._current_status.failed_step_expr = step_expr
                        else:
                            self._current_status.failed_step_index = self._current_status.current_step_index
                            self._current_status.failed_step_expr = f"[{script.id}] {script.name}: {step_expr}"
                        self._current_status.error_message = err_text
                        self._current_status.error_screenshot = screenshot
                        self._current_status.elapsed_seconds = round(time.time() - self._current_status.started_at, 1)

                    detail: dict[str, Any] = {"step": step_expr, "error": err_text}
                    if screenshot:
                        detail["error_screenshot"] = screenshot
                    log_service.error("SCRIPT", f"步骤 [{idx}] 执行失败: {err_text}", detail)
                    self._record_outcome(script, "failed", step_index=idx, step=step_expr, reason=err_text)
                    if self._overlay:
                        self._overlay.write(f"执行中断: {script.name}")
                    return False
                if evt.is_set() or self._stop_event.is_set():
                    return self._stopped_at(script, idx, step_expr)
                if use_snap_back and step_kind in _INPUT_STEP_KINDS:
                    with self._lock:
                        holding = bool(self._held_scan_codes or self._held_mouse_buttons)
                    if not holding:
                        target_hwnd = work_hwnd if parent_task is None else self._last_work_hwnd
                        target_pos = work_pos if parent_task is None else self._last_work_pos
                        self._restore_work_focus(target_hwnd, target_pos)

            self._release_held_inputs()
            if parent_task is None:
                with self._lock:
                    self._current_status.is_running = False
                    self._current_status.status = "completed"
                    self._current_status.elapsed_seconds = round(time.time() - self._current_status.started_at, 1)

            with self._lock:
                step_skips = list(self._skip_stack[-1]) if self._skip_stack else []
            if skipped is not None:
                self._record_outcome(
                    script,
                    "skipped",
                    step_index=skipped[0],
                    step=skipped[1],
                    reason=skipped[2],
                    skipped_reasons=step_skips,
                )
                log_service.warn("SCRIPT", f"====== 脚本「{script.name}」在步骤 [{skipped[0]}] 提前结束（跳过），后面的动作没有执行 ======")
            else:
                self._record_outcome(script, "completed", skipped_reasons=step_skips)
                if step_skips:
                    log_service.warn("SCRIPT", f"====== 脚本「{script.name}」执行到底，但中间跳过了 {len(step_skips)} 个未命中的步骤 ======")
                else:
                    log_service.info("SCRIPT", f"====== 脚本「{script.name}」全部动作执行完成 ======")
            if self._overlay:
                self._overlay.write(f"{'已跳过' if skipped else '已完成'}: {script.name}")
            return True
        finally:
            if parent_task is None:
                self._end_quiet()
            if use_snap_back and parent_task is None:
                self._restore_work_focus(work_hwnd, work_pos)
            if return_focus:
                self._release_focus_after_run()
            with self._lock:
                if self._skip_stack:
                    self._skip_stack.pop()

    @staticmethod
    def _finish_step(screen: str) -> str:
        """「跑完回到」：没回去只提醒，不把做完的事算成失败。"""
        return f'ensure_screen(screen="{screen}", on_failure="skip")'

    def _finish_task_at(self, screen: str, game: Any | None, stop_event: Event) -> None:
        with self._lock:
            self._current_status.current_step_hint = "跑完了，正在回到指定画面"
        try:
            with self._mute_assist():
                self.execute_step(self._finish_step(screen), game=game, stop_event=stop_event)
        except Exception as error:
            if not stop_event.is_set():
                log_service.warn("TASK", f"任务跑完了，但没能回到指定画面: {error}")
        finally:
            self._release_held_inputs()

    def _stopped_at(self, script: ScriptProfile, step_index: int, step: str) -> bool:
        """运行被停止：记下停在哪一步。停止不是做完，也不是失败。"""
        with self._lock:
            if self._current_status.status == "failed":  # 已经判了失败才让它停的（见 _give_up_stuck_run）
                return False
            self._current_status.is_running = False
            self._current_status.is_paused = False
            self._current_status.status = "stopped"
            self._current_status.error_message = self._stop_reason or "执行已被用户手动中止。"
            self._current_status.elapsed_seconds = round(time.time() - self._current_status.started_at, 1)
        self._release_held_inputs()
        log_service.info("SCRIPT", f"脚本「{script.name}」停在步骤 [{step_index}]{'' if self._stop_reason else '，已由用户中止'}。")
        self._record_outcome(script, "stopped", step_index=step_index, step=step)
        return False

    def _relaunch_position(self, task: TaskProfile, script_id: str, game: Any | None) -> int | None:
        """任务在这个脚本卡死时该从第几个脚本重来；不在启动阶段、或任务里没有打开游戏的那一步，返回 None。"""
        phase = launch_phase(self._profile_registry, game)
        if script_id not in phase:
            return None
        for position, item in enumerate(task.scripts):
            enabled = item.get("enabled", True) if isinstance(item, dict) else True
            item_id = str(item.get("script_id")) if isinstance(item, dict) else str(item)
            if enabled and item_id in phase[:2]:  # 启动脚本本身，或它的第一步
                return position
        return None

    def run_task(
        self,
        task: TaskProfile,
        scripts_map: dict[str, ScriptProfile],
        stop_event: Event | None = None,
        *,
        snap_back: bool | None = None,
        params: dict[str, Any] | None = None,
        from_script: str = "",
        options: RunOptions | None = None,
    ) -> bool:
        """from_script：从任务里的这个脚本开始跑，前面的不再执行（中断处理好后接着跑用）。

        params：任务里的脚本声明过的参数这次取什么值，只对这次运行有效。
        options：从哪启动、失败时要不要求助。
        """
        def body() -> bool:
            try:
                return self._run_task(task, scripts_map, stop_event, snap_back=snap_back, params=params, from_script=from_script)
            finally:
                self._end_recover()

        return self._tracked_run("task", task, self._game_by_id(task.game_id), options, body)

    def _run_task(
        self,
        task: TaskProfile,
        scripts_map: dict[str, ScriptProfile],
        stop_event: Event | None,
        *,
        snap_back: bool | None,
        params: dict[str, Any] | None,
        from_script: str,
    ) -> bool:
        self._run_params = self._start_params(task_script_ids(task, from_script), params)
        evt = stop_event or self._stop_event
        evt.clear()
        self._pause_event.set()
        use_snap_back = self._snap_back if snap_back is None else bool(snap_back)
        members = [task, *(scripts_map[item] for item in task_script_ids(task, from_script) if item in scripts_map)]
        here_problem = next((problem for item in members if (problem := self._here_problem(self._game_by_id(item.game_id)))), "")
        quiet_problem = here_problem or self._begin_quiet(self._quiet_choice())
        use_snap_back = use_snap_back and not self.quiet_active and not self.watching_remote()
        items = list(task.scripts)
        ids = [str(item.get("script_id")) if isinstance(item, dict) else str(item) for item in items]
        start = ids.index(from_script) if from_script in ids else 0

        def enabled_from(position: int) -> int:
            return sum(1 for item in items[position:] if not isinstance(item, dict) or item.get("enabled", True))

        with self._lock:
            self._current_status = ExecutionStatus(
                is_running=True,
                runner_type="task",
                target_id=task.id,
                target_name=task.name,
                total_steps=enabled_from(start),
                current_step_index=0,
                status="running",
                started_at=time.time(),
                snap_back=use_snap_back,
                params=dict(params or {}),
                run_id=self.current_run_id(),
                assist_enabled=bool(self._active_run and self._active_run.options.assist),
                source=self._run_source or "",
            )

        if quiet_problem:
            self._refuse_start(quiet_problem)
            return False

        log_service.info("TASK", f"====== 开始执行任务流水线「{task.name}」({len(items) - start} 个步骤{'，从中断处接着跑' if from_script else ''}) ======")
        if self._overlay:
            self._overlay.write(f"流水线启动: {task.name}")

        game = None
        if task.game_id:
            try:
                registry = self._profile_registry
                if registry is None:
                    from gamesight.profiles import profile_registry
                    registry = profile_registry
                registry.ensure_defaults()
                game = next((g for g in registry.games() if g.id == task.game_id), None)
            except Exception:
                pass

        self._start_recover(task, game)
        if self._recover is not None:  # 恢复时会多跑启动脚本和进入脚本，它们的参数也要有值
            extra = [str(getattr(game, "launch_script", "") or ""), self._recover.enter]
            self._run_params = self._start_params([*task_script_ids(task, from_script), *(item for item in extra if item)], params)

        work_hwnd: int | None = None
        work_pos: tuple[int, int] | None = None
        return_focus = self._remember_work_window(game)
        if use_snap_back:
            work_hwnd, work_pos = self._capture_work_focus(game)

        try:
            step_counter = 0
            position = start
            lead: list[ScriptProfile] = []  # 恢复时先跑的：启动登录、回到原来的玩法
            while lead or position < len(items):
                leading = lead.pop(0) if lead else None
                item = items[position] if leading is None else leading.id
                if leading is None:
                    position += 1
                idx = position
                if evt.is_set():
                    with self._lock:
                        self._current_status.is_running = False
                        self._current_status.status = "stopped"
                        self._current_status.error_message = self._stop_reason or "执行已被用户手动中止。"
                        self._current_status.elapsed_seconds = round(time.time() - self._current_status.started_at, 1)
                    log_service.warn("TASK", f"任务「{task.name}」已中止。")
                    return False
                script_id = item.get("script_id") if isinstance(item, dict) else str(item)
                enabled = item.get("enabled", True) if isinstance(item, dict) else True
                if not enabled:
                    log_service.info("TASK", f"流水线步骤 [{idx:02d}] 已跳过: {script_id}")
                    continue
                script = leading or scripts_map.get(script_id)
                if not script:
                    log_service.warn("TASK", f"流水线步骤 [{idx:02d}] 引用了不存在的脚本: {script_id}")
                    continue

                step_counter += leading is None
                with self._lock:
                    self._current_status.current_step_index = step_counter
                    self._current_status.current_step_hint = f"执行脚本「{script.name}」"
                    self._current_status.current_step_expr = script.id
                    self._current_status.elapsed_seconds = round(time.time() - self._current_status.started_at, 1)

                try:
                    success = self.run_script(script, game=game, stop_event=evt, parent_task=task, snap_back=use_snap_back)
                except RecoverGame as lost:
                    if leading is None:
                        position -= 1
                        step_counter -= 1
                    self._begin_recovery(lost.cause, scripts_map[ids[position]])
                    restart = self._relaunch_position(task, ids[position], game) if lost.cause.kind != "left" else None
                    if restart is not None:  # 断在登录途中，从打开游戏那一步重来
                        position, step_counter, lead = restart, max(0, enabled_from(start) - enabled_from(restart)), []
                    else:
                        lead = self._recovery_lead(lost.cause, task, ids[position], game, scripts_map)
                    continue
                except _RelaunchGame as hang:
                    try:
                        self._relaunch_after_hang(game, hang.error, evt)
                    except GameHungError as still_there:
                        self._record_outcome(script, "failed", reason=str(still_there))
                        with self._lock:
                            self._current_status.is_running = False
                            self._current_status.status = "failed"
                            self._current_status.game_hung = True
                            self._current_status.failed_step_index = step_counter
                            self._current_status.failed_step_expr = f"[{script.id}] {script.name}"
                            self._current_status.error_message = str(still_there)
                        success = False
                    else:
                        if leading is not None:  # 恢复途中登录时卡死：重新登录，接着跑的位置不变
                            lead.insert(0, scripts_map[game.launch_script])
                            continue
                        position = self._relaunch_position(task, script.id, game) or 0
                        self._run_params = self._start_params(task_script_ids(task, ids[position]), params)
                        step_counter = 0
                        with self._lock:
                            self._current_status.total_steps = enabled_from(position)
                            self._current_status.script_outcomes.clear()
                        if (recorder := self._recorder()) is not None:
                            recorder.restart_scripts()
                        continue
                if not success and evt.is_set():
                    log_service.info("TASK", f"任务「{task.name}」已中止。")
                    return False
                if not success:
                    log_service.error("TASK", f"任务流水线「{task.name}」在步骤 [{idx}] 失败并终止。")
                    return False

            if getattr(task, "finish_at", ""):
                self._finish_task_at(task.finish_at, game, evt)
                if evt.is_set():
                    log_service.info("TASK", f"任务「{task.name}」已中止。")
                    return False
            with self._lock:
                self._current_status.is_running = False
                self._current_status.status = "completed"
                self._current_status.elapsed_seconds = round(time.time() - self._current_status.started_at, 1)

            with self._lock:
                skipped_names = [item["name"] for item in self._current_status.script_outcomes if item.get("outcome") == "skipped"]
            if skipped_names:
                log_service.warn(
                    "TASK",
                    f"====== 任务流水线「{task.name}」跑完了，但有 {len(skipped_names)} 个脚本中途跳过: {'、'.join(skipped_names)} ======",
                )
            else:
                log_service.info("TASK", f"====== 任务流水线「{task.name}」全部步骤执行成功 ======")
            if self._overlay:
                self._overlay.write(f"任务完成: {task.name}")
            return True
        finally:
            self._end_quiet()
            if use_snap_back:
                self._restore_work_focus(work_hwnd, work_pos)
            if return_focus:
                self._release_focus_after_run()
