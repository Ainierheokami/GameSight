"""A small Windows-friendly HUD for live automation logs.

The HUD is a borderless, click-through window.  When attached to an HWND it
tracks that window's *client area*, which makes it behave like an FPS overlay
rather than a desktop widget.
"""

from __future__ import annotations

import logging
import ctypes
import queue
import sys
import tkinter as tk
from collections import deque
from ctypes import wintypes
from threading import Event, Lock, Thread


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

    def __init__(self, *, lines: int = 8, x: int = 24, y: int = 24, close_when_target_lost: bool = False) -> None:
        self._lines = deque(maxlen=lines)
        self._queue: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._x, self._y = x, y
        self._ready = Event()
        self._started = False
        self._target_hwnd: int | None = None
        self._close_when_target_lost = close_when_target_lost
        self.target_lost = Event()
        self._lock = Lock()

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

    @property
    def target_hwnd(self) -> int | None:
        with self._lock:
            return self._target_hwnd

    def write(self, message: str) -> None:
        self._queue.put(message)

    def _run(self) -> None:
        root = tk.Tk()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.attributes("-alpha", 0.88)
        root.geometry(f"560x190+{self._x}+{self._y}")
        label = tk.Label(root, justify="left", anchor="nw", padx=14, pady=12, bg="#101514", fg="#cce8d9", font=("Consolas", 10), wraplength=530)
        label.pack(fill="both", expand=True)
        # Applying extended styles before Tk maps the window can keep it hidden
        # on some Windows builds.  Map it first, then enable click-through.
        root.update_idletasks()
        root.deiconify()
        root.after(100, lambda: self._make_click_through(root))
        self._ready.set()

        def pump() -> None:
            changed = False
            while not self._queue.empty():
                self._lines.append(self._queue.get())
                changed = True
            if changed:
                label.config(text="\n".join(self._lines))
            root.after(100, pump)

        def follow_target() -> None:
            hwnd = self.target_hwnd
            bounds = self._client_bounds(hwnd) if hwnd else None
            if bounds is not None:
                root.deiconify()
                left, top, width, height = bounds
                hud_width = min(560, max(240, width - 32))
                hud_height = min(190, max(70, height - 32))
                root.geometry(f"{hud_width}x{hud_height}+{left + 16}+{top + 16}")
            elif hwnd is not None:
                # Never leave an orphaned HUD on the desktop after its game
                # process/window exits. The web host can attach it again later.
                self.detach()
                self.target_lost.set()
                root.withdraw()
                if self._close_when_target_lost:
                    root.destroy()
                    return
            root.after(200, follow_target)

        pump()
        follow_target()
        root.mainloop()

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

    @staticmethod
    def _make_click_through(root: tk.Tk) -> None:
        """Apply Windows HUD styles so the game keeps receiving mouse input."""

        if sys.platform != "win32":
            return
        # WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        ex_style = 0x00080000 | 0x00000020 | 0x00000080 | 0x08000000
        hwnd = root.winfo_id()
        user32 = ctypes.windll.user32
        current = user32.GetWindowLongW(hwnd, -20)
        user32.SetWindowLongW(hwnd, -20, current | ex_style)
        user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0010)
