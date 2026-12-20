"""Watch windows without touching the capture source that scripts rely on."""

from __future__ import annotations

from dataclasses import dataclass
from threading import Lock, Thread
import time
from typing import Callable

import numpy as np

from gamesight.core.window_capture import WindowGraphicsCapture

_VIEW_FPS = 12
_IDLE_SECONDS = 10.0
_RETRY_SECONDS = 3.0


@dataclass(slots=True)
class _Session:
    capture: WindowGraphicsCapture
    opened_at: float
    used_at: float


class LiveViewer:
    """One capture session per watched window, closed once nobody asks for frames."""

    def __init__(self, open_capture: Callable[[int, int], WindowGraphicsCapture] = WindowGraphicsCapture) -> None:
        self._open = open_capture
        self._sessions: dict[int, _Session] = {}
        self._lock = Lock()
        self._sweeping = False

    def grab(self, hwnd: int, timeout: float = 2.0) -> np.ndarray:
        now = time.monotonic()
        with self._lock:
            session = self._sessions.get(hwnd)
            # A window that refuses capture ends its session at once; do not respawn on every poll
            if session is None or (session.capture.closed and now - session.opened_at > _RETRY_SECONDS):
                session = self._sessions[hwnd] = _Session(self._open(hwnd, _VIEW_FPS), now, now)
                if not self._sweeping:
                    self._sweeping = True
                    Thread(target=self._sweep, name="live-viewer-sweep", daemon=True).start()
            session.used_at = now
        return session.capture.grab(timeout)

    def _close_idle(self) -> bool:
        """Close unwatched sessions; False once none are left."""
        now = time.monotonic()
        with self._lock:
            idle = [hwnd for hwnd, item in self._sessions.items() if now - item.used_at > _IDLE_SECONDS]
            expired = [self._sessions.pop(hwnd) for hwnd in idle]
            self._sweeping = bool(self._sessions)
            more = self._sweeping
        for item in expired:
            item.capture.close()
        return more

    def _sweep(self) -> None:
        while True:
            time.sleep(2.0)
            if not self._close_idle():
                return

    def close(self) -> None:
        with self._lock:
            sessions, self._sessions = list(self._sessions.values()), {}
        for item in sessions:
            item.capture.close()
