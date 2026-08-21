"""A small Windows-friendly HUD for live automation logs.

The HUD is a borderless, click-through window.  When attached to an HWND it
tracks that window's *client area*, which makes it behave like an FPS overlay
rather than a desktop widget.
"""

from __future__ import annotations

import logging
import ctypes
import queue
import re
import sys
import time
from collections import deque
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
from threading import Event, Lock, Thread

import win32api
import win32con
import win32gui


@dataclass(frozen=True, slots=True)
class HudStyle:
    width: int = 340
    height: int = 104
    font_size: int = 16
    acrylic_opacity: int = 10
    background_opacity: int = 78
    blur_strength: int = 1

    def normalized(self) -> "HudStyle":
        return HudStyle(
            width=min(640, max(180, int(self.width))),
            height=min(300, max(48, int(self.height))),
            font_size=min(32, max(10, int(self.font_size))),
            acrylic_opacity=min(85, max(0, int(self.acrylic_opacity))),
            background_opacity=min(100, max(5, int(self.background_opacity))),
            blur_strength=min(3, max(0, int(self.blur_strength))),
        )


class OverlayLogHandler(logging.Handler):
    """Forwards formatted logging records to a :class:`LogOverlay`."""

    def __init__(self, overlay: "LogOverlay") -> None:
        super().__init__()
        self.overlay = overlay
        self.setLevel(logging.INFO)

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno < logging.INFO:
            return
        self.overlay.write(self.format(record))


class LogOverlay:
    """Non-interactive, topmost log HUD running in its own UI thread.

    The target is intentionally an HWND instead of a game-specific concept:
    all game adapters can use the same overlay implementation.
    """

    def __init__(self, *, lines: int = 4, x: int = 24, y: int = 24, close_when_target_lost: bool = False, style: HudStyle | None = None) -> None:
        self._lines = deque(maxlen=lines)
        self._queue: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._x, self._y = x, y
        self._ready = Event()
        self._started = False
        self._target_hwnd: int | None = None
        self._close_when_target_lost = close_when_target_lost
        self.target_lost = Event()
        self._lock = Lock()
        self._window_procs: list[object] = []
        self._hwnd: int | None = None
        self._text_hwnd: int | None = None
        self._style = (style or HudStyle()).normalized()
        self._hud_size = (self._style.width, self._style.height)
        self._style_dirty = Event()
        self._capture_suspended = Event()

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
        Thread(target=self._run, name="gamesight-overlay", daemon=True).start()

    def attach_to_window(self, hwnd: int) -> None:
        """Attach the HUD to a top-level Windows window by its handle."""

        if sys.platform != "win32":
            raise RuntimeError("Window-attached overlays are only available on Windows")
        if not ctypes.windll.user32.IsWindow(hwnd):
            raise ValueError(f"Invalid window handle: {hwnd}")
        with self._lock:
            self._target_hwnd = hwnd
            self.target_lost.clear()
            # A new target starts a new HUD session. Retaining old target logs
            # makes a fast reattach look like multiple overlapping HUDs.
            self._lines.clear()
            while not self._queue.empty():
                self._queue.get()
        self._hide_native_windows()
        self.start()

    def detach(self) -> None:
        """Keep the HUD running but stop following a particular window."""

        with self._lock:
            self._target_hwnd = None
        # A detached HUD must never remain at its previous desktop position.
        # The UI loop will show it again when a new target is attached.
        self._hide_native_windows()

    @property
    def target_hwnd(self) -> int | None:
        with self._lock:
            return self._target_hwnd

    def write(self, message: str) -> None:
        self._queue.put(self._format_line(message))

    @property
    def style(self) -> HudStyle:
        with self._lock:
            return self._style

    def configure(self, style: HudStyle) -> HudStyle:
        """Apply global HUD presentation options without detaching its target."""

        normalized = style.normalized()
        with self._lock:
            self._style = normalized
        self._style_dirty.set()
        return normalized

    @contextmanager
    def hidden_during_capture(self):
        """Temporarily hide the external HUD from desktop-duplication frames."""

        self._capture_suspended.set()
        if self._hwnd is not None and win32gui.IsWindow(self._hwnd):
            self._hide_native_windows()
            # Let the desktop compositor publish a HUD-free frame before DXcam
            # reads it. This only affects explicit capture operations.
            time.sleep(0.06)
        try:
            yield
        finally:
            self._capture_suspended.clear()

    @staticmethod
    def _format_line(message: str, *, now: datetime | None = None) -> str:
        """Ensure every HUD row has a compact timestamp and level without duplication."""
        timestamp = (now or datetime.now()).strftime("%H:%M:%S")
        clean = message.strip()

        # 1. 已经包含时间戳与等级： "HH:MM:SS | LEVEL | message"
        m1 = re.match(r"^(\d{2}:\d{2}:\d{2})\s+\|\s+([A-Z]+)\s+\|\s*(.*)$", clean)
        if m1:
            t_str, lvl_str, body = m1.groups()
            return f"{t_str} | {lvl_str:<5} | {body}"

        # 2. 包含等级但没有时间戳： "LEVEL | message"
        m2 = re.match(r"^([A-Z]{3,5})\s*\|\s*(.*)$", clean)
        if m2:
            lvl_str, body = m2.groups()
            return f"{timestamp} | {lvl_str:<5} | {body}"

        # 3. 包含方括号等级： "[LEVEL] message"
        m3 = re.match(r"^\[([A-Z]+)\]\s*(.*)$", clean)
        if m3:
            lvl_str, body = m3.groups()
            return f"{timestamp} | {lvl_str:<5} | {body}"

        # 4. 普通纯文本
        return f"{timestamp} | INFO  | {clean}"

    def _run(self) -> None:
        self._hwnd = self._create_native_window()
        self._ready.set()
        while True:
            if self._style_dirty.is_set():
                self._style_dirty.clear()
                self._enable_acrylic(self._hwnd, self.style)
                self._set_background_opacity(self._hwnd, self.style)
                if self._text_hwnd is not None:
                    win32gui.InvalidateRect(self._text_hwnd, None, False)
            changed = False
            while not self._queue.empty():
                self._lines.append(self._queue.get())
                changed = True
            if changed:
                if self._text_hwnd is not None:
                    win32gui.InvalidateRect(self._text_hwnd, None, False)
                    win32gui.UpdateWindow(self._text_hwnd)
            hwnd = self.target_hwnd
            bounds = self._client_bounds(hwnd) if hwnd else None
            if self._capture_suspended.is_set():
                self._hide_native_windows()
            elif bounds is not None:
                left, top, width, height = bounds
                style = self.style
                hud_width = min(style.width, max(180, width - 32))
                hud_height = min(style.height, max(48, height - 32))
                self._hud_size = hud_width, hud_height
                self._position_native_windows(left + 16, top + 16, hud_width, hud_height)
            elif hwnd is not None:
                # Never leave an orphaned HUD on the desktop after its game
                # process/window exits. The web host can attach it again later.
                self.detach()
                self.target_lost.set()
                self._hide_native_windows()
                if self._close_when_target_lost:
                    break
            win32gui.PumpWaitingMessages()
            Event().wait(0.05)
        if self._text_hwnd is not None:
            win32gui.DestroyWindow(self._text_hwnd)
        win32gui.DestroyWindow(self._hwnd)

    def _create_native_window(self) -> int:
        """Create separate Acrylic-background and transparent-text HUD layers."""

        instance = win32api.GetModuleHandle(None)
        class_name = f"GameSightHudBackground{ id(self) }"
        text_class_name = f"GameSightHudText{ id(self) }"
        self._window_procs.append(self._background_window_proc)
        self._window_procs.append(self._window_proc)
        window_class = win32gui.WNDCLASS()
        window_class.hInstance = instance
        window_class.lpszClassName = class_name
        window_class.lpfnWndProc = self._background_window_proc
        win32gui.RegisterClass(window_class)
        text_window_class = win32gui.WNDCLASS()
        text_window_class.hInstance = instance
        text_window_class.lpszClassName = text_class_name
        text_window_class.lpfnWndProc = self._window_proc
        win32gui.RegisterClass(text_window_class)
        style = win32con.WS_POPUP
        ex_style = win32con.WS_EX_TOPMOST | win32con.WS_EX_TOOLWINDOW | win32con.WS_EX_NOACTIVATE | win32con.WS_EX_LAYERED | win32con.WS_EX_TRANSPARENT
        hwnd = win32gui.CreateWindowEx(ex_style, class_name, "", style, self._x, self._y, *self._hud_size, 0, 0, instance, None)
        # This layer owns the Acrylic and its alpha. The text receives a distinct
        # color-keyed window below, so changing the background never fades glyphs.
        self._set_background_opacity(hwnd, self.style)
        self._enable_acrylic(hwnd, self.style)
        win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
        self._text_hwnd = win32gui.CreateWindowEx(ex_style, text_class_name, "", style, self._x, self._y, *self._hud_size, 0, 0, instance, None)
        win32gui.SetLayeredWindowAttributes(self._text_hwnd, win32api.RGB(0, 0, 0), 255, win32con.LWA_COLORKEY)
        win32gui.ShowWindow(self._text_hwnd, win32con.SW_SHOWNOACTIVATE)
        return hwnd

    def _background_window_proc(self, hwnd: int, message: int, wparam: int, lparam: int) -> int:
        if message == win32con.WM_NCHITTEST:
            return win32con.HTTRANSPARENT
        if message == win32con.WM_ERASEBKGND:
            return 1
        return win32gui.DefWindowProc(hwnd, message, wparam, lparam)

    def _hide_native_windows(self) -> None:
        for hwnd in (self._text_hwnd, self._hwnd):
            if hwnd is not None and ctypes.windll.user32.IsWindow(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_HIDE)

    def _position_native_windows(self, left: int, top: int, width: int, height: int) -> None:
        flags = win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW
        # Move background first, then the text layer so the latter remains on top.
        for hwnd in (self._hwnd, self._text_hwnd):
            if hwnd is not None:
                win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, left, top, width, height, flags)

    def _window_proc(self, hwnd: int, message: int, wparam: int, lparam: int) -> int:
        if message == win32con.WM_NCHITTEST:
            return win32con.HTTRANSPARENT
        if message == win32con.WM_ERASEBKGND:
            return 1
        if message == win32con.WM_PAINT:
            hdc, paint = win32gui.BeginPaint(hwnd)
            # 先用纯黑画刷将文字层清空（因为 RGB(0,0,0) 为透明色键，清空即还原全透明，彻底清除上一帧旧文字残留）
            client_rect = win32gui.GetClientRect(hwnd)
            black_brush = win32gui.GetStockObject(win32con.BLACK_BRUSH)
            win32gui.FillRect(hdc, client_rect, black_brush)

            style = self.style
            font_spec = win32gui.LOGFONT()
            font_spec.lfHeight = -style.font_size
            font_spec.lfFaceName = "Microsoft YaHei UI"
            font = win32gui.CreateFontIndirect(font_spec)
            previous_font = win32gui.SelectObject(hdc, font)
            win32gui.SetBkMode(hdc, win32con.TRANSPARENT)
            colors = {
                "TRACE": win32api.RGB(148, 163, 184),
                "DEBUG": win32api.RGB(147, 197, 253),
                "INFO": win32api.RGB(220, 252, 231),
                "WARNING": win32api.RGB(253, 230, 138),
                "ERROR": win32api.RGB(254, 202, 202),
            }
            line_height = style.font_size + 5
            for index, line in enumerate(self._lines):
                if 8 + index * line_height + style.font_size > self._hud_size[1]:
                    break
                level = (re.match(r"^\d{2}:\d{2}:\d{2}\s+\|\s+([A-Z]+)\s+\|", line) or [None, "INFO"])[1]
                win32gui.SetTextColor(hdc, colors.get(level, colors["INFO"]))
                # Render directly through GDI rather than a pywin32 text helper.
                # This keeps foreground glyphs outside the Acrylic blur path.
                visible_line = line[:80]
                ctypes.windll.gdi32.TextOutW(hdc, 10, 8 + index * line_height, visible_line, len(visible_line))
            win32gui.SelectObject(hdc, previous_font)
            win32gui.DeleteObject(font)
            win32gui.EndPaint(hwnd, paint)
            return 0
        return win32gui.DefWindowProc(hwnd, message, wparam, lparam)

    @staticmethod
    def _enable_acrylic(hwnd: int, style: HudStyle) -> None:
        class AccentPolicy(ctypes.Structure):
            _fields_ = [("state", ctypes.c_int), ("flags", ctypes.c_int), ("color", ctypes.c_uint), ("animation", ctypes.c_int)]
        class CompositionAttributeData(ctypes.Structure):
            _fields_ = [("attribute", ctypes.c_int), ("data", ctypes.c_void_p), ("size", ctypes.c_size_t)]
        alpha = round(style.acrylic_opacity * 255 / 100)
        # Win32 only exposes Acrylic on/off, not a blur-radius knob. Strength 0
        # disables blur; 1–3 retain Acrylic with progressively darker tint.
        tint = 0x14202A + (style.blur_strength - 1) * 0x040404
        accent = AccentPolicy(4 if style.blur_strength else 0, 0, (alpha << 24) | tint, 0)
        data = CompositionAttributeData(19, ctypes.cast(ctypes.pointer(accent), ctypes.c_void_p), ctypes.sizeof(accent))
        ctypes.windll.user32.SetWindowCompositionAttribute(hwnd, ctypes.byref(data))

    @staticmethod
    def _set_background_opacity(hwnd: int, style: HudStyle) -> None:
        alpha = round(style.background_opacity * 255 / 100)
        win32gui.SetLayeredWindowAttributes(hwnd, 0, alpha, win32con.LWA_ALPHA)

    @staticmethod
    def _client_bounds(hwnd: int) -> tuple[int, int, int, int] | None:
        """Return the target client rectangle in desktop coordinates."""

        if sys.platform != "win32" or not ctypes.windll.user32.IsWindow(hwnd):
            return None
        user32 = ctypes.windll.user32
        rect = wintypes.RECT()
        if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
            return None
        point = wintypes.POINT(0, 0)
        if not user32.ClientToScreen(hwnd, ctypes.byref(point)):
            return None
        return point.x, point.y, rect.right - rect.left, rect.bottom - rect.top
