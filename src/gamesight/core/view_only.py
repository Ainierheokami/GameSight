"""远程画面默认只能看：选着远程来源时，任何地方都不能操作这台电脑。

画面是别人电脑上的，键鼠却只能发到本机，认出位置就点会点在本机的窗口上。
要发键鼠、切窗口、启停进程的地方都来这里问，不各写一套。
"""

from __future__ import annotations

import threading
import weakref
from typing import Any

MESSAGE = "远程画面只能看，还不能操作"
HINT = "要操作本机的游戏，先把画面来源换回本机窗口。"
MESSAGE_LOCAL = "只能点击、按键操作对方选定的窗口"
REMOTE_KIND = "remote"

# 只看画面、只算数或只管流程的步骤。没列在这里的（包括以后新加的）一律当成会操作。
# 流程步骤里调用的每一步、ensure_screen 里换画面的每一步都会再单独核对。
_WATCH_KINDS = frozenset(
    {
        "sleep",
        "capture_and_verify",
        "report",
        "if_text",
        "if_not_text",
        "if_template",
        "if_not_template",
        "while_template",
        "while_not_template",
        "run_script",
        "loop",
        "if_stamina_batch",
        "ensure_screen",
    }
)
# 找到以后做什么由 action 决定，不写时的默认值
_LOCATE_KINDS = {"find_template": "click", "find_text": "click", "find_any": "click", "wait_ocr": "none"}


# 对方同意操作以后才放行，键鼠都经 RemoteInputController 发到对方选定的窗口
_OPERATE_KINDS = frozenset(
    {
        "press_chord",
        "press_scan_codes",
        "click",
        "input_click",
        "input_move",
        "input_move_rel",
        "input_mouse_down",
        "input_mouse_up",
        "input_scroll",
        "input_key_down",
        "input_key_up",
        "hold_key",
        "combo",
        "drag",
        "retry_until",
        "walk_to_glow",
        "walk_to_marker",
        "run_combat",
        "auto_chess",
        "smart_clear_stamina",
        "stamina_batch_done",
    }
)
# 在本机是找窗口、切窗口、查进程；对远程只确认那个窗口的画面在
CONFIRM_KINDS = frozenset({"foreground_window", "wait_window", "bind_capture", "check_process", "is_running"})


def on_remote(kind: str, params: dict[str, str]) -> str:
    """这一步在远程上当哪一步做。没指定程序的 launch_process 是「打开这个游戏」：
    对方同意操作的就是已经开着的游戏窗口，只要确认它在，任务不用另写一份跳过启动的。"""
    if kind == "launch_process" and not any(value.strip() for name, value in params.items() if name in ("executable", "path", "args", "cwd", "then_script")):
        return "wait_window"
    return kind


class ViewOnlyError(PermissionError):
    """选着远程来源时要做会动到本机的事，或者还不能操作对方的窗口。"""

    def __init__(self, what: str = "", message: str = "") -> None:
        super().__init__(f"{message or MESSAGE}{f'（{what}）' if what else ''}。{HINT}")


_managers: weakref.WeakSet[Any] = weakref.WeakSet()
_lock = threading.Lock()


def watch(manager: Any) -> None:
    """登记一个捕获管理器；它选着远程来源时，整个进程都不能操作本机。"""
    with _lock:
        _managers.add(manager)


def is_remote(source: Any) -> bool:
    return getattr(source, "kind", "") == REMOTE_KIND


def active() -> bool:
    with _lock:
        managers = list(_managers)
    return any(is_remote(manager.selected) for manager in managers)


def require_local(what: str = "") -> None:
    if active():
        raise ViewOnlyError(what)


def check_step(kind: str, params: dict[str, str], operating: bool = False) -> bool:
    """远程来源上能不能做这一步；不能就抛 ViewOnlyError。返回这一步是不是要动对方的窗口。"""
    if kind in _WATCH_KINDS:
        return False
    if kind in _LOCATE_KINDS and (params.get("action", "") or _LOCATE_KINDS[kind]).strip().lower() == "none":
        return False
    if operating:
        if kind in _LOCATE_KINDS or kind in _OPERATE_KINDS or kind in CONFIRM_KINDS:
            return True
        raise ViewOnlyError(f"步骤 {kind} 不能对远程窗口做", MESSAGE_LOCAL)
    if kind in _LOCATE_KINDS:
        raise ViewOnlyError(f"{kind} 找到后会点击，只想看就写 action=none")
    raise ViewOnlyError(f"步骤 {kind}")
