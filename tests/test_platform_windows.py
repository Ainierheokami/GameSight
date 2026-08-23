import ctypes
from types import SimpleNamespace

from gamesight import platform_windows


def test_enables_per_monitor_v2_dpi_context(monkeypatch) -> None:
    contexts = []

    class FakeSetter:
        argtypes = None
        restype = None

        def __call__(self, context) -> bool:
            contexts.append(context.value)
            return True

    monkeypatch.setattr(platform_windows.sys, "platform", "win32")
    monkeypatch.setattr(
        platform_windows.ctypes,
        "windll",
        SimpleNamespace(user32=SimpleNamespace(SetProcessDpiAwarenessContext=FakeSetter())),
    )

    assert platform_windows.enable_per_monitor_dpi_awareness() is True
    assert ctypes.c_void_p(contexts[0]).value == ctypes.c_void_p(-4).value
