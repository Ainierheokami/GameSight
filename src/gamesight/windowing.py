"""Native Windows window sizing primitives shared by hotkeys and MCP."""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from dataclasses import asdict, dataclass
from typing import Callable

# 串流软件自建的显示适配器名称（如 Sunshine 的 ZakoVDD），自动选游戏副屏时默认避开，防止抢占串流画面
_STREAMING_ADAPTER_HINTS = ("zako", "gameviewer")
_PARSEC_VDD_RELEASES_URL = "https://github.com/nomi-san/parsec-vdd/releases"


@dataclass(frozen=True, slots=True)
class MonitorInfo:
    """单个显示器或虚拟扩展屏的桌面坐标与适配器信息。"""

    index: int
    x: int
    y: int
    width: int
    height: int
    is_primary: bool
    device_name: str = ""
    adapter_name: str = ""

    def json(self) -> dict[str, object]:
        return asdict(self)


def _display_adapter_map(user32: ctypes.WinDLL) -> dict[str, str]:
    """通过 EnumDisplayDevicesW 建立 \\\\.\\DISPLAYx -> 适配器名称 的映射。"""

    class DisplayDeviceW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("DeviceName", wintypes.WCHAR * 32),
            ("DeviceString", wintypes.WCHAR * 128),
            ("StateFlags", wintypes.DWORD),
            ("DeviceID", wintypes.WCHAR * 128),
            ("DeviceKey", wintypes.WCHAR * 128),
        ]

    mapping: dict[str, str] = {}
    idx = 0
    while True:
        dev = DisplayDeviceW()
        dev.cb = ctypes.sizeof(dev)
        if not user32.EnumDisplayDevicesW(None, idx, ctypes.byref(dev), 0):
            break
        if dev.DeviceName:
            mapping[str(dev.DeviceName)] = str(dev.DeviceString or "")
        idx += 1
    return mapping


def list_monitors() -> list[MonitorInfo]:
    """枚举当前 Windows 桌面上的全部物理与虚拟显示器（含设备名与适配器名）。"""
    if sys.platform != "win32":
        return []
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    adapters = _display_adapter_map(user32)

    class MonitorInfoExW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
            ("szDevice", wintypes.WCHAR * 32),
        ]

    monitors: list[MonitorInfo] = []
    callback_type = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HMONITOR,
        wintypes.HDC,
        ctypes.POINTER(wintypes.RECT),
        wintypes.LPARAM,
    )

    def _collect(hmonitor: int, _hdc: int, _rect_ptr, _lparam: int) -> bool:
        info = MonitorInfoExW()
        info.cbSize = ctypes.sizeof(MonitorInfoExW)
        if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
            r = info.rcMonitor
            device = str(info.szDevice or "")
            monitors.append(
                MonitorInfo(
                    index=len(monitors),
                    x=int(r.left),
                    y=int(r.top),
                    width=int(r.right - r.left),
                    height=int(r.bottom - r.top),
                    is_primary=bool(info.dwFlags & 1),
                    device_name=device,
                    adapter_name=adapters.get(device, ""),
                )
            )
        return True

    user32.EnumDisplayMonitors(0, 0, callback_type(_collect), 0)
    return monitors


def window_hung(hwnd: int | None, user32: object = None) -> bool:
    """窗口真的卡住了：系统标成「未响应」，而且发消息过去也不回。

    只看系统的标记会误报：有的游戏在后台时不常取输入消息，几秒就被标上，其实消息随到随回。
    """
    if not hwnd or (user32 is None and sys.platform != "win32"):
        return False
    try:
        user32 = user32 or ctypes.windll.user32
        if not user32.IsHungAppWindow(int(hwnd)):
            return False
        result = ctypes.c_size_t()
        return not user32.SendMessageTimeoutW(int(hwnd), 0, 0, 0, 0, 500, ctypes.byref(result))  # WM_NULL
    except Exception:
        return False


def release_cursor_clip() -> bool:
    """立即解除游戏施加的 ClipCursor 锁鼠区域，允许光标离开目标窗口。"""
    if sys.platform != "win32":
        return False
    return bool(ctypes.windll.user32.ClipCursor(None))


def get_input_control_probe(managed_hwnds: set[int] | None = None) -> dict[str, object]:
    """检测当前光标是否被锁在游戏内或前台焦点是否正落在托管游戏窗口上（零侵入只读查询）。"""
    if sys.platform != "win32":
        return {"cursor_clipped": False, "foreground_on_managed": False, "foreground_hwnd": None}
    user32 = ctypes.windll.user32
    fg_hwnd = int(user32.GetForegroundWindow() or 0) or None
    fg_managed = bool(fg_hwnd and managed_hwnds and fg_hwnd in managed_hwnds)

    clipped = False
    try:
        clip_rect = wintypes.RECT()
        if user32.GetClipCursor(ctypes.byref(clip_rect)):
            virt_w = int(user32.GetSystemMetrics(78) or 0)  # SM_CXVIRTUALSCREEN
            virt_h = int(user32.GetSystemMetrics(79) or 0)  # SM_CYVIRTUALSCREEN
            clip_w = max(0, int(clip_rect.right - clip_rect.left))
            clip_h = max(0, int(clip_rect.bottom - clip_rect.top))
            if virt_w > 0 and virt_h > 0 and (clip_w < virt_w - 8 or clip_h < virt_h - 8):
                clipped = True
    except Exception:
        clipped = False

    return {
        "cursor_clipped": clipped,
        "foreground_on_managed": fg_managed,
        "foreground_hwnd": fg_hwnd,
    }


def capture_focus_snapshot() -> tuple[int | None, tuple[int, int] | None]:
    """记录当前前台窗口句柄与鼠标桌面坐标，供动作完成后立即归还。"""
    if sys.platform != "win32":
        return None, None
    user32 = ctypes.windll.user32
    hwnd = int(user32.GetForegroundWindow() or 0) or None
    pt = wintypes.POINT()
    pos = (int(pt.x), int(pt.y)) if user32.GetCursorPos(ctypes.byref(pt)) else None
    return hwnd, pos


def restore_focus_snapshot(
    prev_hwnd: int | None,
    prev_pos: tuple[int, int] | None,
    *,
    activator: Callable[[int], bool] | None = None,
) -> bool:
    """解除锁鼠并将焦点与鼠标坐标恢复到之前的工作窗口。"""
    if sys.platform != "win32":
        return False
    user32 = ctypes.windll.user32
    release_cursor_clip()
    restored = False
    if prev_hwnd and user32.IsWindow(int(prev_hwnd)):
        if activator is not None:
            restored = bool(activator(int(prev_hwnd)))
        else:
            restored = bool(user32.SetForegroundWindow(int(prev_hwnd)))
    if prev_pos is not None:
        user32.SetCursorPos(int(prev_pos[0]), int(prev_pos[1]))
    return restored


def _is_work_window(hwnd: int) -> bool:
    """能正常接收焦点的普通窗口；排除截图/串流软件盖在屏幕上的透明覆盖层和后台挂起的应用。"""
    user32 = ctypes.windll.user32
    ex_style = int(user32.GetWindowLongW(int(hwnd), -20))
    if ex_style & (0x00000020 | 0x00000080 | 0x08000000):  # TRANSPARENT | TOOLWINDOW | NOACTIVATE
        return False
    cloaked = wintypes.DWORD(0)
    try:
        ctypes.windll.dwmapi.DwmGetWindowAttribute(int(hwnd), 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
    except Exception:
        return True
    return not cloaked.value


def focus_is_on_primary(exclude: set[int] | None = None) -> bool:
    """前台窗口在主屏上，且不是 ``exclude`` 里的窗口。"""
    if sys.platform != "win32":
        return True
    user32 = ctypes.windll.user32
    hwnd = int(user32.GetForegroundWindow() or 0)
    rect = wintypes.RECT()
    if not hwnd or hwnd in (exclude or set()) or not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return False
    cx, cy = (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
    primary = next((m for m in list_monitors() if m.is_primary), None)
    return primary is None or (
        primary.x <= cx < primary.x + primary.width and primary.y <= cy < primary.y + primary.height
    )


def _find_primary_window(exclude_hwnd: int | None = None) -> int | None:
    """在主屏上寻找一个可见的常规工作窗口，作为 F12 紧急逃脱时的回切目标。"""
    if sys.platform != "win32":
        return None
    monitors = list_monitors()
    primary = next((m for m in monitors if m.is_primary), None)
    if primary is None:
        return None
    user32 = ctypes.windll.user32
    shell_hwnd = int(user32.GetShellWindow() or 0)
    desktop_hwnd = int(user32.GetDesktopWindow() or 0)
    found: list[int] = []
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _check(hwnd: int, _lparam: int) -> bool:
        if hwnd in {exclude_hwnd, shell_hwnd, desktop_hwnd}:
            return True
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        if user32.GetWindowTextLengthW(hwnd) <= 0 or not _is_work_window(hwnd):
            return True
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        cx = (rect.left + rect.right) // 2
        cy = (rect.top + rect.bottom) // 2
        if primary.x <= cx < primary.x + primary.width and primary.y <= cy < primary.y + primary.height:
            found.append(int(hwnd))
            return False
        return True

    user32.EnumWindows(callback_type(_check), 0)
    # 主屏上没有别的窗口就交给桌面，至少不留在看不见的游戏里
    return found[0] if found else (shell_hwnd or None)


def escape_to_primary_monitor(
    *,
    exclude_hwnd: int | None = None,
    preferred_hwnd: int | None = None,
    preferred_pos: tuple[int, int] | None = None,
    activator: Callable[[int], bool] | None = None,
) -> dict[str, object]:
    """紧急逃脱：解除 ClipCursor 锁鼠、切回主屏工作窗口并将鼠标归位到主屏。"""
    if sys.platform != "win32":
        return {"ok": False, "reason": "仅支持 Windows"}
    user32 = ctypes.windll.user32
    unlocked = release_cursor_clip()
    target_hwnd = preferred_hwnd if (preferred_hwnd and preferred_hwnd != exclude_hwnd and user32.IsWindow(int(preferred_hwnd))) else None
    if target_hwnd is None:
        target_hwnd = _find_primary_window(exclude_hwnd=exclude_hwnd)

    target_pos = preferred_pos
    if target_pos is None:
        primary = next((m for m in list_monitors() if m.is_primary), None)
        if primary is not None:
            target_pos = (primary.x + primary.width // 2, primary.y + primary.height // 2)
        else:
            target_pos = (int(user32.GetSystemMetrics(0)) // 2, int(user32.GetSystemMetrics(1)) // 2)

    focused = restore_focus_snapshot(target_hwnd, target_pos, activator=activator)
    return {
        "ok": True,
        "cursor_unlocked": unlocked,
        "restored_hwnd": target_hwnd,
        "cursor_pos": {"x": target_pos[0], "y": target_pos[1]},
        "focus_restored": focused,
    }


def _is_streaming_adapter(adapter_name: str) -> bool:
    lowered = (adapter_name or "").strip().lower()
    return any(hint in lowered for hint in _STREAMING_ADAPTER_HINTS)


def is_virtual_monitor(monitor: MonitorInfo) -> bool:
    """给游戏用的虚拟屏：不是主屏、不是串流软件的屏，也不是用户的第二块真实显示器。"""
    adapter = monitor.adapter_name.lower()
    return not monitor.is_primary and not _is_streaming_adapter(adapter) and ("parsec" in adapter or "virtual" in adapter)


def _pick_game_monitor(
    monitors: list[MonitorInfo],
    *,
    monitor_index: int | None = None,
    device_name: str = "",
) -> MonitorInfo:
    clean_dev = (device_name or "").strip().lower()
    if clean_dev:
        matched = next((m for m in monitors if m.device_name.lower() == clean_dev), None)
        if matched is None:
            raise ValueError(f"Unknown monitor device_name: {device_name}")
        return matched
    if monitor_index is not None:
        matched = next((m for m in monitors if m.index == int(monitor_index)), None)
        if matched is None:
            raise ValueError(f"Unknown monitor index: {monitor_index}")
        return matched

    # 自动选择游戏副屏：严格跳过主屏与串流适配器（如 ZakoVDD），优先选 Parsec/独立虚拟屏
    candidates = [m for m in monitors if not m.is_primary and not _is_streaming_adapter(m.adapter_name)]
    if not candidates:
        has_streaming = any(_is_streaming_adapter(m.adapter_name) for m in monitors)
        if has_streaming and len(monitors) <= 1:
            raise RuntimeError(
                "当前仅检测到串流主屏（如 Zako Display Adapter），为防止抢占串流画面已拒绝移动。"
                f"请先通过独立虚拟屏驱动（如 parsec-vdd: {_PARSEC_VDD_RELEASES_URL}）新增扩展屏，或显式指定 monitor_index。"
            )
        raise RuntimeError("没有可用的非串流副屏（可通过独立虚拟屏驱动创建，或显式指定 monitor_index / device_name）")
    parsec_first = next((m for m in candidates if "parsec" in m.adapter_name.lower() or "virtual" in m.adapter_name.lower()), None)
    return parsec_first or candidates[0]


def move_window_to_monitor(
    hwnd: int,
    monitor_index: int | None = None,
    *,
    device_name: str = "",
    hide_from_taskbar: bool = False,
) -> dict[str, object]:
    """把目标窗口挪到指定显示器（自动模式会避开主屏与 ZakoVDD 串流屏）并可选从任务栏隐藏。"""
    if sys.platform != "win32":
        raise RuntimeError("Window moving is only available on Windows")
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    if not user32.IsWindow(int(hwnd)):
        raise ValueError(f"Invalid window handle: {hwnd}")
    monitors = list_monitors()
    target = _pick_game_monitor(monitors, monitor_index=monitor_index, device_name=device_name)

    if user32.IsIconic(int(hwnd)):
        user32.ShowWindow(int(hwnd), 9)
    rect = wintypes.RECT()
    if not user32.GetWindowRect(int(hwnd), ctypes.byref(rect)):
        raise ctypes.WinError(ctypes.get_last_error())
    win_w = rect.right - rect.left
    win_h = rect.bottom - rect.top
    new_x = target.x + max(0, (target.width - win_w) // 2)
    new_y = target.y + max(0, (target.height - win_h) // 2)

    flags = 0x0001 | 0x0004 | 0x0010  # SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE
    if hide_from_taskbar:
        gwl_exstyle = -20
        ws_ex_toolwindow = 0x00000080
        ws_ex_appwindow = 0x00040000
        style = int(user32.GetWindowLongW(int(hwnd), gwl_exstyle))
        style = (style | ws_ex_toolwindow) & ~ws_ex_appwindow
        user32.SetWindowLongW(int(hwnd), gwl_exstyle, style)
        flags |= 0x0020  # SWP_FRAMECHANGED

    if not user32.SetWindowPos(int(hwnd), 0, new_x, new_y, 0, 0, flags):
        raise ctypes.WinError(ctypes.get_last_error())
    return {
        "moved": True,
        "hwnd": int(hwnd),
        "monitor": target.json(),
        "position": {"x": new_x, "y": new_y},
        "hide_from_taskbar": hide_from_taskbar,
    }


def parse_size(value: str) -> tuple[int, int]:
    """Parse a client resolution such as ``1920x1080``."""

    try:
        width_text, height_text = value.lower().split("x", maxsplit=1)
        width, height = int(width_text), int(height_text)
    except ValueError as error:
        raise ValueError("Size must look like 1920x1080") from error
    if not 64 <= width <= 16_384 or not 64 <= height <= 16_384:
        raise ValueError("Each size dimension must be between 64 and 16384")
    return width, height


def parse_aspect(value: str) -> tuple[int, int]:
    """Parse an aspect ratio such as ``16:9``."""

    try:
        width_text, height_text = value.split(":", maxsplit=1)
        width, height = int(width_text), int(height_text)
    except ValueError as error:
        raise ValueError("Aspect ratio must look like 16:9") from error
    if width < 1 or height < 1:
        raise ValueError("Aspect ratio values must be positive")
    return width, height


def outer_size_for_client(
    outer_size: tuple[int, int], client_size: tuple[int, int], requested_client: tuple[int, int]
) -> tuple[int, int]:
    """Calculate the outer-frame size needed for an exact client resolution."""

    outer_width, outer_height = outer_size
    client_width, client_height = client_size
    requested_width, requested_height = requested_client
    return outer_width - client_width + requested_width, outer_height - client_height + requested_height


@dataclass(frozen=True, slots=True)
class WindowResize:
    hwnd: int
    previous_client_size: tuple[int, int]
    client_size: tuple[int, int]

    def json(self) -> dict[str, object]:
        return {
            "hwnd": self.hwnd,
            "previous_client_size": {"width": self.previous_client_size[0], "height": self.previous_client_size[1]},
            "client_size": {"width": self.client_size[0], "height": self.client_size[1]},
        }


class WindowController:
    """Resize normal desktop windows without simulating a resize-handle drag."""

    SW_RESTORE = 9
    SWP_NOZORDER = 0x0004
    SWP_NOACTIVATE = 0x0010

    def _user32(self) -> ctypes.WinDLL:
        if sys.platform != "win32":
            raise RuntimeError("Window sizing is only available on Windows")
        return ctypes.WinDLL("user32", use_last_error=True)

    def foreground_handle(self) -> int:
        hwnd = int(self._user32().GetForegroundWindow())
        if not hwnd:
            raise RuntimeError("There is no foreground window")
        return hwnd

    def resize_foreground_client(self, width: int, height: int) -> WindowResize:
        return self.resize_client(self.foreground_handle(), width, height)

    def resize_foreground_aspect(self, ratio_width: int, ratio_height: int) -> WindowResize:
        hwnd = self.foreground_handle()
        current_width, _ = self._client_size(hwnd)
        return self.resize_client(hwnd, current_width, round(current_width * ratio_height / ratio_width))

    def resize_client(self, hwnd: int, width: int, height: int) -> WindowResize:
        """Resize a top-level window so its *content area* exactly matches size."""

        requested = parse_size(f"{width}x{height}")
        user32 = self._user32()
        if not user32.IsWindow(hwnd):
            raise ValueError(f"Invalid window handle: {hwnd}")
        if user32.IsZoomed(hwnd):
            user32.ShowWindow(hwnd, self.SW_RESTORE)

        outer_rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(outer_rect)):
            raise ctypes.WinError(ctypes.get_last_error())
        previous = self._client_size(hwnd)
        outer_width, outer_height = outer_rect.right - outer_rect.left, outer_rect.bottom - outer_rect.top
        new_width, new_height = outer_size_for_client((outer_width, outer_height), previous, requested)
        new_left = outer_rect.left + (outer_width - new_width) // 2
        new_top = outer_rect.top + (outer_height - new_height) // 2
        if not user32.SetWindowPos(
            hwnd, 0, new_left, new_top, new_width, new_height, self.SWP_NOZORDER | self.SWP_NOACTIVATE
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return WindowResize(hwnd=hwnd, previous_client_size=previous, client_size=requested)

    def client_size(self, hwnd: int) -> tuple[int, int]:
        return self._client_size(hwnd)

    def hold_client_size(self, hwnd: int, width: int, height: int, *, settle_seconds: float = 0.4) -> dict[str, object]:
        """Put the window's content area at ``width x height`` if it is not already.

        Games often re-apply their own saved resolution right after the window
        appears, so the size is read back after a short pause and set once more
        if the game undid it. The result says what happened; a window that still
        refuses (exclusive fullscreen, borderless that fills the monitor) is
        reported, not raised, so callers can carry on and tell the user.
        """

        import time

        user32 = self._user32()
        if not user32.IsWindow(hwnd):
            raise ValueError(f"Invalid window handle: {hwnd}")
        previous = self._client_size(hwnd)
        if previous == (width, height):
            return {"changed": False, "ok": True, "client_size": f"{width}x{height}"}
        if user32.IsIconic(hwnd):
            return {
                "changed": False,
                "ok": False,
                "client_size": f"{previous[0]}x{previous[1]}",
                "note": "窗口最小化了，没法调整大小；恢复窗口后会再试。",
            }
        current = previous
        for _attempt in range(2):
            self.resize_client(hwnd, width, height)
            time.sleep(max(0.0, settle_seconds))
            current = self._client_size(hwnd)
            if current == (width, height):
                break
        result: dict[str, object] = {
            "changed": True,
            "ok": current == (width, height),
            "previous_client_size": f"{previous[0]}x{previous[1]}",
            "client_size": f"{current[0]}x{current[1]}",
        }
        if current != (width, height):
            result["note"] = (
                f"游戏没接受 {width}x{height}（现在是 {current[0]}x{current[1]}）。"
                "多半是全屏或无边框全屏：在游戏设置里改成窗口模式，或把游戏内分辨率也设成这个值。"
            )
        return result

    def _client_size(self, hwnd: int) -> tuple[int, int]:
        rect = wintypes.RECT()
        if not self._user32().GetClientRect(hwnd, ctypes.byref(rect)):
            raise ctypes.WinError(ctypes.get_last_error())
        return rect.right - rect.left, rect.bottom - rect.top


def hold_game_window(game: object, hwnd: int | None) -> dict[str, object] | None:
    """Apply a game profile's ``window_size`` lock to ``hwnd``; None when no lock is set."""

    wanted = str(getattr(game, "window_size", "") or "").strip() if game is not None else ""
    if not wanted or not hwnd or sys.platform != "win32":
        return None
    width, height = parse_size(wanted)
    try:
        return WindowController().hold_client_size(int(hwnd), width, height)
    except Exception as error:  # access denied across integrity levels, window gone, ...
        return {"changed": False, "ok": False, "note": f"调整窗口大小失败: {error}"}
