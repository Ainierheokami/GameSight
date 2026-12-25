"""独立开源 Parsec 虚拟显示器驱动（parsec-vdd）的一键安装与 IOCTL 管理。

直接通过 Windows DeviceIoControl 控制 WHQL 签名的 ``Root\\Parsec\\VDA`` 驱动，
无需安装完整 Parsec 客户端，也不会触碰 Sunshine 的 ``Zako Display Adapter``。
驱动在最后一次心跳（ping）停止约 1 秒后自动拔除虚拟屏，因此由本模块维护
后台心跳线程并在退出时优雅清理。
"""

from __future__ import annotations

from collections.abc import Callable
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, replace
import os
from pathlib import Path
import subprocess
import sys
import threading
from threading import Event, RLock, Thread
import time
from urllib.request import Request, urlopen

from gamesight.core.logging_service import log_service
from gamesight.storage import app_paths
from gamesight.stray_windows import StrayWindows
from gamesight.vdd_device import DeviceReset
from gamesight.windowing import MonitorInfo, list_monitors, parse_size, release_cursor_clip

# 官方签名的 Parsec Virtual Display Driver 0.45 独立安装程序
PARSEC_VDD_DRIVER_URL = "https://builds.parsec.app/vdd/parsec-vdd-0.45.0.0.exe"
PARSEC_VDD_FILENAME = "parsec-vdd-0.45.0.0.exe"
PARSEC_VDD_RELEASES_URL = "https://github.com/nomi-san/parsec-vdd/releases"

# {00b41627-04c4-429e-a26e-0265cf50c8fa} (来自 nomi-san/parsec-vdd core/parsec-vdd.h)
_VDD_ADAPTER_GUID_BYTES = bytes.fromhex("2716b400c4049e42a26e0265cf50c8fa")
_VDD_ADAPTER_GUID = "00b41627-04c4-429e-a26e-0265cf50c8fa"
_VDD_IOCTL_ADD = 0x0022E004
_VDD_IOCTL_REMOVE = 0x0022A008
_VDD_IOCTL_UPDATE = 0x0022A00C
_VDD_IOCTL_VERSION = 0x0022E010
_VDD_MAX_DISPLAYS = 8
_HEARTBEAT_INTERVAL_SECONDS = 0.08
_WATCHDOG_INTERVAL_SECONDS = 0.8
# 串流软件连接/断开时会连着改好几次显示器布局，等它停下来再动手，免得互相打架
_TOPOLOGY_SETTLE_SECONDS = 3.0
_REATTACH_RETRY_SECONDS = 5.0
_RESTORE_MAX_ATTEMPTS = 8
_HUNG_FOCUS_SECONDS = 10.0
_LOST_AFTER_FAILED_PINGS = 3
_LOST_WARN_SECONDS = 60.0
_SCREENS_STEADY_SECONDS = 5.0
# 驱动反复崩溃时，第几次重建前等多久；一段时间内次数用完就先不建了
_REBUILD_DELAYS = (0.0, 10.0, 30.0, 60.0, 120.0)
_REBUILD_WINDOW_SECONDS = 1800.0
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


@dataclass(frozen=True, slots=True)
class ManagedVddWindow:
    """记录被 GameSight 移入/托管在独立虚拟屏上的窗口与所属进程。"""

    hwnd: int
    pid: int | None
    process_name: str = ""
    device_name: str = ""
    # 启动器之类的陪同窗口：游戏出现过并退出后，不再为它留着虚拟屏
    companion: bool = False

    def json(self) -> dict[str, object]:
        return {
            "hwnd": self.hwnd,
            "pid": self.pid,
            "process_name": self.process_name,
            "device_name": self.device_name,
        }


def _get_window_pid(hwnd: int) -> int | None:
    if sys.platform != "win32" or not hwnd:
        return None
    pid = wintypes.DWORD(0)
    ctypes.windll.user32.GetWindowThreadProcessId(int(hwnd), ctypes.byref(pid))
    return int(pid.value) or None


def _is_companion(pid: int | None, process_name: str) -> bool:
    """窗口的实际进程不是游戏本身（如启动器）；查不到进程时当作游戏，避免提前撤屏。"""
    wanted = (process_name or "").strip().lower().removesuffix(".exe")
    if not pid or not wanted:
        return False
    try:
        import psutil

        actual = psutil.Process(pid).name().lower().removesuffix(".exe")
    except Exception:
        return False
    return bool(actual) and actual != wanted


def _is_window_alive(hwnd: int) -> bool:
    if sys.platform != "win32" or not hwnd:
        return False
    return bool(ctypes.windll.user32.IsWindow(int(hwnd)))


def _is_process_alive(pid: int | None) -> bool:
    if sys.platform != "win32" or not pid:
        return False
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        # 部分跨权限或短暂句柄无法打开时，交由 _is_window_alive 兜底判定，避免误拆正在运行的窗口
        return True
    try:
        exit_code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return True
        return int(exit_code.value) == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    """窗口的 (x, y, 宽, 高)；最小化或已关闭时返回 None。"""
    user32 = ctypes.windll.user32
    rect = wintypes.RECT()
    if user32.IsIconic(int(hwnd)) or not user32.GetWindowRect(int(hwnd), ctypes.byref(rect)):
        return None
    return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top


def _place_window(hwnd: int, x: int, y: int, width: int, height: int) -> bool:
    """不抢焦点地放好窗口；窗口未响应时先不动（同步调用会一起卡住）。"""
    user32 = ctypes.windll.user32
    if user32.IsHungAppWindow(int(hwnd)):
        return False
    return bool(user32.SetWindowPos(int(hwnd), 0, x, y, width, height, 0x0004 | 0x0010))  # NOZORDER | NOACTIVATE


def _is_hung_foreground(hwnd: int) -> bool:
    user32 = ctypes.windll.user32
    return int(user32.GetForegroundWindow() or 0) == int(hwnd) and bool(user32.IsHungAppWindow(int(hwnd)))


def _monitor_at(monitors: list[MonitorInfo], rect: tuple[int, int, int, int]) -> MonitorInfo | None:
    cx, cy = rect[0] + rect[2] // 2, rect[1] + rect[3] // 2
    return next((m for m in monitors if m.x <= cx < m.x + m.width and m.y <= cy < m.y + m.height), None)


def _release_cursor_on_teardown() -> None:
    try:
        release_cursor_clip()
    except Exception as error:
        log_service.debug("CAPTURE", f"卸载虚拟屏后解除锁鼠略过: {error}")


class _Guid(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _Overlapped(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_void_p),
        ("InternalHigh", ctypes.c_void_p),
        ("Offset", wintypes.DWORD),
        ("OffsetHigh", wintypes.DWORD),
        ("hEvent", wintypes.HANDLE),
    ]


class _Point(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class _DevModePrinter(ctypes.Structure):
    _fields_ = [
        ("dmOrientation", ctypes.c_short),
        ("dmPaperSize", ctypes.c_short),
        ("dmPaperLength", ctypes.c_short),
        ("dmPaperWidth", ctypes.c_short),
        ("dmScale", ctypes.c_short),
        ("dmCopies", ctypes.c_short),
        ("dmDefaultSource", ctypes.c_short),
        ("dmPrintQuality", ctypes.c_short),
    ]


class _DevModeDisplay(ctypes.Structure):
    _fields_ = [
        ("dmPosition", _Point),
        ("dmDisplayOrientation", wintypes.DWORD),
        ("dmDisplayFixedOutput", wintypes.DWORD),
    ]


class _DevModeUnion(ctypes.Union):
    _fields_ = [("s1", _DevModePrinter), ("s2", _DevModeDisplay)]


class _DevModeW(ctypes.Structure):
    _anonymous_ = ("u1",)
    _fields_ = [
        ("dmDeviceName", wintypes.WCHAR * 32),
        ("dmSpecVersion", wintypes.WORD),
        ("dmDriverVersion", wintypes.WORD),
        ("dmSize", wintypes.WORD),
        ("dmDriverExtra", wintypes.WORD),
        ("dmFields", wintypes.DWORD),
        ("u1", _DevModeUnion),
        ("dmColor", ctypes.c_short),
        ("dmDuplex", ctypes.c_short),
        ("dmYResolution", ctypes.c_short),
        ("dmTTOption", ctypes.c_short),
        ("dmCollate", ctypes.c_short),
        ("dmFormName", wintypes.WCHAR * 32),
        ("dmLogPixels", wintypes.WORD),
        ("dmBitsPerPel", wintypes.DWORD),
        ("dmPelsWidth", wintypes.DWORD),
        ("dmPelsHeight", wintypes.DWORD),
        ("dmDisplayFlags", wintypes.DWORD),
        ("dmDisplayFrequency", wintypes.DWORD),
        ("dmICMMethod", wintypes.DWORD),
        ("dmICMIntent", wintypes.DWORD),
        ("dmMediaType", wintypes.DWORD),
        ("dmDitherType", wintypes.DWORD),
        ("dmReserved1", wintypes.DWORD),
        ("dmReserved2", wintypes.DWORD),
        ("dmPanningWidth", wintypes.DWORD),
        ("dmPanningHeight", wintypes.DWORD),
    ]


def _parsec_vdd_guid() -> _Guid:
    return _Guid.from_buffer_copy(_VDD_ADAPTER_GUID_BYTES)


def find_parsec_vdd_device_paths() -> list[str]:
    """枚举当前系统上已就绪的 Parsec Virtual Display Adapter 设备接口路径。"""
    if sys.platform != "win32":
        return []
    cfgmgr32 = ctypes.windll.cfgmgr32
    guid = _parsec_vdd_guid()
    buf_len = wintypes.DWORD(0)
    res = cfgmgr32.CM_Get_Device_Interface_List_SizeW(ctypes.byref(buf_len), ctypes.byref(guid), None, 0)
    if res != 0 or buf_len.value <= 1:
        return []
    buf = ctypes.create_unicode_buffer(buf_len.value)
    res = cfgmgr32.CM_Get_Device_Interface_ListW(ctypes.byref(guid), None, buf, buf_len, 0)
    if res != 0:
        return []
    raw = ctypes.wstring_at(buf, buf_len.value)
    return [item for item in raw.split("\x00") if item]


def _open_vdd_handle(device_path: str) -> int:
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateFileW.restype = wintypes.HANDLE
    generic_rw = 0x80000000 | 0x40000000
    share_rw = 0x00000001 | 0x00000002
    open_existing = 3
    flags = 0x00000080 | 0x20000000 | 0x40000000 | 0x80000000
    handle = int(kernel32.CreateFileW(device_path, generic_rw, share_rw, None, open_existing, flags, None) or 0)
    invalid = ctypes.c_void_p(-1).value
    if not handle or handle == invalid:
        raise OSError("无法打开 Parsec Virtual Display 设备句柄")
    return handle


def _close_vdd_handle(handle: int | None) -> None:
    if sys.platform == "win32" and handle:
        ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(handle))


def _vdd_ioctl(handle: int, code: int, data: bytes = b"", *, timeout_ms: int = 5000) -> int:
    kernel32 = ctypes.windll.kernel32
    in_buf = (ctypes.c_ubyte * 32)()
    for idx, byte in enumerate(data[:32]):
        in_buf[idx] = byte
    out_val = wintypes.DWORD(0)
    overlapped = _Overlapped()
    overlapped.hEvent = kernel32.CreateEventW(None, True, False, None)
    if not overlapped.hEvent:
        raise OSError("CreateEventW 失败")
    try:
        kernel32.DeviceIoControl(
            wintypes.HANDLE(handle),
            wintypes.DWORD(code),
            ctypes.byref(in_buf),
            32,
            ctypes.byref(out_val),
            ctypes.sizeof(out_val),
            None,
            ctypes.byref(overlapped),
        )
        transferred = wintypes.DWORD(0)
        ok = kernel32.GetOverlappedResultEx(
            wintypes.HANDLE(handle),
            ctypes.byref(overlapped),
            ctypes.byref(transferred),
            timeout_ms,
            False,
        )
        if not ok:
            kernel32.CancelIoEx(wintypes.HANDLE(handle), ctypes.byref(overlapped))  # 别让迟到的结果写进已经释放的内存
            raise OSError("Parsec VDD DeviceIoControl 超时或失败")
        return int(out_val.value)
    finally:
        kernel32.CloseHandle(overlapped.hEvent)


def set_display_mode(device_name: str, width: int, height: int, refresh_rate: int = 60) -> bool:
    """使用 Win32 ChangeDisplaySettingsExW 设定指定显示器的固定分辨率与刷新率。"""
    if sys.platform != "win32" or not device_name:
        return False
    user32 = ctypes.windll.user32
    dm = _DevModeW()
    dm.dmSize = ctypes.sizeof(_DevModeW)
    if not user32.EnumDisplaySettingsW(device_name, -1, ctypes.byref(dm)):
        return False
    dm.dmPelsWidth = int(width)
    dm.dmPelsHeight = int(height)
    dm.dmDisplayFrequency = int(refresh_rate)
    # DM_PELSWIDTH (0x80000) | DM_PELSHEIGHT (0x100000) | DM_DISPLAYFREQUENCY (0x400000)
    dm.dmFields = 0x80000 | 0x100000 | 0x400000
    # CDS_UPDATEREGISTRY = 1
    result = int(user32.ChangeDisplaySettingsExW(device_name, ctypes.byref(dm), None, 1, None))
    return result == 0


def current_display_mode(device_name: str) -> tuple[int, int, int] | None:
    """显示器现在的（宽, 高, 刷新率）。"""
    if sys.platform != "win32" or not device_name:
        return None
    dm = _DevModeW()
    dm.dmSize = ctypes.sizeof(_DevModeW)
    if not ctypes.windll.user32.EnumDisplaySettingsW(device_name, -1, ctypes.byref(dm)):
        return None
    return int(dm.dmPelsWidth), int(dm.dmPelsHeight), int(dm.dmDisplayFrequency)


def _layout_of(monitors: list[MonitorInfo]) -> tuple[tuple[object, ...], ...]:
    return tuple((m.device_name, m.x, m.y, m.width, m.height) for m in monitors)


def _user_screens() -> dict[str, tuple[int, int, int]]:
    """用户自己的屏幕（虚拟屏以外的）现在各是什么分辨率。"""
    modes = {m.device_name: current_display_mode(m.device_name) for m in list_monitors() if "parsec" not in m.adapter_name.lower()}
    return {name: mode for name, mode in modes.items() if mode is not None}


def _cursor_position() -> tuple[int, int] | None:
    if sys.platform != "win32":
        return None
    point = wintypes.POINT()
    return (int(point.x), int(point.y)) if ctypes.windll.user32.GetCursorPos(ctypes.byref(point)) else None


def _keep_user_screens(
    before: dict[str, tuple[int, int, int]], cursor: tuple[int, int] | None = None, *, settle_seconds: float = 0.0,
) -> None:
    """加减虚拟屏后，把用户屏幕的分辨率改回去。

    Windows 按「现在接着哪几块屏」分别记布局，屏幕组合一变就套用上次那套；串流屏的分辨率跟着客户端走，
    上次的多半已经不对了，用户眼前的画面会突然变大变小。
    """
    deadline = time.monotonic() + settle_seconds
    while before:
        now = _user_screens()
        changed = {name: mode for name, mode in before.items() if name in now and now[name] != mode}
        for name, mode in changed.items():
            if set_display_mode(name, *mode):
                log_service.info("CAPTURE", f"🖥️ 屏幕 {name} 的分辨率被系统改成了 {now[name][0]}x{now[name][1]}，已改回 {mode[0]}x{mode[1]}。")
            else:
                log_service.warn("CAPTURE", f"🖥️ 屏幕 {name} 的分辨率被系统改成了 {now[name][0]}x{now[name][1]}，没能改回 {mode[0]}x{mode[1]}。")
        if changed and cursor is not None and _cursor_position() != cursor:
            ctypes.windll.user32.SetCursorPos(*cursor)  # 改布局时系统会把鼠标甩到屏幕正中
        if changed or time.monotonic() >= deadline:
            return
        time.sleep(0.1)


class _DisplayDeviceW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("DeviceName", wintypes.WCHAR * 32),
        ("DeviceString", wintypes.WCHAR * 128),
        ("StateFlags", wintypes.DWORD),
        ("DeviceID", wintypes.WCHAR * 128),
        ("DeviceKey", wintypes.WCHAR * 128),
    ]


def _attach_unattached_parsec_display(
    width: int,
    height: int,
    refresh_rate: int = 60,
    *,
    active_devices: set[str] | None = None,
) -> str | None:
    """主动将 Windows 留在未附加（Disconnected）状态的 Parsec 虚拟屏扩展挂载到桌面右侧。"""
    if sys.platform != "win32":
        return None
    try:
        from gamesight.platform_windows import enable_per_monitor_dpi_awareness

        enable_per_monitor_dpi_awareness()
    except Exception:
        pass

    user32 = ctypes.windll.user32
    existing = list_monitors()
    right_edge = max((m.x + m.width for m in existing), default=int(width))
    skip_devs = {name.lower() for name in (active_devices or set()) if name}

    idx = 0
    adapter = _DisplayDeviceW()
    adapter.cb = ctypes.sizeof(_DisplayDeviceW)
    while user32.EnumDisplayDevicesW(None, idx, ctypes.byref(adapter), 0):
        idx += 1
        dev_name = adapter.DeviceName
        if not dev_name or dev_name.lower() in skip_devs:
            continue
        if "parsec" not in adapter.DeviceString.lower():
            continue
        # 已附加到桌面的显示器跳过，只处理 Flags 未含 DISPLAY_DEVICE_ATTACHED_TO_DESKTOP (0x1) 的端口
        if adapter.StateFlags & 0x1:
            continue

        child = _DisplayDeviceW()
        child.cb = ctypes.sizeof(_DisplayDeviceW)
        if not user32.EnumDisplayDevicesW(dev_name, 0, ctypes.byref(child), 0) or child.StateFlags == 0:
            continue

        dm = _DevModeW()
        dm.dmSize = ctypes.sizeof(_DevModeW)
        if not user32.EnumDisplaySettingsW(dev_name, 0, ctypes.byref(dm)):
            continue

        dm.u1.s2.dmPosition.x = int(right_edge)
        dm.u1.s2.dmPosition.y = 0
        dm.dmPelsWidth = int(width)
        dm.dmPelsHeight = int(height)
        dm.dmDisplayFrequency = int(refresh_rate)
        # DM_POSITION (0x20) | DM_PELSWIDTH | DM_PELSHEIGHT | DM_DISPLAYFREQUENCY
        dm.dmFields = 0x20 | 0x80000 | 0x100000 | 0x400000
        # CDS_UPDATEREGISTRY (0x1) | CDS_NORESET (0x10000000), 再提交空变更生效拓扑
        r1 = int(user32.ChangeDisplaySettingsExW(dev_name, ctypes.byref(dm), None, 0x00000001 | 0x10000000, None))
        r2 = int(user32.ChangeDisplaySettingsExW(None, None, None, 0, None))
        if r1 == 0 and r2 == 0:
            log_service.info("CAPTURE", f"🖥️ 已主动扩展激活 Parsec 虚拟屏 {dev_name} ({width}x{height}@{refresh_rate})")
            return dev_name
    return None


def download_parsec_vdd_installer(cache_dir: Path | None = None, *, timeout: float = 30.0) -> Path:
    """下载官方签名的 Parsec VDD 安装包并缓存到 var/cache/vdd/。"""
    target_dir = cache_dir or (app_paths.var_dir / "cache" / "vdd")
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / PARSEC_VDD_FILENAME
    if target.is_file() and target.stat().st_size > 100_000:
        header = target.read_bytes()[:2]
        if header == b"MZ":
            return target
    request = Request(PARSEC_VDD_DRIVER_URL, headers={"User-Agent": "GameSight/1.0"})
    with urlopen(request, timeout=timeout) as response:
        payload = response.read()
    if len(payload) < 100_000 or payload[:2] != b"MZ":
        raise RuntimeError("下载的 Parsec VDD 安装包无效，请检查网络或手动安装。")
    tmp = target.with_suffix(".exe.tmp")
    tmp.write_bytes(payload)
    tmp.replace(target)
    return target


def _run_elevated_installer(installer: Path, timeout_seconds: float) -> None:
    """在非管理员进程下通过一次 Windows UAC 提权执行静默安装。"""
    from gamesight.core.script_runner import _process_is_elevated

    if _process_is_elevated() is True:
        proc = subprocess.run([str(installer), "/S"], capture_output=True, text=True, timeout=timeout_seconds)
        if proc.returncode != 0:
            raise RuntimeError(f"Parsec VDD 安装程序返回错误码 {proc.returncode}")
        return

    class ShellExecuteInfoW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("fMask", ctypes.c_ulong),
            ("hwnd", wintypes.HWND),
            ("lpVerb", wintypes.LPCWSTR),
            ("lpFile", wintypes.LPCWSTR),
            ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR),
            ("nShow", ctypes.c_int),
            ("hInstApp", wintypes.HINSTANCE),
            ("lpIDList", ctypes.c_void_p),
            ("lpClass", wintypes.LPCWSTR),
            ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD),
            ("hIconOrMonitor", wintypes.HANDLE),
            ("hProcess", wintypes.HANDLE),
        ]

    info = ShellExecuteInfoW()
    info.cbSize = ctypes.sizeof(ShellExecuteInfoW)
    info.fMask = 0x00000040  # SEE_MASK_NOCLOSEPROCESS
    info.lpVerb = "runas"
    info.lpFile = str(installer)
    info.lpParameters = "/S"
    info.lpDirectory = str(installer.parent)
    info.nShow = 0
    if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(info)):
        raise PermissionError("需要管理员权限安装 Parsec 虚拟显示器驱动（UAC 被取消或拒绝）")
    try:
        if info.hProcess:
            wait_ms = max(1000, int(timeout_seconds * 1000))
            ctypes.windll.kernel32.WaitForSingleObject(info.hProcess, wait_ms)
    finally:
        if info.hProcess:
            ctypes.windll.kernel32.CloseHandle(info.hProcess)


class ParsecVddManager:
    """管理独立 Parsec 虚拟显示器生命周期（含驱动安装、IOCTL 添加/移除、后台心跳与托管进程退出自动卸载）。"""

    def __init__(self, *, watch_interval_seconds: float = _WATCHDOG_INTERVAL_SECONDS) -> None:
        self._lock = RLock()
        self._mode = (1920, 1080, 60)
        self._focus_listeners: list[Callable[[set[int]], None]] = []
        self.strays = StrayWindows()
        self._reset_topology_state()
        self._handle: int | None = None
        self._lost_at: float | None = None  # 驱动崩溃、虚拟屏没了的时刻；等 Windows 把它拉起来再建一块
        self._lost_warned = False
        self._rebuilt_at: list[float] = []
        self.problem = ""  # 虚拟屏为什么还没恢复，给用户看的
        self.device_reset = DeviceReset()
        self._screens: tuple[dict[str, tuple[int, int, int]], float] | None = None  # 等恢复期间用户屏幕的样子，从何时起没变
        self._indices: list[int] = []
        self._managed_devices: dict[int, set[str]] = {}
        self._managed_windows: dict[int, ManagedVddWindow] = {}
        self._had_managed_windows: bool = False
        self._stop_event = Event()
        self._ping_thread: Thread | None = None
        self._watch_stop = Event()
        self._watch_thread: Thread | None = None
        self._watch_interval_seconds = max(0.05, float(watch_interval_seconds))
        self._teardown_listeners: list[Callable[[list[ManagedVddWindow]], None]] = []

    def _reset_topology_state(self) -> None:
        # 托管窗口上次正常时相对虚拟屏的位置和大小
        self._placements: dict[int, tuple[int, int, int, int]] = {}
        self._layout: tuple[tuple[object, ...], ...] | None = None
        self._layout_changed_at: float | None = None
        self._next_reattach_at = 0.0
        self._restore_attempts = 0
        self._hung_since: float | None = None
        self._had_game_window = False

    def add_focus_listener(self, listener: Callable[[set[int]], None]) -> None:
        """注册「焦点该还给主屏了」的回调，参数是托管窗口句柄。"""
        with self._lock:
            if listener not in self._focus_listeners:
                self._focus_listeners.append(listener)

    def _release_focus(self, hwnds: list[int]) -> None:
        for listener in list(self._focus_listeners):
            try:
                listener(set(hwnds))
            except Exception as error:
                log_service.debug("CAPTURE", f"归还主屏焦点略过: {error}")

    def _release_focus_if_hung(self, hwnds: list[int], now: float) -> None:
        if not any(_is_hung_foreground(hwnd) for hwnd in hwnds):
            self._hung_since = None
        elif self._hung_since is None:
            self._hung_since = now
        elif now - self._hung_since >= _HUNG_FOCUS_SECONDS:
            self._hung_since = None
            log_service.warn("CAPTURE", "🖥️ 虚拟屏里的游戏卡住了还占着焦点，把焦点还给主屏。")
            self._release_focus(hwnds)

    def display_missing(self) -> bool:
        """该有的虚拟屏现在不在桌面上（被串流踢掉，或驱动停了），正在接回。"""
        with self._lock:
            if not self._indices:
                return False
        return not any(self.is_managed_monitor(m) for m in list_monitors())

    def settling(self) -> bool:
        """屏幕布局刚变过（多半在切换串流），窗口还没放稳；这时别操作。"""
        with self._lock:
            if not self._indices or self._layout is None:
                return False
            if self._layout_changed_at is not None or self._lost_at is not None:
                return True
            known = self._layout
        return _layout_of(list_monitors()) != known

    def reattach_display(self) -> bool:
        """虚拟屏还插着、只是被踢出桌面时接回来；已经在桌面上或接回成功返回 True。"""
        monitors = list_monitors()
        if any(self.is_managed_monitor(m) for m in monitors):
            return True
        with self._lock:
            if not self._indices:
                return False
            width, height, hz = self._mode
        user_screens, cursor = _user_screens(), _cursor_position()
        attached = _attach_unattached_parsec_display(width, height, hz) is not None
        if attached:
            _keep_user_screens(user_screens, cursor, settle_seconds=0.5)
        return attached

    def keep_windows_on_display(self) -> None:
        """显示器布局变化（如串流重连）把虚拟屏踢出桌面后，接回虚拟屏并把游戏放回去。"""
        with self._lock:
            entries = [item.hwnd for item in self._managed_windows.values()]
        monitors = list_monitors()
        ours = [m for m in monitors if self.is_managed_monitor(m)]
        layout = _layout_of(monitors)
        now = time.monotonic()
        if layout != self._layout:
            if self._layout is not None:
                self._layout_changed_at = now
                self._restore_attempts = 0
                self._release_focus(entries)  # 串流刚连上时用户就要能点主屏，不等窗口放回去
            self._layout = layout

        self._release_focus_if_hung(entries, now)

        if self._layout_changed_at is None:
            for hwnd in entries:
                rect = _window_rect(hwnd)
                if rect is None:
                    continue
                home = _monitor_at(ours, rect)
                if home is None:
                    self._placements.pop(hwnd, None)  # 用户自己拖走的，不再管
                else:
                    self._placements[hwnd] = (rect[0] - home.x, rect[1] - home.y, rect[2], rect[3])
            return

        if now - self._layout_changed_at < _TOPOLOGY_SETTLE_SECONDS:
            return
        if not ours:
            if now >= self._next_reattach_at:
                self._next_reattach_at = now + _REATTACH_RETRY_SECONDS
                if self.reattach_display():
                    log_service.info("CAPTURE", "🖥️ 虚拟屏被移出桌面（多半是串流连接或断开），已重新接回。")
            return

        home = ours[0]
        misplaced = []
        for hwnd in entries:
            placement = self._placements.get(hwnd)
            if placement is None or _window_rect(hwnd) is None:
                continue
            target = (home.x + placement[0], home.y + placement[1], placement[2], placement[3])
            if _window_rect(hwnd) != target:
                misplaced.append((hwnd, target))
        if not misplaced:
            self._layout_changed_at = None
            self._release_focus(entries)
            return
        if self._restore_attempts >= _RESTORE_MAX_ATTEMPTS:
            log_service.warn("CAPTURE", f"🖥️ 没能把窗口 {[hwnd for hwnd, _ in misplaced]} 放回虚拟屏，先不再重试。")
            self._layout_changed_at = None
            return
        for hwnd, target in misplaced:
            if _place_window(hwnd, *target):
                self._restore_attempts += 1
                log_service.info("CAPTURE", f"🖥️ 已把窗口 [{hwnd}] 放回虚拟屏 {home.device_name}")

    def clear_strays(self, *, final: bool = False) -> None:
        """别的程序的窗口和用户的鼠标跑到虚拟屏上，就送回主屏。"""
        try:
            with self._lock:
                managed = {item.hwnd: item.pid for item in self._managed_windows.values()}
            monitors = list_monitors()
            ours = [m for m in monitors if self.is_managed_monitor(m)]
            self.strays.sweep(monitors, ours, managed, final=final)
            self.strays.return_cursor(monitors, ours)
        except Exception as error:
            log_service.debug("CAPTURE", f"清理虚拟屏上的窗口略过: {error}")

    def _ensure_handle(self) -> int:
        with self._lock:
            if self._handle:
                return self._handle
            paths = find_parsec_vdd_device_paths()
            if not paths:
                raise RuntimeError("尚未安装 Parsec 独立虚拟屏驱动（Root\\Parsec\\VDA），请先执行一键安装。")
            self._handle = _open_vdd_handle(paths[0])
            return self._handle

    def _ensure_heartbeat(self) -> None:
        with self._lock:
            if self._ping_thread is not None and self._ping_thread.is_alive():
                return
            self._stop_event.clear()
            self._ping_thread = Thread(target=self._heartbeat_loop, name="gamesight-parsec-vdd-ping", daemon=True)
            self._ping_thread.start()

    def _heartbeat_loop(self) -> None:
        failed = 0
        while not self._stop_event.wait(_HEARTBEAT_INTERVAL_SECONDS):
            with self._lock:
                handle = self._handle
                has_displays = bool(self._indices)
            if not handle or not has_displays:
                return
            try:
                _vdd_ioctl(handle, _VDD_IOCTL_UPDATE, timeout_ms=1000)
                failed = 0
            except Exception as error:
                failed += 1
                log_service.debug("CAPTURE", f"Parsec VDD 心跳异常: {error}")
                if failed >= _LOST_AFTER_FAILED_PINGS or not find_parsec_vdd_device_paths():
                    self._driver_lost(handle)
                    return

    def _driver_lost(self, handle: int) -> None:
        """驱动崩溃了：旧句柄不放手，Windows 就没法把它重新启动。"""

        with self._lock:
            if self._handle != handle:
                return
            self._handle, self._lost_at, self._lost_warned, self._screens = None, time.monotonic(), False, None
        _close_vdd_handle(handle)
        log_service.warn("CAPTURE", "🖥️ 虚拟屏驱动停了（多半是切换串流时崩溃），等它恢复后重新建虚拟屏。")

    def _waiting_to_rebuild(self) -> bool:
        """刚建好又崩溃，隔得越来越久再建；短时间里次数用完就等。"""

        assert self._lost_at is not None
        now = time.monotonic()
        self._rebuilt_at = [at for at in self._rebuilt_at if now - at < _REBUILD_WINDOW_SECONDS]
        times = len(self._rebuilt_at)
        if times >= len(_REBUILD_DELAYS):
            self.problem = f"虚拟屏驱动半小时内崩溃了 {times + 1} 次，先不再重建"
            return True
        if now - self._lost_at < _REBUILD_DELAYS[times]:
            self.problem = f"虚拟屏驱动又停了，隔 {_REBUILD_DELAYS[times]:.0f} 秒再重建"
            return True
        return False

    def try_again(self) -> None:
        """用户点了「重试」：次数清零，马上再来。"""
        with self._lock:
            self._rebuilt_at.clear()
            self.device_reset.clear()

    # ---- 交给守护进程、再接回来 ----

    def managed_windows(self) -> list[ManagedVddWindow]:
        with self._lock:
            return list(self._managed_windows.values())

    def display_state(self) -> dict[str, object]:
        with self._lock:
            return {
                "indices": list(self._indices),
                "mode": list(self._mode),
                "devices": {str(index): sorted(names) for index, names in self._managed_devices.items()},
            }

    def adopt(self, display: dict[str, object], windows: list[tuple[int, int]]) -> bool:
        """接手另一个进程建的虚拟屏和上面的窗口；屏掉了也没关系，心跳发现后会重建。"""
        indices = [int(index) for index in display.get("indices") or ()]  # type: ignore[union-attr]
        if not indices:
            return False
        with self._lock:
            if self._indices:
                return False
            self._indices = indices
            mode = display.get("mode")
            if isinstance(mode, (list, tuple)) and len(mode) == 3:
                self._mode = (int(mode[0]), int(mode[1]), int(mode[2]))
            devices = display.get("devices")
            self._managed_devices = {int(k): set(v) for k, v in devices.items()} if isinstance(devices, dict) else {}
            try:
                self._ensure_handle()
            except (OSError, RuntimeError):
                self._lost_at = time.monotonic()  # 驱动现在不在，等它回来重建
            else:
                self._ensure_heartbeat()
        for hwnd, pid in windows:
            self.register_managed_window(hwnd, pid=pid)
        self._ensure_watchdog()
        return True

    def let_go(self) -> None:
        """不再管这块虚拟屏，但不拔它：另一个进程接着管。"""
        self._watch_stop.set()
        self._stop_event.set()
        with self._lock:
            handle, self._handle, self._lost_at = self._handle, None, None
            self._indices.clear()
            self._managed_devices.clear()
            self._managed_windows.clear()
            self._had_managed_windows = False
            self._reset_topology_state()
        for thread in (self._ping_thread, self._watch_thread):
            if thread is not None and thread is not threading.current_thread():
                thread.join(2.0)
        _close_vdd_handle(handle)

    def _revive_display(self) -> bool:
        """驱动回来后按原来的大小重建虚拟屏，窗口由 keep_windows_on_display 放回去；还没回来返回 False。"""

        assert self._lost_at is not None
        # 换设备串流时主屏会变成新设备要的大小；还在变就加屏，会把旧的分辨率当成用户的改回去
        if self._waiting_to_rebuild():
            return False
        now, screens = time.monotonic(), _user_screens()
        if self._screens is None or self._screens[0] != screens:
            self._screens = (screens, now)
        if not find_parsec_vdd_device_paths():
            self.problem = self.device_reset.step(now - self._lost_at) or "虚拟屏驱动停了，正在等它恢复"
            if not self._lost_warned and now - self._lost_at >= _LOST_WARN_SECONDS:
                self._lost_warned = True
                log_service.warn("CAPTURE", f"🖥️ 虚拟屏 {_LOST_WARN_SECONDS:.0f} 秒还没恢复：{self.problem}。游戏先藏着，脚本停着等。")
            return False
        if not self.device_reset.healthy() or now - self._screens[1] < _SCREENS_STEADY_SECONDS:
            return False
        with self._lock:
            previous, devices = list(self._indices), dict(self._managed_devices)
            width, height, hz = self._mode
            self._indices.clear()
            self._managed_devices.clear()
            lost_at, self._lost_at = self._lost_at, None
        try:
            added = self.add_display(f"{width}x{height}", refresh_rate=hz)
        except Exception:
            with self._lock:  # 状态留着，下一轮再试
                handle, self._handle = self._handle, None
                self._indices, self._managed_devices, self._lost_at = previous, devices, lost_at
            _close_vdd_handle(handle)
            raise
        new = next((str(item["device_name"]) for item in added["new_monitors"]), "")
        with self._lock:
            for hwnd, item in list(self._managed_windows.items()):
                self._managed_windows[hwnd] = replace(item, device_name=new or item.device_name)
        self._rebuilt_at.append(time.monotonic())
        self.problem = ""
        self.device_reset.done()
        log_service.info("CAPTURE", "🖥️ 虚拟屏驱动恢复了，已重新建好虚拟屏。")
        return True

    def status(self) -> dict[str, object]:
        paths = find_parsec_vdd_device_paths()
        installed = bool(paths)
        version: int | None = None
        if installed:
            try:
                handle = self._ensure_handle()
                version = _vdd_ioctl(handle, _VDD_IOCTL_VERSION)
            except Exception:
                version = None
        with self._lock:
            active_indices = list(self._indices)
            managed_windows = [item.json() for item in self._managed_windows.values()]
        monitors = [m.json() for m in list_monitors()]
        parsec_monitors = [m for m in monitors if "parsec" in str(m.get("adapter_name", "")).lower()]
        return {
            "installed": installed,
            "device_paths": paths,
            "driver_version": version,
            "active_indices": active_indices,
            "managed_windows": managed_windows,
            "parsec_monitors": parsec_monitors,
            "monitors": monitors,
            "driver_url": PARSEC_VDD_DRIVER_URL,
            "releases_url": PARSEC_VDD_RELEASES_URL,
        }

    def install(self, *, cache_dir: Path | None = None, timeout_seconds: float = 60.0) -> dict[str, object]:
        """一键下载并静默安装开源/官方签名的 Parsec 虚拟显示器驱动。"""
        if sys.platform != "win32":
            raise RuntimeError("虚拟显示器驱动仅支持 Windows 10/11")
        paths = find_parsec_vdd_device_paths()
        if paths:
            return {"installed": True, "already_installed": True, **self.status()}

        log_service.info("SYSTEM", "正在下载并静默安装独立虚拟显示器驱动 (parsec-vdd 0.45)...")
        installer = download_parsec_vdd_installer(cache_dir=cache_dir)
        _run_elevated_installer(installer, timeout_seconds=timeout_seconds)

        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            paths = find_parsec_vdd_device_paths()
            if paths:
                break
            time.sleep(0.3)
        if not paths:
            raise RuntimeError("安装程序已执行，但未检测到 Root\\Parsec\\VDA 设备；可能需要重启系统或检查驱动签名。")

        log_service.info("SYSTEM", "✅ 独立虚拟显示器驱动 (Parsec VDD) 安装就绪，不会干扰 Sunshine 串流屏。")
        return {"installed": True, "already_installed": False, "installer_path": str(installer), **self.status()}

    def add_display(
        self,
        resolution: str = "1920x1080",
        *,
        refresh_rate: int = 60,
        settle_seconds: float = 6.0,
        auto_install: bool = False,
    ) -> dict[str, object]:
        """创建一块独立虚拟屏并固定到指定分辨率（如 1920x1080）。"""
        if self._lost_at is not None:
            raise RuntimeError("虚拟屏驱动刚停了，正在等它恢复。")
        width, height = parse_size(resolution)
        hz = max(30, min(240, int(refresh_rate)))

        if auto_install and not find_parsec_vdd_device_paths():
            self.install()

        before_devices = {m.device_name for m in list_monitors()}
        user_screens, cursor = _user_screens(), _cursor_position()
        with self._lock:
            if len(self._indices) >= _VDD_MAX_DISPLAYS:
                raise RuntimeError(f"虚拟显示器数量已达上限 ({_VDD_MAX_DISPLAYS})")
            handle = self._ensure_handle()
            idx = _vdd_ioctl(handle, _VDD_IOCTL_ADD)
            if idx < 0 or idx > 15:
                raise RuntimeError(f"Parsec VDD 添加显示器失败 (返回索引: {idx})")
            _vdd_ioctl(handle, _VDD_IOCTL_UPDATE)
            self._indices.append(idx)
            self._mode = (width, height, hz)
            self._ensure_heartbeat()

        deadline = time.monotonic() + max(0.0, float(settle_seconds))
        auto_attach_attempted = False
        auto_attach_after = time.monotonic() + min(0.8, max(0.0, float(settle_seconds)) * 0.25)
        new_monitors: list[MonitorInfo] = []
        while True:
            current = list_monitors()
            new_monitors = [m for m in current if m.device_name and m.device_name not in before_devices]
            if new_monitors:
                break
            if not auto_attach_attempted and time.monotonic() >= auto_attach_after:
                auto_attach_attempted = True
                try:
                    _attach_unattached_parsec_display(width, height, hz, active_devices=before_devices)
                except Exception as error:
                    log_service.debug("CAPTURE", f"主动扩展 Parsec 虚拟屏略过: {error}")
            if time.monotonic() >= deadline:
                break
            time.sleep(0.2)

        mode_applied = False
        for mon in new_monitors:
            if set_display_mode(mon.device_name, width, height, hz):
                mode_applied = True
        if mode_applied:
            time.sleep(0.25)
        _keep_user_screens(user_screens, cursor)

        final_monitors = list_monitors()
        new_dev_names = {
            m.device_name for m in final_monitors if m.device_name and m.device_name not in before_devices
        }
        with self._lock:
            if new_dev_names:
                self._managed_devices[idx] = {name.lower() for name in new_dev_names}
        added_info = [m.json() for m in final_monitors if m.device_name and m.device_name not in before_devices]
        self._ensure_watchdog()
        log_service.info("CAPTURE", f"🖥️ 已创建独立游戏虚拟屏 (index={idx}, 目标={width}x{height}@{hz})")
        return {
            "added": True,
            "vdd_index": idx,
            "resolution": f"{width}x{height}@{hz}",
            "mode_applied": mode_applied,
            "new_monitors": added_info,
            "monitors": [m.json() for m in final_monitors],
        }

    def add_teardown_listener(self, listener: Callable[[list[ManagedVddWindow]], None]) -> None:
        """注册当托管窗口退出触发虚拟屏自动卸载时的清理回调。"""
        with self._lock:
            if listener not in self._teardown_listeners:
                self._teardown_listeners.append(listener)

    def _is_managed_device_name(self, device_name: str, adapter_name: str = "") -> bool:
        with self._lock:
            if not self._indices:
                return False
            clean_dev = (device_name or "").strip().lower()
            if clean_dev and any(clean_dev in devs for devs in self._managed_devices.values()):
                return True
            if "parsec" in (adapter_name or "").strip().lower():
                return True
            return not clean_dev

    def is_managed_monitor(self, monitor: dict[str, object] | MonitorInfo | None) -> bool:
        """判断目标屏幕是否属于当前 GameSight 挂载托管的 Parsec 虚拟屏。"""
        if monitor is None:
            return False
        if isinstance(monitor, MonitorInfo):
            device_name = monitor.device_name
            adapter_name = monitor.adapter_name
        else:
            device_name = str(monitor.get("device_name") or "")
            adapter_name = str(monitor.get("adapter_name") or "")
        return self._is_managed_device_name(device_name, adapter_name)

    def register_managed_window(
        self,
        hwnd: int | None,
        *,
        process_name: str = "",
        device_name: str = "",
        adapter_name: str = "",
        pid: int | None = None,
    ) -> bool:
        """把移入 GameSight 托管虚拟屏的窗口登记进守护列表；全部退出后自动拔除虚拟屏。"""
        if not hwnd:
            return False
        with self._lock:
            if not self._indices:
                return False
            if device_name and not self._is_managed_device_name(device_name, adapter_name):
                return False
            clean_hwnd = int(hwnd)
            resolved_pid = pid if pid is not None else _get_window_pid(clean_hwnd)
            self._managed_windows[clean_hwnd] = ManagedVddWindow(
                hwnd=clean_hwnd,
                pid=resolved_pid,
                process_name=(process_name or "").strip(),
                device_name=(device_name or "").strip(),
                companion=_is_companion(resolved_pid, process_name),
            )
            self._had_managed_windows = True
            if not self._managed_windows[clean_hwnd].companion:
                self._had_game_window = True
            self._ensure_watchdog()
        return True

    def _ensure_watchdog(self) -> None:
        with self._lock:
            if self._watch_thread is not None and self._watch_thread.is_alive():
                return
            self._watch_stop.clear()
            self._watch_thread = Thread(
                target=self._watchdog_loop,
                name="gamesight-parsec-vdd-watchdog",
                daemon=True,
            )
            self._watch_thread.start()

    def _watchdog_loop(self) -> None:
        while not self._watch_stop.wait(self._watch_interval_seconds):
            with self._lock:
                should_continue = bool(self._indices)
            if not should_continue:
                return
            try:
                res = self.reconcile_managed_windows()
                if res.get("auto_removed"):
                    return
                if self._lost_at is not None and not self._revive_display():
                    continue
                self.keep_windows_on_display()
                self.clear_strays()
            except Exception as error:
                log_service.debug("CAPTURE", f"Parsec VDD 窗口守护异常: {error}")

    def reconcile_managed_windows(self) -> dict[str, object]:
        """检查已托管窗口/进程存活状态；全部退出时自动卸载由 GameSight 挂载的虚拟屏。"""
        with self._lock:
            if not self._indices:
                self._managed_windows.clear()
                self._had_managed_windows = False
                self._watch_stop.set()
                return {"auto_removed": False, "remaining": 0, "expired": []}
            entries = list(self._managed_windows.values())

        expired: list[ManagedVddWindow] = []
        for entry in entries:
            window_ok = _is_window_alive(entry.hwnd)
            process_ok = _is_process_alive(entry.pid) if entry.pid else True
            if not window_ok or not process_ok:
                expired.append(entry)

        listeners: list[Callable[[list[ManagedVddWindow]], None]] = []
        removed_info: dict[str, object] | None = None
        with self._lock:
            for item in expired:
                self._managed_windows.pop(item.hwnd, None)
            remaining = len(self._managed_windows)
            games_left = sum(not item.companion for item in self._managed_windows.values())
            finished = games_left == 0 if self._had_game_window else remaining == 0
            should_teardown = bool(self._had_managed_windows and finished and self._indices)
            if should_teardown:
                removed_info = self.remove_display("all")
                listeners = list(self._teardown_listeners)

        if should_teardown:
            _release_cursor_on_teardown()
            names = ", ".join(item.process_name or f"hwnd:{item.hwnd}" for item in expired)
            log_service.info(
                "CAPTURE",
                f"🖥️ 托管窗口/进程已退出 ({names or '目标已关闭'})，已自动卸载 GameSight 虚拟屏。",
            )
            for listener in listeners:
                try:
                    listener(expired)
                except Exception as error:
                    log_service.debug("CAPTURE", f"虚拟屏自动卸载后清理回调略过: {error}")
            return {
                "auto_removed": True,
                "removed_indices": (removed_info or {}).get("removed_indices", []),
                "remaining": 0,
                "expired": [item.json() for item in expired],
            }

        return {
            "auto_removed": False,
            "remaining": remaining,
            "expired": [item.json() for item in expired],
        }

    def remove_display(self, target: int | str = "all") -> dict[str, object]:
        """按索引倒序移除独立虚拟屏（或全部移除），不影响 Sunshine 串流屏。"""
        self.clear_strays(final=True)
        user_screens, cursor = _user_screens(), _cursor_position()
        with self._lock:
            if not self._indices or (not self._handle and self._lost_at is None):
                return {"removed": False, "reason": "当前没有由 GameSight 挂载的独立虚拟屏", "monitors": [m.json() for m in list_monitors()]}
            handle = self._handle
            key = str(target).strip().lower()
            if key in {"all", "*"}:
                to_remove = list(reversed(self._indices))
            else:
                idx = int(target)
                if idx not in self._indices:
                    raise ValueError(f"Unknown active VDD index: {idx}")
                to_remove = [idx]

            removed_devices: set[str] = set()
            for idx in to_remove:
                payload = bytes([(idx >> 8) & 0xFF, idx & 0xFF])
                try:
                    if handle:
                        _vdd_ioctl(handle, _VDD_IOCTL_REMOVE, payload)
                        _vdd_ioctl(handle, _VDD_IOCTL_UPDATE)
                except OSError:
                    if find_parsec_vdd_device_paths():
                        raise
                    # 驱动崩溃时屏已经没了，只剩清理自己的记录
                if idx in self._indices:
                    self._indices.remove(idx)
                removed_devices.update(self._managed_devices.pop(idx, set()))

            if not self._indices:
                self._managed_windows.clear()
                self._had_managed_windows = False
                self._reset_topology_state()
                self.strays.reset()
                self._watch_stop.set()
                self._stop_event.set()
                _close_vdd_handle(self._handle)
                self._handle = self._lost_at = None
            elif removed_devices:
                for hwnd, item in list(self._managed_windows.items()):
                    if item.device_name.lower() in removed_devices:
                        self._managed_windows.pop(hwnd, None)
        _keep_user_screens(user_screens, cursor, settle_seconds=1.5)
        log_service.info("CAPTURE", f"🖥️ 已卸载独立虚拟屏: {to_remove}")
        return {
            "removed": True,
            "removed_indices": to_remove,
            "monitors": [m.json() for m in list_monitors()],
        }

    def close(self) -> None:
        """退出时清理所有由本实例创建的虚拟屏并关闭句柄。"""
        self._watch_stop.set()
        with self._lock:
            has_any = bool(self._handle and self._indices)
        if has_any:
            try:
                self.remove_display("all")
            except Exception:
                pass
        with self._lock:
            self._stop_event.set()
            self._watch_stop.set()
            _close_vdd_handle(self._handle)
            self._handle = self._lost_at = None
            self._indices.clear()
            self._managed_devices.clear()
            self._managed_windows.clear()
            self._had_managed_windows = False


parsec_vdd_manager = ParsecVddManager()
