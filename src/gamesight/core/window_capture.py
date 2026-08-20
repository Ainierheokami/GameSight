"""Windows Graphics Capture session for one HWND, producing BGR NumPy frames."""

from __future__ import annotations

import sys
from threading import Event, Lock

import numpy as np


class WindowGraphicsCapture:
    """Own a WGC session for a target HWND and retain only its latest frame."""

    def __init__(self, hwnd: int, fps: int = 30) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Window Graphics Capture is only available on Windows")
        from windows_capture import WindowsCapture

        self.hwnd = hwnd
        self._frame: np.ndarray | None = None
        self._frame_ready = Event()
        self._closed = Event()
        self._lock = Lock()
        capture = WindowsCapture(
            window_hwnd=hwnd,
            cursor_capture=False,
            draw_border=False,
            minimum_update_interval=max(1, round(1000 / max(1, min(120, fps)))),
        )

        @capture.event
        def on_frame_arrived(frame, _control) -> None:
            # The library's mapped buffer is valid only for this callback. Copy
            # once before handing it to another thread, discard alpha, and mark
            # the published snapshot immutable so readers can safely share it.
            latest = frame.frame_buffer[:, :, :3].copy()
            latest.setflags(write=False)
            with self._lock:
                self._frame = latest
            self._frame_ready.set()

        @capture.event
        def on_closed() -> None:
            self._closed.set()

        self._control = capture.start_free_threaded()

    def grab(self, timeout: float = 1.0) -> np.ndarray:
        if not self._frame_ready.wait(timeout):
            if self._closed.is_set():
                raise RuntimeError("Target window capture closed")
            raise TimeoutError("Timed out waiting for a window capture frame")
        with self._lock:
            if self._frame is None:
                raise RuntimeError("Window capture returned no frame")
            # The callback replaces (rather than mutates) this immutable array,
            # so a reader can retain it without a second full-frame copy.
            return self._frame

    def close(self) -> None:
        self._control.stop()
        self._control.wait()
