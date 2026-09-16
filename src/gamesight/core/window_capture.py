"""Windows Graphics Capture session for one HWND, producing BGR NumPy frames."""

from __future__ import annotations

import ctypes
import sys
from threading import Event, Lock, Thread
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from windows_capture import CaptureControl


class WindowGraphicsCapture:
    """Own a WGC session for a target HWND and retain only its latest frame.

    The native session must never outlive its target window: a stale session
    whose target died takes the whole process down on the next display-mode or
    device change (the Rust side aborts on DeviceLost/WindowClosed). Both the
    WGC ``on_closed`` event and an ``IsWindow`` watchdog therefore stop the
    native session as soon as the target is gone.
    """

    def __init__(self, hwnd: int, fps: int = 30) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Window Graphics Capture is only available on Windows")
        from windows_capture import WindowsCapture

        self.hwnd = hwnd
        self._frame: np.ndarray | None = None
        self._frame_ready = Event()
        self._closed = Event()
        self._watchdog_stop = Event()
        self._lock = Lock()
        self._stop_lock = Lock()
        self._control: CaptureControl | None = None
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
            # stop() joins the capture thread; that thread is the one running
            # this callback, so shut down from a detached helper instead.
            self._shutdown_native_async()

        self._control = capture.start_free_threaded()
        Thread(target=self._watch_target_window, name=f"wgc-watch-{hwnd}", daemon=True).start()

    @property
    def closed(self) -> bool:
        """Whether the session has ended (target window gone or stop requested)."""
        return self._closed.is_set()

    def _watch_target_window(self) -> None:
        """Fallback reaper: WGC Closed events do not always fire (e.g. hard-killed processes)."""
        user32 = ctypes.windll.user32 if sys.platform == "win32" else None
        while not self._watchdog_stop.wait(2.0):
            if self._closed.is_set():
                return
            if user32 is not None and not user32.IsWindow(self.hwnd):
                self._closed.set()
                self._shutdown_native_async()
                return

    def _shutdown_native_async(self) -> None:
        Thread(target=self._shutdown_native, name=f"wgc-stop-{self.hwnd}", daemon=True).start()

    def _shutdown_native(self) -> None:
        control = self._control
        if control is None:
            return
        with self._stop_lock:
            try:
                control.stop()
                control.wait()
            except Exception:
                pass

    def grab(self, timeout: float = 1.0) -> np.ndarray:
        if self._closed.is_set():
            raise RuntimeError("Target window capture closed")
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
        self._watchdog_stop.set()
        self._closed.set()
        self._shutdown_native()
