from types import SimpleNamespace

from gamesight import mcp_server
from gamesight.mcp_server import mcp


def test_mcp_server_has_expected_name() -> None:
    assert mcp.name == "GameSight"


def test_input_tools_are_registered() -> None:
    assert "press_scan_codes" in mcp._tool_manager._tools
    assert "type_text" in mcp._tool_manager._tools
    assert "press_chord" in mcp._tool_manager._tools
    assert "resize_foreground_window" in mcp._tool_manager._tools
    assert "set_foreground_window_aspect" in mcp._tool_manager._tools


def test_status_reports_workspace_games_instead_of_code_adapters(monkeypatch, tmp_path) -> None:
    registry = SimpleNamespace(
        games=lambda: [SimpleNamespace(id="demo")],
        paths=SimpleNamespace(workspace_dir=tmp_path / "workspace"),
    )
    monkeypatch.setattr(mcp_server, "profile_registry", registry)
    monkeypatch.setattr(mcp_server, "capture_manager", SimpleNamespace(selected=None))

    status = mcp_server.gamesight_status()

    assert status["games"] == ["demo"]
    assert status["workspace"] == str(tmp_path / "workspace")
