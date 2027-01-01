"""GameSight 只碰 WebUI 里添加过的游戏。

脚本步骤、MCP 工具和网页接口要操作窗口、结束进程、启动程序、发送键鼠时都在这里核对，
不各写一套。没添加过的程序一律拒绝，不管请求是谁发来的。从远程电脑上登记的游戏只在那边跑，这台电脑上的同名程序不算。
"""

from __future__ import annotations

import ctypes
import os
import sys
import time
from collections.abc import Callable, Iterable
from ctypes import wintypes
from pathlib import Path
from typing import Any

from gamesight.window_match import window_matches

_GA_ROOT = 2
_GA_ROOTOWNER = 3


class NotManagedError(PermissionError):
    """要操作的程序不是在 WebUI 里添加的游戏。"""


def program_key(name: str) -> str:
    return (name or "").strip().replace("/", "\\").rsplit("\\", 1)[-1].lower().removesuffix(".exe")


def game_process_name(game: Any) -> str:
    """档案里的进程名；没填就用启动程序的文件名。"""

    return str(getattr(game, "process_name", "") or "").strip() or Path(str(getattr(game, "launch_path", "") or "")).name


def remote_only(game: Any) -> bool:
    return bool(getattr(game, "remote_only", False))


def _same_path(left: str, right: str) -> bool:
    def normal(value: str) -> str:
        return os.path.normcase(os.path.normpath(value.strip().strip('"')))

    return bool(left.strip()) and bool(right.strip()) and normal(left) == normal(right)


def _window_program(hwnd: int) -> tuple[str | None, str, int]:
    """(exe 文件名, 标题, 进程 id)；读不到 exe 时为 None。"""

    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    title = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(wintypes.HWND(hwnd), title, len(title))
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    exe: str | None = None
    process = kernel32.OpenProcess(0x1000, False, pid.value) if pid.value else 0
    if process:
        try:
            path = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(path))
            if kernel32.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(size)):
                exe = path.value.rsplit("\\", 1)[-1]
        finally:
            kernel32.CloseHandle(process)
    return exe, title.value, pid.value


def _root_window(hwnd: int, kind: int) -> int:
    return int(ctypes.windll.user32.GetAncestor(wintypes.HWND(hwnd), kind) or hwnd)


class ManagedPrograms:
    """按当前的游戏档案回答“这个程序归不归 GameSight 管”。"""

    def __init__(self, games: Callable[[], Iterable[Any]], remote_too: bool = False) -> None:
        """remote_too：只给查脚本写得对不对、对着远程窗口跑的时候用。"""
        self._games = games
        self._remote_too = remote_too
        self._cached: tuple[float, list[Any]] | None = None

    def games(self, *, fresh: bool = False) -> list[Any]:
        # 连续按键时每一下都会来问，别每次都读一遍档案文件
        now = time.monotonic()
        if fresh or self._cached is None or now - self._cached[0] > 1.0:
            self._cached = (now, [game for game in self._games() if self._remote_too or not remote_only(game)])
        return self._cached[1]

    def owner(self, process_name: str) -> Any | None:
        """进程所属的游戏（游戏本身或它的启动器）。"""

        key = program_key(process_name)
        if not key:
            return None

        def find(games: list[Any]) -> Any | None:
            for game in games:
                names = (game_process_name(game), str(getattr(game, "launcher_process", "") or ""))
                if key in {program_key(name) for name in names if name}:
                    return game
            return None

        # 没找到时再读一次最新档案：可能是刚刚才添加的
        return find(self.games()) or find(self.games(fresh=True))

    def window_owner(self, process_name: str | None, title: str) -> Any | None:
        """窗口所属的游戏；读不到进程名时才看标题，规则和找窗口时一样。"""

        if process_name:
            return self.owner(process_name)
        return next(
            (
                game
                for game in self.games()
                if window_matches(None, title, window_title=str(getattr(game, "name", "") or ""))
            ),
            None,
        )

    def _names(self) -> str:
        return "、".join(f"{getattr(game, 'name', '')}({game_process_name(game)})" for game in self.games()) or "（还没有）"

    def require_process(self, process_name: str) -> None:
        if self.owner(process_name) is None:
            raise NotManagedError(
                f"「{process_name}」不是在 WebUI 里添加的游戏，GameSight 不会操作它。已添加: {self._names()}"
            )

    def require_launch(self, executable: str, args: str = "", cwd: str = "") -> None:
        """只启动游戏档案里配置好的程序，参数和工作目录也不能另写。"""

        for game in self.games():
            if not _same_path(executable, str(getattr(game, "launch_path", "") or "")):
                continue
            if args.strip() and args.strip() != str(getattr(game, "launch_args", "") or "").strip():
                break
            if cwd.strip() and not _same_path(cwd, str(getattr(game, "launch_cwd", "") or "")):
                break
            return
        raise NotManagedError(
            f"只能启动游戏档案里配置的程序、参数和工作目录，不能启动「{executable} {args}」。要启动它，请先在 WebUI 的游戏设置里填好。"
        )

    def owns_hwnd(self, hwnd: int | None) -> bool:
        if sys.platform != "win32" or not hwnd:
            return False
        exe, title, _pid = _window_program(int(hwnd))
        return self.window_owner(exe, title) is not None

    def hwnd_owner(self, hwnd: int) -> Any | None:
        """窗口（或弹出它的窗口）属于哪个游戏。"""

        for each in (hwnd, _root_window(hwnd, _GA_ROOTOWNER)):
            exe, title, _pid = _window_program(int(each))
            if (game := self.window_owner(exe, title)) is not None:
                return game
        return None

    def foreground_owner(self) -> Any | None:
        hwnd = int(ctypes.windll.user32.GetForegroundWindow() or 0)
        return self.hwnd_owner(hwnd) if hwnd else None

    def foreground_is_managed(self) -> bool:
        hwnd = int(ctypes.windll.user32.GetForegroundWindow() or 0)
        # 游戏弹出的登录框可能是另一个进程，但它的主人窗口还是游戏
        return bool(hwnd) and (self.owns_hwnd(hwnd) or self.owns_hwnd(_root_window(hwnd, _GA_ROOTOWNER)))

    def cursor_is_on_managed(self) -> bool:
        user32 = ctypes.windll.user32
        point = wintypes.POINT()
        if not user32.GetCursorPos(ctypes.byref(point)):
            return False
        window_from_point = user32.WindowFromPoint
        window_from_point.argtypes, window_from_point.restype = (wintypes.POINT,), wintypes.HWND
        hit = int(window_from_point(point) or 0)
        if not hit:
            return False
        if _window_program(hit)[2] == os.getpid():
            # 自己的 HUD 盖在游戏上，鼠标会穿过去
            return self.foreground_is_managed()
        return self.owns_hwnd(_root_window(hit, _GA_ROOT)) or self.owns_hwnd(_root_window(hit, _GA_ROOTOWNER))
