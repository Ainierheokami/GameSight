from datetime import datetime

from gamesight.core.overlay import HudStyle, LogOverlay
from gamesight.core import overlay as overlay_module
from gamesight.overlay_app import _format_audit_event


def test_overlay_formats_current_input_audit_record() -> None:
    assert _format_audit_event({"at": "now", "action": "press_chord", "scan_codes": [29, 38]}) == "MCP press_chord: {'scan_codes': [29, 38]}"


def test_overlay_formats_legacy_input_audit_record() -> None:
    assert _format_audit_event({"tool": "type_text", "arguments": {"text": "https://www.baidu.com"}}) == "MCP type_text: {'text': 'https://www.baidu.com'}"


def test_overlay_adds_timestamp_and_keeps_structured_log_line() -> None:
    assert LogOverlay._format_line("HUD attached", now=datetime(2026, 8, 20, 12, 34, 56)) == "12:34:56 | INFO  | HUD attached"
    assert LogOverlay._format_line("12:34:56 | ERROR | capture failed") == "12:34:56 | ERROR | capture failed"
    assert LogOverlay._format_line("WARN  | 找图超时", now=datetime(2026, 8, 20, 12, 34, 56)) == "12:34:56 | WARN  | 找图超时"
    assert LogOverlay._format_line("[ERROR] 执行失败", now=datetime(2026, 8, 20, 12, 34, 56)) == "12:34:56 | ERROR | 执行失败"



def test_detach_hides_an_existing_hud_window(monkeypatch) -> None:
    overlay = LogOverlay()
    overlay._target_hwnd = 111
    overlay._hwnd = 222
    hidden: list[tuple[int, int]] = []
    monkeypatch.setattr(overlay_module.ctypes.windll.user32, "IsWindow", lambda hwnd: True)
    monkeypatch.setattr(overlay_module.win32gui, "ShowWindow", lambda hwnd, command: hidden.append((hwnd, command)))

    overlay.detach()

    assert overlay.target_hwnd is None
    assert hidden == [(222, overlay_module.win32con.SW_HIDE)]


def test_attach_starts_a_fresh_log_session(monkeypatch) -> None:
    overlay = LogOverlay()
    overlay._lines.append("old target log")
    overlay.write("old queued log")
    monkeypatch.setattr(overlay_module.ctypes.windll.user32, "IsWindow", lambda hwnd: True)
    monkeypatch.setattr(overlay, "start", lambda: None)

    overlay.attach_to_window(123)

    assert overlay.target_hwnd == 123
    assert list(overlay._lines) == []
    assert overlay._queue.empty()


def test_hud_style_clamps_background_opacity_without_affecting_text_style() -> None:
    assert HudStyle(background_opacity=1).normalized().background_opacity == 5
    assert HudStyle(background_opacity=140).normalized().background_opacity == 100
