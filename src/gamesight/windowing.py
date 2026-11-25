"""Native Windows window sizing primitives shared by hotkeys and MCP."""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from dataclasses import dataclass


def parse_size(value: str) -> tuple[int, int]:
    """Parse a client resolution such as ``1920x1080``."""

    try:
        width_text, height_text = value.lower().split("x", maxsplit=1)
        width, height = int(width_text), int(height_text)
    except ValueError as error:
        raise ValueError("Size must look like 1920x1080") from error
    if not 64 <= width <= 16_384 or not 64 <= height <= 16_384:
        raise ValueError("Each size dimension must be between 64 and 16384")
    return width, height


def parse_aspect(value: str) -> tuple[int, int]:
    """Parse an aspect ratio such as ``16:9``."""

    try:
        width_text, height_text = value.split(":", maxsplit=1)
        width, height = int(width_text), int(height_text)
    except ValueError as error:
        raise ValueError("Aspect ratio must look like 16:9") from error
    if width < 1 or height < 1:
        raise ValueError("Aspect ratio values must be positive")
    return width, height


def outer_size_for_client(
    outer_size: tuple[int, int], client_size: tuple[int, int], requested_client: tuple[int, int]
) -> tuple[int, int]:
    """Calculate the outer-frame size needed for an exact client resolution."""

    outer_width, outer_height = outer_size
    client_width, client_height = client_size
    requested_width, requested_height = requested_client
    return outer_width - client_width + requested_width, outer_height - client_height + requested_height


@dataclass(frozen=True, slots=True)
class WindowResize:
    hwnd: int
    previous_client_size: tuple[int, int]
    client_size: tuple[int, int]

    def json(self) -> dict[str, object]:
        return {
            "hwnd": self.hwnd,
            "previous_client_size": {"width": self.previous_client_size[0], "height": self.previous_client_size[1]},
            "client_size": {"width": self.client_size[0], "height": self.client_size[1]},
        }


class WindowController:
    """Resize normal desktop windows without simulating a resize-handle drag."""

    SW_RESTORE = 9
    SWP_NOZORDER = 0x0004
    SWP_NOACTIVATE = 0x0010

    def _user32(self) -> ctypes.WinDLL:
        if sys.platform != "win32":
            raise RuntimeError("Window sizing is only available on Windows")
        return ctypes.WinDLL("user32", use_last_error=True)

    def foreground_handle(self) -> int:
        hwnd = int(self._user32().GetForegroundWindow())
        if not hwnd:
            raise RuntimeError("There is no foreground window")
        return hwnd

    def resize_foreground_client(self, width: int, height: int) -> WindowResize:
        return self.resize_client(self.foreground_handle(), width, height)

    def resize_foreground_aspect(self, ratio_width: int, ratio_height: int) -> WindowResize:
        hwnd = self.foreground_handle()
        current_width, _ = self._client_size(hwnd)
        return self.resize_client(hwnd, current_width, round(current_width * ratio_height / ratio_width))

    def resize_client(self, hwnd: int, width: int, height: int) -> WindowResize:
        """Resize a top-level window so its *content area* exactly matches size."""

        requested = parse_size(f"{width}x{height}")
        user32 = self._user32()
        if not user32.IsWindow(hwnd):
            raise ValueError(f"Invalid window handle: {hwnd}")
        if user32.IsZoomed(hwnd):
            user32.ShowWindow(hwnd, self.SW_RESTORE)

        outer_rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(outer_rect)):
            raise ctypes.WinError(ctypes.get_last_error())
        previous = self._client_size(hwnd)
        outer_width, outer_height = outer_rect.right - outer_rect.left, outer_rect.bottom - outer_rect.top
        new_width, new_height = outer_size_for_client((outer_width, outer_height), previous, requested)
        new_left = outer_rect.left + (outer_width - new_width) // 2
        new_top = outer_rect.top + (outer_height - new_height) // 2
        if not user32.SetWindowPos(
            hwnd, 0, new_left, new_top, new_width, new_height, self.SWP_NOZORDER | self.SWP_NOACTIVATE
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return WindowResize(hwnd=hwnd, previous_client_size=previous, client_size=requested)

    def client_size(self, hwnd: int) -> tuple[int, int]:
        return self._client_size(hwnd)

    def hold_client_size(self, hwnd: int, width: int, height: int, *, settle_seconds: float = 0.4) -> dict[str, object]:
        """Put the window's content area at ``width x height`` if it is not already.

        Games often re-apply their own saved resolution right after the window
        appears, so the size is read back after a short pause and set once more
        if the game undid it. The result says what happened; a window that still
        refuses (exclusive fullscreen, borderless that fills the monitor) is
        reported, not raised, so callers can carry on and tell the user.
        """

        import time

        user32 = self._user32()
        if not user32.IsWindow(hwnd):
            raise ValueError(f"Invalid window handle: {hwnd}")
        previous = self._client_size(hwnd)
        if previous == (width, height):
            return {"changed": False, "ok": True, "client_size": f"{width}x{height}"}
        if user32.IsIconic(hwnd):
            return {
                "changed": False,
                "ok": False,
                "client_size": f"{previous[0]}x{previous[1]}",
                "note": "窗口最小化了，没法调整大小；恢复窗口后会再试。",
            }
        current = previous
        for _attempt in range(2):
            self.resize_client(hwnd, width, height)
            time.sleep(max(0.0, settle_seconds))
            current = self._client_size(hwnd)
            if current == (width, height):
                break
        result: dict[str, object] = {
            "changed": True,
            "ok": current == (width, height),
            "previous_client_size": f"{previous[0]}x{previous[1]}",
            "client_size": f"{current[0]}x{current[1]}",
        }
        if current != (width, height):
            result["note"] = (
                f"游戏没接受 {width}x{height}（现在是 {current[0]}x{current[1]}）。"
                "多半是全屏或无边框全屏：在游戏设置里改成窗口模式，或把游戏内分辨率也设成这个值。"
            )
        return result

    def _client_size(self, hwnd: int) -> tuple[int, int]:
        rect = wintypes.RECT()
        if not self._user32().GetClientRect(hwnd, ctypes.byref(rect)):
            raise ctypes.WinError(ctypes.get_last_error())
        return rect.right - rect.left, rect.bottom - rect.top


def hold_game_window(game: object, hwnd: int | None) -> dict[str, object] | None:
    """Apply a game profile's ``window_size`` lock to ``hwnd``; None when no lock is set."""

    wanted = str(getattr(game, "window_size", "") or "").strip() if game is not None else ""
    if not wanted or not hwnd or sys.platform != "win32":
        return None
    width, height = parse_size(wanted)
    try:
        return WindowController().hold_client_size(int(hwnd), width, height)
    except Exception as error:  # access denied across integrity levels, window gone, ...
        return {"changed": False, "ok": False, "note": f"调整窗口大小失败: {error}"}
