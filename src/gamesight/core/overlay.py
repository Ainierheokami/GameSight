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
from datetime import datetime
from threading import Event, Lock, Thread

import win32api
import win32con
import win32gui


class OverlayLogHandler(logging.Handler):
    """Forwards formatted logging records to a :class:`LogOverlay`."""

    def __init__(self, overlay: "LogOverlay") -> None:
        super().__init__()
        self.overlay = overlay

    def emit(self, record: logging.LogRecord) -> None:
        self.overlay.write(self.format(record))


class LogOverlay:
    """Non-interactive, topmost log HUD running in its own UI thread.

    The target is intentionally an HWND instead of a game-specific concept:
    all game adapters can use the same overlay implementation.
    """

    def __init__(self, *, lines: int = 4, x: int = 24, y: int = 24, close_when_target_lost: bool = False) -> None:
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
        self._hud_size = (320, 96)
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
        self.start()

    def detach(self) -> None:
        """Keep the HUD running but stop following a particular window."""

        with self._lock:
            self._target_hwnd = None
        # A detached HUD must never remain at its previous desktop position.
        # The UI loop will show it again when a new target is attached.
        hwnd = self._hwnd
        if hwnd is not None and ctypes.windll.user32.IsWindow(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_HIDE)

    @property
    def target_hwnd(self) -> int | None:
        with self._lock:
            return self._target_hwnd

    def write(self, message: str) -> None:
        self._queue.put(self._format_line(message))

    @contextmanager
    def hidden_during_capture(self):
        """Temporarily hide the external HUD from desktop-duplication frames."""

        self._capture_suspended.set()
        if self._hwnd is not None and win32gui.IsWindow(self._hwnd):
            win32gui.ShowWindow(self._hwnd, win32con.SW_HIDE)
            # Let the desktop compositor publish a HUD-free frame before DXcam
            # reads it. This only affects explicit capture operations.
            time.sleep(0.06)
        try:
            yield
        finally:
            self._capture_suspended.clear()

    @staticmethod
    def _format_line(message: str, *, now: datetime | None = None) -> str:
        """Ensure every HUD row has a compact timestamp and level."""

        if re.match(r"^\d{2}:\d{2}:\d{2}\s+\|\s+[A-Z]+\s+\|", message):
            return message
        timestamp = (now or datetime.now()).strftime("%H:%M:%S")
        return f"{timestamp} | INFO  | {message}"

    def _run(self) -> None:
        self._hwnd = self._create_native_window()
        self._ready.set()
        while True:
            changed = False
            while not self._queue.empty():
                self._lines.append(self._queue.get())
                changed = True
            if changed:
                win32gui.InvalidateRect(self._hwnd, None, False)
                win32gui.UpdateWindow(self._hwnd)
            hwnd = self.target_hwnd
            bounds = self._client_bounds(hwnd) if hwnd else None
            if self._capture_suspended.is_set():
                win32gui.ShowWindow(self._hwnd, win32con.SW_HIDE)
            elif bounds is not None:
                left, top, width, height = bounds
                hud_width = min(340, max(220, width - 32))
                hud_height = min(104, max(50, height - 32))
                self._hud_size = hud_width, hud_height
                win32gui.SetWindowPos(self._hwnd, win32con.HWND_TOPMOST, left + 16, top + 16, hud_width, hud_height, win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW)
            elif hwnd is not None:
                # Never leave an orphaned HUD on the desktop after its game
                # process/window exits. The web host can attach it again later.
                self.detach()
                self.target_lost.set()
                win32gui.ShowWindow(self._hwnd, win32con.SW_HIDE)
                if self._close_when_target_lost:
                    break
            win32gui.PumpWaitingMessages()
            Event().wait(0.05)
        win32gui.DestroyWindow(self._hwnd)

    def _create_native_window(self) -> int:
        """Create a transparent-text native Acrylic HUD, without Tk widgets."""

        instance = win32api.GetModuleHandle(None)
        class_name = f"GameSightHud{ id(self) }"
        self._window_procs.append(self._window_proc)
        window_class = win32gui.WNDCLASS()
        window_class.hInstance = instance
        window_class.lpszClassName = class_name
        window_class.lpfnWndProc = self._window_proc
        win32gui.RegisterClass(window_class)
        style = win32con.WS_POPUP
        ex_style = win32con.WS_EX_TOPMOST | win32con.WS_EX_TOOLWINDOW | win32con.WS_EX_NOACTIVATE | win32con.WS_EX_LAYERED | win32con.WS_EX_TRANSPARENT
        hwnd = win32gui.CreateWindowEx(ex_style, class_name, "", style, self._x, self._y, *self._hud_size, 0, 0, instance, None)
        # Acrylic composes the background, while this explicit layer alpha keeps
        # GDI foreground text visible at full opacity.
        win32gui.SetLayeredWindowAttributes(hwnd, 0, 255, win32con.LWA_ALPHA)
        self._enable_acrylic(hwnd)
        win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
        return hwnd

    def _window_proc(self, hwnd: int, message: int, wparam: int, lparam: int) -> int:
        if message == win32con.WM_NCHITTEST:
            return win32con.HTTRANSPARENT
        if message == win32con.WM_ERASEBKGND:
            return 1
        if message == win32con.WM_PAINT:
            hdc, paint = win32gui.BeginPaint(hwnd)
            win32gui.SetBkMode(hdc, win32con.TRANSPARENT)
            colors = {
                "TRACE": win32api.RGB(148, 163, 184),
                "DEBUG": win32api.RGB(147, 197, 253),
                "INFO": win32api.RGB(220, 252, 231),
                "WARNING": win32api.RGB(253, 230, 138),
                "ERROR": win32api.RGB(254, 202, 202),
            }
            for index, line in enumerate(self._lines):
                level = (re.match(r"^\d{2}:\d{2}:\d{2}\s+\|\s+([A-Z]+)\s+\|", line) or [None, "INFO"])[1]
                win32gui.SetTextColor(hdc, colors.get(level, colors["INFO"]))
                # Render directly through GDI rather than a pywin32 text helper.
                # This keeps foreground glyphs outside the Acrylic blur path.
                visible_line = line[:80]
                ctypes.windll.gdi32.TextOutW(hdc, 10, 8 + index * 21, visible_line, len(visible_line))
            win32gui.EndPaint(hwnd, paint)
            return 0
        return win32gui.DefWindowProc(hwnd, message, wparam, lparam)

    @staticmethod
    def _enable_acrylic(hwnd: int) -> None:
        class AccentPolicy(ctypes.Structure):
            _fields_ = [("state", ctypes.c_int), ("flags", ctypes.c_int), ("color", ctypes.c_uint), ("animation", ctypes.c_int)]
        class CompositionAttributeData(ctypes.Structure):
            _fields_ = [("attribute", ctypes.c_int), ("data", ctypes.c_void_p), ("size", ctypes.c_size_t)]
        accent = AccentPolicy(4, 0, 0x1A14202A, 0)  # Acrylic blur, 10% dark blue-grey tint.
        data = CompositionAttributeData(19, ctypes.cast(ctypes.pointer(accent), ctypes.c_void_p), ctypes.sizeof(accent))
        ctypes.windll.user32.SetWindowCompositionAttribute(hwnd, ctypes.byref(data))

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
