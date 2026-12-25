"""虚拟屏驱动崩溃后 Windows 没能把它拉起来（代码 43）时，重启这一个虚拟显示设备。

只认 Parsec 虚拟显示器的硬件编号，别的显卡、串流软件的虚拟屏一律不碰；不停用、不重装。
"""

from __future__ import annotations

from collections.abc import Callable
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import subprocess
import sys
import time

from gamesight.core.logging_service import log_service

_HARDWARE_ID = r"root\parsec\vda"
_DISPLAY_CLASS = "{4d36e968-e325-11ce-bfc1-08002be10318}"
CRASHED = 43
_CONFIRM_SECONDS = 5.0  # 先给 Windows 自己拉起来的时间
_DELAYS = (0.0, 20.0, 60.0)  # 第几次重启前，离上一次至少隔多久；次数用完就不再试
_WINDOW_SECONDS = 1800.0
_HEALTHY_LOOKS = 3
_WAKE_SECONDS = 10.0
NO_RIGHTS = "驱动崩溃后要管理员权限才能重启它，GameSight 现在没有这个权限；可以在网页上点「重启虚拟屏驱动」"


@dataclass(frozen=True, slots=True)
class VddDevice:
    instance_id: str
    problem: int


def find_devices() -> list[VddDevice]:
    """系统里的 Parsec 虚拟显示设备和它们的问题代码（0 是正常）。"""

    if sys.platform != "win32":
        return []
    cfgmgr = ctypes.windll.cfgmgr32
    size = wintypes.ULONG()
    flags = 0x200 | 0x100  # 按设备类别，只要现在存在的
    if cfgmgr.CM_Get_Device_ID_List_SizeW(ctypes.byref(size), _DISPLAY_CLASS, flags) or size.value <= 1:
        return []
    buffer = ctypes.create_unicode_buffer(size.value)
    if cfgmgr.CM_Get_Device_ID_ListW(_DISPLAY_CLASS, buffer, size, flags):
        return []
    found = []
    for instance in ctypes.wstring_at(buffer, size.value).split("\0"):
        node = wintypes.DWORD()
        if not instance or cfgmgr.CM_Locate_DevNodeW(ctypes.byref(node), instance, 0):
            continue
        ids, length = ctypes.create_unicode_buffer(1024), wintypes.ULONG(2048)
        if cfgmgr.CM_Get_DevNode_Registry_PropertyW(node, 2, None, ids, ctypes.byref(length), 0):  # 硬件编号
            continue
        if _HARDWARE_ID not in {item.lower() for item in ctypes.wstring_at(ids, length.value // 2).split("\0")}:
            continue
        status, problem = wintypes.ULONG(), wintypes.ULONG()
        if cfgmgr.CM_Get_DevNode_Status(ctypes.byref(status), ctypes.byref(problem), node, 0) == 0:
            found.append(VddDevice(instance, int(problem.value) if status.value & 0x400 else 0))  # DN_HAS_PROBLEM
    return found


def is_elevated() -> bool:
    return sys.platform == "win32" and bool(ctypes.windll.shell32.IsUserAnAdmin())


def restart_device(device: VddDevice, *, ask: bool = False) -> None:
    """重启这个设备。没有管理员权限时，只有用户自己点了按钮（ask）才弹一次系统的确认框。"""

    arguments = f'/restart-device "{device.instance_id}"'
    if is_elevated():
        done = subprocess.run(
            ["pnputil", "/restart-device", device.instance_id], capture_output=True, timeout=30, creationflags=0x08000000
        )
        if done.returncode not in {0, 3010}:
            raise OSError(f"pnputil 返回 {done.returncode}")
    elif not ask:
        raise PermissionError(NO_RIGHTS)
    elif int(ctypes.windll.shell32.ShellExecuteW(None, "runas", "pnputil", arguments, None, 0)) <= 32:
        raise PermissionError("没有同意管理员权限，驱动没有重启")


class DeviceReset:
    """自愈时一步步来：确认是崩溃、给过 Windows 时间、有权限，才重启，而且有次数上限。"""

    def __init__(
        self,
        *,
        find: Callable[[], list[VddDevice]] = find_devices,
        restart: Callable[[VddDevice], None] = restart_device,
        elevated: Callable[[], bool] = is_elevated,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._find, self._restart, self._elevated, self._clock = find, restart, elevated, clock
        self._tried: list[float] = []
        self._healthy = 0

    def step(self, lost_for: float) -> str:
        """驱动不在的每一轮调一次，返回给用户看的原因。"""

        self._healthy = 0
        if lost_for < _CONFIRM_SECONDS:
            return ""
        devices = self._find()
        if not devices:
            return "找不到 Parsec 虚拟显示设备"
        if len(devices) > 1:
            return "有不止一个 Parsec 虚拟显示设备，分不清该重启哪个"
        device, now = devices[0], self._clock()
        if device.problem != CRASHED:
            return f"虚拟显示设备有问题（代码 {device.problem}）" if device.problem else ""
        if not self._elevated():
            return NO_RIGHTS
        self._tried = [at for at in self._tried if now - at < _WINDOW_SECONDS]
        times = len(self._tried)
        if times >= len(_DELAYS):
            return f"虚拟屏驱动重启了 {times} 次还是不行，先不再试"
        if times and now - self._tried[-1] < _DELAYS[times]:
            return f"虚拟屏驱动还没恢复，隔 {_DELAYS[times]:.0f} 秒再重启一次"
        self._tried.append(now)
        log_service.warn("CAPTURE", f"🖥️ Parsec 虚拟显示设备崩溃后没有恢复（代码 43），重启它（第 {times + 1} 次）。")
        try:
            self._restart(device)
        except (OSError, subprocess.SubprocessError) as error:
            return f"重启虚拟屏驱动没成功：{error}"
        return "正在重启虚拟屏驱动"

    def wake(self, ready: Callable[[], bool], *, sleep: Callable[[float], None] = time.sleep) -> str:
        """要用虚拟屏了，驱动却早就崩在那里：重启它，等它能用。能用返回空，否则返回原因。"""

        if not any(device.problem == CRASHED for device in self._find()):
            return "虚拟屏驱动没有在运行"
        reason = self.step(_CONFIRM_SECONDS)
        until = self._clock() + _WAKE_SECONDS
        while self._clock() < until:
            if ready():
                return ""
            sleep(0.5)
        return reason

    def healthy(self) -> bool:
        """连着几次看都正常才算恢复：刚重启完可能马上又崩。"""

        devices = self._find()
        self._healthy = self._healthy + 1 if not any(device.problem for device in devices) else 0
        return self._healthy >= _HEALTHY_LOOKS

    def done(self) -> None:
        self._healthy = 0

    def clear(self) -> None:
        self._healthy = 0
        self._tried.clear()
