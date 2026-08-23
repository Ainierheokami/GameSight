"""Windows process-wide display-coordinate setup."""

from __future__ import annotations

import ctypes
import sys


def enable_per_monitor_dpi_awareness() -> bool:
    """Use physical pixels and keep coordinates current across monitor/RDP changes.

    The function is intentionally idempotent. Windows rejects changing the
    process context after HWND creation; in that case the existing context is
    retained and callers can continue with live coordinate scaling.
    """

    if sys.platform != "win32":
        return False
    user32 = ctypes.windll.user32
    try:
        setter = user32.SetProcessDpiAwarenessContext
        setter.argtypes = (ctypes.c_void_p,)
        setter.restype = ctypes.c_bool
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 == (HANDLE)-4
        return bool(setter(ctypes.c_void_p(-4)))
    except (AttributeError, OSError):
        try:
            return bool(user32.SetProcessDPIAware())
        except (AttributeError, OSError):
            return False
