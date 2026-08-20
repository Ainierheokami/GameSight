"""Capture-source discovery and selection, independent of the capture backend."""
from __future__ import annotations
import ctypes
import sys
from ctypes import wintypes
from dataclasses import asdict, dataclass
from gamesight.core.contracts import Rect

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
    def __init__(self) -> None: self._selected: CaptureSource | None = None
    def sources(self) -> list[CaptureSource]: return discover_sources()
    def select(self, source_id: str) -> CaptureSource:
        source = next((item for item in self.sources() if item.id == source_id), None)
        if source is None: raise KeyError(source_id)
        self._selected = source; return source
    @property
    def selected(self) -> CaptureSource | None: return self._selected
