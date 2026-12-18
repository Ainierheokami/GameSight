from types import SimpleNamespace

import pytest

from gamesight import windowing
from gamesight.windowing import MonitorInfo, outer_size_for_client, parse_aspect, parse_size


def test_parse_size_and_aspect() -> None:
    assert parse_size("1920x1080") == (1920, 1080)
    assert parse_aspect("16:9") == (16, 9)


@pytest.mark.parametrize("value", ["1920", "0x1080", "1920x20000"])
def test_parse_size_rejects_invalid_values(value: str) -> None:
    with pytest.raises(ValueError):
        parse_size(value)


def test_outer_size_accounts_for_nonclient_frame() -> None:
    assert outer_size_for_client((816, 639), (800, 600), (1280, 720)) == (1296, 759)


def test_restore_focus_snapshot_releases_clip_and_restores_cursor(monkeypatch) -> None:
    calls = []

    class FakeUser32:
        def ClipCursor(self, rect):
            calls.append(("clip", rect))
            return 1

        def IsWindow(self, hwnd):
            return hwnd == 9001

        def SetCursorPos(self, x, y):
            calls.append(("pos", (x, y)))
            return 1

    monkeypatch.setattr(windowing.sys, "platform", "win32")
    monkeypatch.setattr(windowing.ctypes, "windll", SimpleNamespace(user32=FakeUser32()))

    restored = windowing.restore_focus_snapshot(
        9001,
        (320, 440),
        activator=lambda hwnd: calls.append(("activate", hwnd)) or True,
    )

    assert restored is True
    assert calls == [("clip", None), ("activate", 9001), ("pos", (320, 440))]


def test_move_window_to_monitor_picks_virtual_monitor_and_hides_from_taskbar(monkeypatch) -> None:
    calls = []

    class FakeUser32:
        def IsWindow(self, _hwnd):
            return 1

        def IsIconic(self, _hwnd):
            return 0

        def GetWindowRect(self, _hwnd, rect_ptr):
            rect = rect_ptr._obj
            rect.left, rect.top, rect.right, rect.bottom = 0, 0, 1280, 720
            return 1

        def GetWindowLongW(self, _hwnd, _idx):
            return 0x00040000  # WS_EX_APPWINDOW

        def SetWindowLongW(self, hwnd, idx, style):
            calls.append(("style", hwnd, idx, style))
            return 1

        def SetWindowPos(self, hwnd, _after, x, y, w, h, flags):
            calls.append(("pos", hwnd, x, y, flags))
            return 1

    monkeypatch.setattr(windowing.sys, "platform", "win32")
    monkeypatch.setattr(windowing.ctypes, "WinDLL", lambda *_a, **_k: FakeUser32())
    monkeypatch.setattr(
        windowing,
        "list_monitors",
        lambda: [
            MonitorInfo(0, 0, 0, 1920, 1080, True),
            MonitorInfo(1, 1920, 0, 1920, 1080, False),
        ],
    )

    res = windowing.move_window_to_monitor(12345, hide_from_taskbar=True)

    assert res["moved"] is True
    assert res["monitor"]["index"] == 1
    assert res["position"] == {"x": 2240, "y": 180}
    style_call = next(item for item in calls if item[0] == "style")
    assert style_call[3] & 0x00000080
    assert not (style_call[3] & 0x00040000)


def test_pick_game_monitor_avoids_streaming_adapter_and_prefers_parsec(monkeypatch) -> None:
    monitors = [
        MonitorInfo(0, 0, 0, 2512, 1232, True, r"\\.\DISPLAY15", "Zako Display Adapter"),
        MonitorInfo(1, 2512, 0, 1920, 1080, False, r"\\.\DISPLAY5", "GameViewer Virtual Display Adapter"),
        MonitorInfo(2, 4432, 0, 1920, 1080, False, r"\\.\DISPLAY16", "Parsec Virtual Display Adapter"),
    ]
    chosen = windowing._pick_game_monitor(monitors)
    assert chosen.device_name == r"\\.\DISPLAY16"

    with pytest.raises(RuntimeError, match="Zako Display Adapter"):
        windowing._pick_game_monitor([monitors[0]])
