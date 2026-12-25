"""GameSight: personal, multi-game visual automation primitives."""

import sys

__version__ = "0.1.0"


def enable_windows_ansi_support() -> None:
    """在 Windows 终端/控制台中激活 ANSI 虚拟终端转义序列 (VT100 / Virtual Terminal Processing)。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        # STD_OUTPUT_HANDLE = -11, STD_ERROR_HANDLE = -12
        # ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        for handle_id in (-11, -12):
            h = kernel32.GetStdHandle(handle_id)
            if h and h != -1:
                mode = ctypes.c_uint32()
                if kernel32.GetConsoleMode(h, ctypes.byref(mode)):
                    kernel32.SetConsoleMode(h, mode.value | 0x0004)
    except Exception:
        pass
    try:
        import colorama

        colorama.init(autoreset=False)
    except Exception:
        pass


def keep_console_running() -> None:
    """关掉控制台的「快速编辑」：开着时在窗口里点一下、选中文字，输出就被系统挂住，整个服务跟着卡死。

    只给独占一个窗口的服务用；要复制文字，右键标题栏选「编辑 → 标记」。
    """
    if sys.platform != "win32":
        return
    import ctypes

    kernel32, mode = ctypes.windll.kernel32, ctypes.c_uint32()
    kernel32.GetStdHandle.restype = ctypes.c_void_p
    handle = ctypes.c_void_p(kernel32.GetStdHandle(-10))  # STD_INPUT_HANDLE
    if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):  # 没接控制台时取不到，不用管
        # ENABLE_EXTENDED_FLAGS 要一起带上才生效；0x0040 是 ENABLE_QUICK_EDIT_MODE
        kernel32.SetConsoleMode(handle, (mode.value | 0x0080) & ~0x0040)


enable_windows_ansi_support()

