"""MCP 进程跟着 WebUI 换版本。

MCP 由客户端拉起，和 WebUI 是两个进程：更新代码、重启 WebUI 之后，MCP 还在跑旧代码。
这里让 MCP 定时比对 WebUI 的代码版本，不一样就等手头的事做完后自己退出，由客户端重新拉起
（客户端要会在服务退出后重连；只在下次调用时重连的也行）。
"""
from __future__ import annotations

import hashlib
import os
import sys
import threading
import time
from pathlib import Path
from typing import Callable

_PACKAGE_DIR = Path(__file__).resolve().parent

CHECK_INTERVAL_SECONDS = 5.0
# 最后一次调用结束后再等一会儿，别赶在 agent 连续调用的间隙里退出
IDLE_SECONDS = 3.0


def code_build(package_dir: Path = _PACKAGE_DIR) -> str:
    """磁盘上这份 Python 代码的指纹；只看内容，重新检出同一版本不算变。"""
    digest = hashlib.sha256()
    for path in sorted(package_dir.rglob("*.py")):
        try:
            content = path.read_bytes()
        except OSError:
            continue  # 正在被替换，下次再算
        digest.update(path.relative_to(package_dir).as_posix().encode("utf-8") + b"\0")
        digest.update(content.replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()[:16]


# 本进程启动时的代码
RUNNING_BUILD = code_build()


class CallTracker:
    """记录正在处理的 MCP 工具调用。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = 0
        self._last_finished = 0.0

    def __enter__(self) -> "CallTracker":
        with self._lock:
            self._active += 1
        return self

    def __exit__(self, *_exc: object) -> None:
        with self._lock:
            self._active -= 1
            self._last_finished = time.monotonic()

    def idle_for(self, seconds: float) -> bool:
        with self._lock:
            return self._active == 0 and time.monotonic() - self._last_finished >= seconds


def should_exit(web_build: str | None, *, running: str, on_disk: Callable[[], str]) -> bool:
    """WebUI 已经换了代码，并且现在退出重启后能跟它一致。

    WebUI 没开或是不报版本的旧版：不动。磁盘上的代码和 WebUI 也对不上（改到一半、还没重启
    WebUI）：重启了也不会一致，等它重启。
    """
    return bool(web_build) and web_build != running and on_disk() == web_build


def follow_web_build(
    *,
    get_web_build: Callable[[], str | None],
    is_busy: Callable[[], bool],
    on_exit: Callable[[], None],
    calls: CallTracker,
    running: str = RUNNING_BUILD,
    on_disk: Callable[[], str] = code_build,
    stop: threading.Event | None = None,
) -> None:
    """循环检查，直到该退出时调用一次 on_exit。"""
    stop = stop or threading.Event()
    while not stop.wait(CHECK_INTERVAL_SECONDS):
        try:
            if not should_exit(get_web_build(), running=running, on_disk=on_disk):
                continue
            while is_busy() or not calls.idle_for(IDLE_SECONDS):
                if stop.wait(0.2):
                    return
        except Exception as error:  # 检查失败不能影响正常调用
            print(f"GameSight MCP 检查 WebUI 版本失败: {error}", file=sys.stderr, flush=True)
            continue
        on_exit()
        return


def exit_process() -> None:
    """直接结束进程：stdin 的读取线程一直阻塞着，正常退出会卡住。"""
    print("GameSight WebUI 已更新，MCP 退出以换上新代码", file=sys.stderr, flush=True)
    os._exit(0)
