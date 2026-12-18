"""Capture-source discovery and selection, independent of the capture backend."""
from __future__ import annotations
import ctypes
import sys
import time
from ctypes import wintypes
from dataclasses import asdict, dataclass
from gamesight.core.capture import capture_screen
from gamesight.core.contracts import Rect
from gamesight.core.window_capture import WindowGraphicsCapture

@dataclass(frozen=True, slots=True)
class CaptureSource:
    id: str
    kind: str
    label: str
    bounds: Rect
    hwnd: int | None = None
    process_name: str | None = None
    def json(self) -> dict[str, object]: return {**asdict(self), "bounds": asdict(self.bounds)}

def discover_sources() -> list[CaptureSource]:
    if sys.platform != "win32": return []
    user32 = ctypes.windll.user32
    width, height = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
    result = [CaptureSource("monitor:0", "monitor", "主显示器", Rect(0, 0, width, height))]
    callback_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def process_name(hwnd: int) -> str | None:
        process_id = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id))
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, process_id.value)
        if not handle:
            return None
        try:
            path = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(path))
            if ctypes.windll.kernel32.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
                return path.value.rsplit("\\", 1)[-1].lower()
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
        return None

    def each(hwnd: int, _: int) -> bool:
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd): return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length < 1: return True
        title = ctypes.create_unicode_buffer(length + 1); user32.GetWindowTextW(hwnd, title, len(title))
        rect = wintypes.RECT(); user32.GetWindowRect(hwnd, ctypes.byref(rect))
        if rect.right - rect.left < 160 or rect.bottom - rect.top < 100: return True
        result.append(CaptureSource(f"window:{hwnd}", "window", title.value, Rect(rect.left, rect.top, rect.right-rect.left, rect.bottom-rect.top), hwnd=hwnd, process_name=process_name(hwnd)))
        return True
    user32.EnumWindows(callback_type(each), 0)
    return result

class CaptureManager:
    def __init__(self) -> None:
        self._selected: CaptureSource | None = None
        self._window_capture: WindowGraphicsCapture | None = None
        self._rebuild_not_before: float = 0.0
        self.fps = 30
    def sources(self) -> list[CaptureSource]: return discover_sources()

    def auto_select(
        self,
        process_name: str = "",
        window_title: str = "",
        *,
        timeout: float = 0.0,
        poll_interval: float = 0.25,
    ) -> CaptureSource:
        """Find and select a visible window by process name or title.

        Launching an application can create its top-level window a few seconds
        after the process starts. Polling here keeps callers from having to
        refresh the source list and click the new window manually.
        """

        process = process_name.strip().lower()
        title = window_title.strip().lower()
        if not process and not title:
            raise ValueError("process_name or window_title is required")

        process_stem = process.removesuffix(".exe")
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            candidates = [source for source in self.sources() if source.kind == "window"]
            for source in candidates:
                source_process = (source.process_name or "").lower()
                source_title = source.label.lower()
                process_match = bool(process) and (
                    source_process == process
                    or source_process == f"{process_stem}.exe"
                    or source_process.startswith(process_stem)
                )
                title_match = bool(title) and title in source_title
                if process_match or title_match:
                    return self.select(source.id)

            if time.monotonic() >= deadline:
                break
            time.sleep(max(0.05, float(poll_interval)))

        criteria = ", ".join(value for value in (process_name.strip(), window_title.strip()) if value)
        raise LookupError(f"No visible capture window matched: {criteria}")
    def select(self, source_id: str) -> CaptureSource:
        # Reuse the live session for the same target: re-creating a WGC session
        # per call (every window-related step calls select) churns native
        # stop/start cycles, which is the known crash path of the capture lib.
        current = self._window_capture
        if (
            self._selected is not None
            and self._selected.id == source_id
            and current is not None
            and not current.closed
        ):
            return self._selected
        source = next((item for item in self.sources() if item.id == source_id), None)
        if source is None: raise KeyError(source_id)
        self._close_window_capture()
        self._selected = source
        if source.hwnd is not None:
            self._start_window_capture(source.hwnd)
        return source
    @property
    def selected(self) -> CaptureSource | None: return self._selected

    def _start_window_capture(self, hwnd: int) -> None:
        try:
            self._window_capture = WindowGraphicsCapture(hwnd, self.fps)
        except Exception:
            # Some protected/minimized apps deny WGC. Keep the source
            # selectable so the caller can report that limitation.
            self._window_capture = None

    def _close_window_capture(self) -> None:
        if self._window_capture is not None:
            self._window_capture.close()
            self._window_capture = None

    def grab(self, timeout: float = 1.0):
        """Capture only the selected target window whenever WGC is available."""

        if self._selected is None:
            raise RuntimeError("No capture source selected")
        if self._window_capture is not None:
            if self._window_capture.closed:
                # The session died (target destroyed or device lost). Drop it
                # and try one rate-limited rebuild for transient device loss
                # before callers fall back to full-screen capture.
                self._close_window_capture()
                if (
                    self._selected.hwnd is not None
                    and time.monotonic() >= self._rebuild_not_before
                ):
                    self._rebuild_not_before = time.monotonic() + 2.0
                    self._start_window_capture(self._selected.hwnd)
            if self._window_capture is not None:
                return self._window_capture.grab(timeout)
        if self._selected.hwnd is not None:
            raise RuntimeError("Window Graphics Capture is unavailable for this target")
        return capture_screen(self._selected.bounds)

    def latest_frame_with_source(self, timeout: float = 1.0):
        """Return ``(frame, source)`` while preserving the real capture origin.

        A selected window can fall back to a desktop screenshot when WGC is
        unavailable. Returning ``None`` for the source in that case is
        intentional: callers must treat the frame as desktop coordinates and
        must not map it through the selected window client rectangle.
        """
        selected = self._selected
        if selected is not None:
            try:
                return self.grab(timeout), selected
            except Exception:
                # The fallback is a desktop frame, not a window-local frame.
                pass
        try:
            return capture_screen(), None
        except Exception:
            return None, None

    def latest_frame(self, timeout: float = 1.0):
        """Safely grab the latest frame from the selected source or fall back to screen capture."""
        frame, _source = self.latest_frame_with_source(timeout)
        return frame

    def close(self) -> None:
        self._close_window_capture()

    def clear(self) -> None:
        """Release the active capture session and forget its selected source."""

        self._selected = None
        self.close()

    def configure(self, fps: int) -> int:
        self.fps = max(1, min(120, int(fps)))
        if self._selected is not None and self._selected.hwnd is not None:
            # Rebuild the session so the new fps takes effect immediately.
            self._close_window_capture()
            self._start_window_capture(self._selected.hwnd)
        return self.fps
