"""Capture-source discovery and selection, independent of the capture backend."""
from __future__ import annotations
import ctypes
import sys
import threading
import time
from ctypes import wintypes
from dataclasses import asdict, dataclass, replace
from gamesight.capture.remote import (
    DEFAULT_FPS,
    SOURCE_PREFIX,
    RemoteCapture,
    RemoteDirectory,
    RemoteSettings,
    RemoteSettingsStore,
    describe,
)
from gamesight.core import view_only
from gamesight.core.capture import capture_screen
from gamesight.core.contracts import Rect
from gamesight.core.window_capture import WindowGraphicsCapture
from gamesight.window_match import window_matches

@dataclass(frozen=True, slots=True)
class CaptureSource:
    id: str
    kind: str
    label: str
    bounds: Rect
    hwnd: int | None = None
    process_name: str | None = None
    view_only: bool = False  # 远程画面：只能看
    status: str = ""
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
    def __init__(self, remote_settings: RemoteSettingsStore | None = None) -> None:
        """没给 ``remote_settings`` 就没有远程来源。"""
        self._selected: CaptureSource | None = None
        self._window_capture: WindowGraphicsCapture | None = None
        self._remote_settings = remote_settings
        self._remote_directory = RemoteDirectory(remote_settings) if remote_settings is not None else None
        self._remote_capture: RemoteCapture | None = None
        self._remote_fps = DEFAULT_FPS
        self._rebuild_not_before: float = 0.0
        self.fps = 30
        self._switch = threading.RLock()  # 换来源一次只做一件，连点两下也只要一次画面
        view_only.watch(self)
    def sources(self) -> list[CaptureSource]: return discover_sources()

    def all_sources(self) -> list[CaptureSource]:
        """本机的加上远程的。找本机窗口时用 ``sources``，不为它去问远程接口。"""
        return [*self.sources(), *self.remote_sources()]

    def remote_sources(self) -> list[CaptureSource]:
        """远程协助里连着的电脑。没启用时不发请求。"""
        if self._remote_directory is None:
            return []
        return [
            CaptureSource(
                f"{SOURCE_PREFIX}{item['id']}",
                view_only.REMOTE_KIND,
                f"远程：{' '.join(str(item.get('name') or item['id']).split())[:60]}",
                Rect(0, 0, 0, 0),
                view_only=True,
                status=describe(item),
            )
            for item in self._remote_directory.items()
        ]

    def agent_may_watch(self) -> bool:
        return self._remote_settings is not None and self._remote_settings.load().agent_access

    def remote_info(self) -> dict[str, object]:
        enabled = self._remote_settings is not None and self._remote_settings.load().enabled
        return {"enabled": enabled, "error": self._remote_directory.error if enabled else ""}

    def save_remote_settings(self, settings: RemoteSettings) -> RemoteSettings:
        """存设置；地址、令牌变了或关掉时，正在看的远程画面也停。"""
        before = self._remote_settings.load()
        saved = self._remote_settings.save(settings)
        if replace(saved, agent_access=before.agent_access, identify=before.identify) != before:
            self._remote_directory.forget()
            if view_only.is_remote(self._selected):
                self.clear()
        return saved

    def _select_remote(self, source_id: str, view: dict[str, str] | None, ticket: str = "") -> CaptureSource:
        capture = self._remote_capture
        if self._selected is not None and self._selected.id == source_id and capture is not None and not capture.closed:
            if view is not None:
                if capture.control["state"]:
                    raise ValueError("正在操作这个窗口，先停止操作再换范围。")
                capture.change(view=view, ticket=ticket)
            return self._selected
        settings = self._remote_settings.load() if self._remote_settings is not None else None
        source = next((item for item in self.remote_sources() if item.id == source_id), None)
        if source is None or settings is None or not settings.enabled:
            raise KeyError(source_id)
        view = view or (capture.view if capture is not None and self._selected.id == source_id else None)
        self._selected = source  # 先占上，画面没来之前就不能操作本机了
        self._close_window_capture()
        self._close_remote_capture()
        self._remote_capture = RemoteCapture(settings, source_id.removeprefix(SOURCE_PREFIX), self._remote_fps, view, ticket)
        return source

    @property
    def remote_input(self):
        """能操作对方的窗口时是发键鼠的控制器，不能时是 None。"""
        capture = self._remote_capture
        return capture.input if capture is not None else None

    @property
    def remote_reconnecting(self) -> bool:
        capture = self._remote_capture
        return capture is not None and capture.reconnecting

    @property
    def remote_control(self) -> dict[str, str]:
        capture = self._remote_capture
        return capture.control if capture is not None else {}

    @property
    def remote_ended(self) -> str:
        """选着的远程画面已经停了时是原因，没停是空的。"""
        capture = self._remote_capture
        return capture.status if capture is not None and capture.closed else ""

    def operate_remote(self, window: str, title: str, game_id: str, *, source_id: str = "", ticket: str = "") -> None:
        """``source_id``：说好的是哪台；中途换了来源就不申请，免得问错人。"""
        with self._switch:
            capture = self._remote_capture
            if source_id and (self._selected is None or self._selected.id != source_id):
                raise RuntimeError("画面来源刚换了，没有申请。")
            if capture is None or capture.closed or not capture.live:
                raise RuntimeError("要先看得到对方的画面，才能申请操作。")
            capture.operate(window, title, game_id, ticket)

    def stop_operating_remote(self) -> None:
        """停下操作，这一场也结束；还想看就重新要画面。"""
        with self._switch:
            if self._remote_capture is not None and self._remote_capture.control["state"]:
                self._remote_capture.close("已停止操作")

    def selected_json(self) -> dict[str, object] | None:
        source, capture = self._selected, self._remote_capture
        if source is None:
            return None
        result = source.json()
        if view_only.is_remote(source) and capture is not None:
            width, height = capture.size or (0, 0)
            result.update(
                bounds={"x": 0, "y": 0, "width": width, "height": height},
                status=capture.status,
                live=capture.live,
                received_fps=capture.received_fps,
                received_kbps=capture.received_kbps,
                stopped=capture.closed,
                view=capture.view,
                control=capture.control,
                view_only=capture.control["state"] != "ready",
                note=f"{view_only.MESSAGE}。" if capture.control["state"] != "ready" else "对方同意了，能操作选好的窗口。",
            )
        return result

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

        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            candidates = [source for source in self.sources() if source.kind == "window"]
            for source in candidates:
                if window_matches(source.process_name, source.label, process_name=process, window_title=title):
                    return self.select(source.id)

            if time.monotonic() >= deadline:
                break
            time.sleep(max(0.05, float(poll_interval)))

        criteria = ", ".join(value for value in (process_name.strip(), window_title.strip()) if value)
        raise LookupError(f"No visible capture window matched: {criteria}")
    def select(self, source_id: str, view: dict[str, str] | None = None, *, ticket: str = "") -> CaptureSource:
        """``view`` 和 ``ticket`` 只对远程来源有用：看整屏还是哪个窗口、替谁要的。"""
        with self._switch:
            return self._select_remote(source_id, view, ticket) if source_id.startswith(SOURCE_PREFIX) else self._select_local(source_id)

    def _select_local(self, source_id: str) -> CaptureSource:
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
        self._close_remote_capture()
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

    def _close_remote_capture(self) -> None:
        capture, self._remote_capture = self._remote_capture, None
        if capture is not None:
            capture.close()

    def grab(self, timeout: float = 1.0):
        """Capture only the selected target window whenever WGC is available."""

        selected = self._selected
        if selected is None:
            raise RuntimeError("No capture source selected")
        if view_only.is_remote(selected):
            # 停了也不自己重新要画面，更不能退回去截本机桌面
            remote = self._remote_capture
            if remote is None:
                raise RuntimeError("远程画面停了，请重新选这个来源")
            return remote.grab(timeout)
        if self._window_capture is not None:
            if self._window_capture.closed:
                # The session died (target destroyed or device lost). Drop it
                # and try one rate-limited rebuild for transient device loss.
                self._close_window_capture()
                if (
                    selected.hwnd is not None
                    and time.monotonic() >= self._rebuild_not_before
                ):
                    self._rebuild_not_before = time.monotonic() + 2.0
                    self._start_window_capture(selected.hwnd)
            if self._window_capture is not None:
                return self._window_capture.grab(timeout)
        if selected.hwnd is not None:
            raise RuntimeError("Window Graphics Capture is unavailable for this target")
        return capture_screen(selected.bounds)

    def latest_frame_with_source(self, timeout: float = 1.0):
        """Return ``(frame, source)``, or ``(None, None)`` when the source yields no frame.

        Never falls back to a desktop screenshot: that would show whatever else
        is on the user's screen instead of the game.
        """
        selected = self._selected
        if selected is None:
            return None, None
        try:
            return self.grab(timeout), selected
        except Exception:
            return None, None

    def latest_frame(self, timeout: float = 1.0):
        """Latest frame of the selected source, or None when there is none."""
        frame, _source = self.latest_frame_with_source(timeout)
        return frame

    def close(self) -> None:
        self._close_window_capture()
        self._close_remote_capture()

    def clear(self) -> None:
        """Release the active capture session and forget its selected source."""

        with self._switch:
            self._selected = None
            self.close()

    def configure(self, fps: int) -> int:
        self.fps = max(1, min(120, int(fps)))
        self._remote_fps = self.fps  # 远程最多 30，超过的按 30
        remote = self._remote_capture
        if remote is not None:
            remote.change(fps=self.fps)
        if self._selected is not None and self._selected.hwnd is not None:
            # Rebuild the session so the new fps takes effect immediately.
            self._close_window_capture()
            self._start_window_capture(self._selected.hwnd)
        return self.fps
