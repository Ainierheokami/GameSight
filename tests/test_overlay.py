from datetime import datetime

from gamesight.core.overlay import LogOverlay
from gamesight.overlay_app import _format_audit_event


def test_overlay_formats_current_input_audit_record() -> None:
    assert _format_audit_event({"at": "now", "action": "press_chord", "scan_codes": [29, 38]}) == "MCP press_chord: {'scan_codes': [29, 38]}"


def test_overlay_formats_legacy_input_audit_record() -> None:
    assert _format_audit_event({"tool": "type_text", "arguments": {"text": "https://www.baidu.com"}}) == "MCP type_text: {'text': 'https://www.baidu.com'}"


def test_overlay_adds_timestamp_and_keeps_structured_log_line() -> None:
    assert LogOverlay._format_line("HUD attached", now=datetime(2026, 8, 20, 12, 34, 56)) == "12:34:56 | INFO  | HUD attached"
    assert LogOverlay._format_line("12:34:56 | ERROR | capture failed") == "12:34:56 | ERROR | capture failed"
