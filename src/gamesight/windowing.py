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

    def _client_size(self, hwnd: int) -> tuple[int, int]:
        rect = wintypes.RECT()
        if not self._user32().GetClientRect(hwnd, ctypes.byref(rect)):
            raise ctypes.WinError(ctypes.get_last_error())
        return rect.right - rect.left, rect.bottom - rect.top
