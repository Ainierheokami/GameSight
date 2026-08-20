from gamesight.mcp_server import mcp


def test_mcp_server_has_expected_name() -> None:
    assert mcp.name == "GameSight"


def test_input_tools_are_registered() -> None:
    assert "press_scan_codes" in mcp._tool_manager._tools
    assert "type_text" in mcp._tool_manager._tools
    assert "press_chord" in mcp._tool_manager._tools
    assert "resize_foreground_window" in mcp._tool_manager._tools
    assert "set_foreground_window_aspect" in mcp._tool_manager._tools
