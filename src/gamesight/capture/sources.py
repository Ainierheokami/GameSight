"""Capture-source discovery and selection, independent of the capture backend."""
from __future__ import annotations
import ctypes
import sys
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
        self.fps = 30
    def sources(self) -> list[CaptureSource]: return discover_sources()
    def select(self, source_id: str) -> CaptureSource:
        source = next((item for item in self.sources() if item.id == source_id), None)
        if source is None: raise KeyError(source_id)
        if self._window_capture is not None:
            self._window_capture.close()
            self._window_capture = None
        self._selected = source
        if source.hwnd is not None:
            try:
                self._window_capture = WindowGraphicsCapture(source.hwnd, self.fps)
            except Exception:
                # Some protected/minimized apps deny WGC. Keep the source
                # selectable so the caller can report that limitation.
                self._window_capture = None
        return source
    @property
    def selected(self) -> CaptureSource | None: return self._selected

    def grab(self, timeout: float = 1.0):
        """Capture only the selected target window whenever WGC is available."""

        if self._selected is None:
            raise RuntimeError("No capture source selected")
        if self._window_capture is not None:
            return self._window_capture.grab(timeout)
        if self._selected.hwnd is not None:
            raise RuntimeError("Window Graphics Capture is unavailable for this target")
        return capture_screen(self._selected.bounds)

    def latest_frame(self, timeout: float = 1.0):
        """Safely grab the latest frame from the selected source or fall back to screen capture."""
        try:
            if self._selected is not None:
                return self.grab(timeout)
        except Exception:
            pass
        try:
            return capture_screen()
        except Exception:
            return None

    def close(self) -> None:
        if self._window_capture is not None:
            self._window_capture.close()
            self._window_capture = None

    def clear(self) -> None:
        """Release the active capture session and forget its selected source."""

        self.close()
        self._selected = None

    def configure(self, fps: int) -> int:
        self.fps = max(1, min(120, int(fps)))
        if self._selected is not None:
            self.select(self._selected.id)
        return self.fps
