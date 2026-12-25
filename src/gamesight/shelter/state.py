"""主进程和守护进程之间的两个状态文件：主进程写 want.json（要看住什么），守护进程写 have.json（现在怎样了）。"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import sys
import time
from typing import Any

WANT, HAVE = "want.json", "have.json"


def write(path: Path, data: dict[str, Any]) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fresh.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    for _ in range(20):  # 对方正好打开着时 Windows 不让替换
        try:
            os.replace(fresh, path)
            return True
        except PermissionError:
            time.sleep(0.005)
    return False


class Reader:
    """文件没变就用上次读到的。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._stamp: tuple[int, int] | None = None
        self.data: dict[str, Any] = {}

    def read(self) -> dict[str, Any]:
        try:
            info = self.path.stat()
            stamp = info.st_mtime_ns, info.st_size
            if stamp != self._stamp:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                self.data, self._stamp = (data if isinstance(data, dict) else {}), stamp
        except FileNotFoundError:
            self.data, self._stamp = {}, None
        except (OSError, ValueError):
            pass  # 正在被替换，下次再读
        return self.data


def started_at(pid: int) -> int:
    """进程的启动时刻，和 pid 一起才能认准是同一个进程；不在了返回 0。"""

    if not pid:
        return 0
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
        except OSError:
            return 0
        return 1
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    handle = kernel32.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return 0
    try:
        code, times = wintypes.DWORD(), [wintypes.FILETIME() for _ in range(4)]
        if not kernel32.GetExitCodeProcess(wintypes.HANDLE(handle), ctypes.byref(code)) or code.value != 259:
            return 0
        kernel32.GetProcessTimes(wintypes.HANDLE(handle), *(ctypes.byref(item) for item in times))
        return times[0].dwHighDateTime << 32 | times[0].dwLowDateTime
    finally:
        kernel32.CloseHandle(wintypes.HANDLE(handle))


def me() -> dict[str, int]:
    return {"pid": os.getpid(), "started": started_at(os.getpid())}


def alive(process: Any) -> bool:
    if not isinstance(process, dict) or not process.get("pid"):
        return False
    return started_at(int(process["pid"])) == int(process.get("started") or 0) != 0
