"""远程画面只能看：选着远程来源时，任何地方都不能操作这台电脑。

画面是别人电脑上的，键鼠却只能发到本机，认出位置就点会点在本机的窗口上。
要发键鼠、切窗口、启停进程的地方都来这里问，不各写一套。
"""

from __future__ import annotations

import threading
import weakref
from typing import Any

MESSAGE = "远程画面只能看，还不能操作"
HINT = "要操作本机的游戏，先把画面来源换回本机窗口。"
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


class ViewOnlyError(PermissionError):
    """选着远程来源时要做会动到本机的事。"""

    def __init__(self, what: str = "") -> None:
        super().__init__(f"{MESSAGE}{f'（{what}）' if what else ''}。{HINT}")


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


def check_step(kind: str, params: dict[str, str]) -> None:
    """远程来源上能不能做这一步；不能就抛 ViewOnlyError。"""
    if kind in _WATCH_KINDS:
        return
    if kind in _LOCATE_KINDS:
        if (params.get("action", "") or _LOCATE_KINDS[kind]).strip().lower() == "none":
            return
        raise ViewOnlyError(f"{kind} 找到后会点击，只想看就写 action=none")
    raise ViewOnlyError(f"步骤 {kind}")
