"""Windows user-mode keyboard and mouse injection via SendInput."""

from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes

from gamesight.core import view_only


class _MouseInput(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]
class _KeyInput(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]
class _InputUnion(ctypes.Union):
    _fields_ = [("mi", _MouseInput), ("ki", _KeyInput)]
class _Input(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("union", _InputUnion)]

_INPUT_MOUSE, _INPUT_KEYBOARD = 0, 1
# 自己发出的键鼠都带这个标记（"GSQM"），用来和用户、串流软件送来的输入分开
OWN_INPUT_TAG = 0x4753514D
_KEY_SCANCODE, _KEY_UP, _KEY_UNICODE, _KEY_EXTENDED = 0x0008, 0x0002, 0x0004, 0x0001
_MOUSE_MOVE, _MOUSE_ABSOLUTE, _MOUSE_VIRTUAL_DESK = 0x0001, 0x8000, 0x4000
_MOUSE_WHEEL, _MOUSE_HWHEEL = 0x0800, 0x1000
_SM_XVIRTUALSCREEN, _SM_YVIRTUALSCREEN = 76, 77
_SM_CXVIRTUALSCREEN, _SM_CYVIRTUALSCREEN = 78, 79
_BUTTONS = {"left": (0x0002, 0x0004), "right": (0x0008, 0x0010), "middle": (0x0020, 0x0040)}


class SendInputController:
    """Standard Windows input sender; does not install a driver or emulate hardware.

    选着远程来源时一律不发；松开除外，已经按下的必须能松开。
    """

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise OSError("SendInputController is available on Windows only")
        self._send = ctypes.windll.user32.SendInput

    def _send_one(self, item: _Input) -> None:
        if self._send(1, ctypes.byref(item), ctypes.sizeof(_Input)) != 1:
            raise OSError("SendInput failed; check desktop focus and privilege level")

    def key_down(self, scan_code: int) -> None:
        view_only.require_local("按键")
        self._send_scan_code(scan_code, key_up=False)

    def key_up(self, scan_code: int) -> None:
        self._send_scan_code(scan_code, key_up=True)

    def _send_scan_code(self, scan_code: int, *, key_up: bool) -> None:
        flags = _KEY_SCANCODE | (_KEY_UP if key_up else 0)
        if scan_code & 0xFF00:
            flags |= _KEY_EXTENDED
        self._send_one(_Input(_INPUT_KEYBOARD, _InputUnion(ki=_KeyInput(0, scan_code & 0xFF, flags, 0, OWN_INPUT_TAG))))

    def type_text(self, text: str) -> None:
        for index in range(0, len(text.encode("utf-16-le")), 2):
            view_only.require_local("输入文字")
            unit = int.from_bytes(text.encode("utf-16-le")[index:index + 2], "little")
            self._send_one(_Input(_INPUT_KEYBOARD, _InputUnion(ki=_KeyInput(0, unit, _KEY_UNICODE, 0, OWN_INPUT_TAG))))
            self._send_one(_Input(_INPUT_KEYBOARD, _InputUnion(ki=_KeyInput(0, unit, _KEY_UNICODE | _KEY_UP, 0, OWN_INPUT_TAG))))

    def move_to(self, x: int, y: int) -> None:
        view_only.require_local("移动鼠标")
        user32 = ctypes.windll.user32
        left = user32.GetSystemMetrics(_SM_XVIRTUALSCREEN)
        top = user32.GetSystemMetrics(_SM_YVIRTUALSCREEN)
        width = user32.GetSystemMetrics(_SM_CXVIRTUALSCREEN)
        height = user32.GetSystemMetrics(_SM_CYVIRTUALSCREEN)
        if width <= 0 or height <= 0:
            raise OSError("Windows virtual desktop metrics are unavailable")

        # Query metrics on every move: RDP reconnects and virtual-display
        # switches can change the desktop origin and extent at runtime.
        target_x = min(max(int(x), left), left + width - 1)
        target_y = min(max(int(y), top), top + height - 1)
        dx = round((target_x - left) * 65535 / max(1, width - 1))
        dy = round((target_y - top) * 65535 / max(1, height - 1))
        flags = _MOUSE_MOVE | _MOUSE_ABSOLUTE | _MOUSE_VIRTUAL_DESK
        self._send_one(_Input(_INPUT_MOUSE, _InputUnion(mi=_MouseInput(dx, dy, 0, flags, 0, OWN_INPUT_TAG))))

    def move_relative(self, dx: int, dy: int, *, steps: int = 1, interval_seconds: float = 0.0) -> None:
        """发送相对鼠标位移（用于 3D 游戏镜头转向，不触发绝对坐标映射）。"""
        total_dx = int(dx)
        total_dy = int(dy)
        if total_dx == 0 and total_dy == 0:
            return
        segments = max(1, int(steps))
        delay = max(0.0, float(interval_seconds))
        sent_dx = 0
        sent_dy = 0
        for idx in range(1, segments + 1):
            next_dx = round(total_dx * idx / segments)
            next_dy = round(total_dy * idx / segments)
            step_dx = next_dx - sent_dx
            step_dy = next_dy - sent_dy
            sent_dx = next_dx
            sent_dy = next_dy
            view_only.require_local("移动鼠标")
            if step_dx != 0 or step_dy != 0:
                self._send_one(_Input(_INPUT_MOUSE, _InputUnion(mi=_MouseInput(step_dx, step_dy, 0, _MOUSE_MOVE, 0, OWN_INPUT_TAG))))
            if idx < segments and delay > 0:
                time.sleep(delay)

    def mouse_down(self, button: str) -> None:
        view_only.require_local("按下鼠标")
        self._button(button, 0)

    def mouse_up(self, button: str) -> None: self._button(button, 1)

    def scroll(self, dx: int, dy: int) -> None:
        view_only.require_local("滚轮")
        if dy:
            self._send_one(_Input(_INPUT_MOUSE, _InputUnion(mi=_MouseInput(0, 0, (dy * 120) & 0xFFFFFFFF, _MOUSE_WHEEL, 0, OWN_INPUT_TAG))))
        if dx:
            self._send_one(_Input(_INPUT_MOUSE, _InputUnion(mi=_MouseInput(0, 0, (dx * 120) & 0xFFFFFFFF, _MOUSE_HWHEEL, 0, OWN_INPUT_TAG))))

    def _button(self, button: str, index: int) -> None:
        try: flag = _BUTTONS[button][index]
        except KeyError as error: raise ValueError(f"Unsupported mouse button: {button}") from error
        self._send_one(_Input(_INPUT_MOUSE, _InputUnion(mi=_MouseInput(0, 0, 0, flag, 0, OWN_INPUT_TAG))))
