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


enable_windows_ansi_support()

