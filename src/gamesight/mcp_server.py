"""MCP stdio server exposing safe GameSight discovery and capture tools."""
from __future__ import annotations

import ctypes
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from gamesight.storage import app_paths

from gamesight import __version__
from gamesight.input.sendinput import SendInputController
from gamesight.web.app import capture_manager, profile_registry
from gamesight.windowing import WindowController

mcp = FastMCP(
    "GameSight",
    instructions="Use these tools to inspect GameSight and choose a capture source. Input injection is intentionally not exposed until a task-safety policy exists.",
)

_controller: SendInputController | None = None
_window_controller: WindowController | None = None

def _input() -> SendInputController:
    global _controller
    if _controller is None: _controller = SendInputController()
    return _controller

def _windows() -> WindowController:
    global _window_controller
    if _window_controller is None: _window_controller = WindowController()
    return _window_controller

def _audit(action: str, **details: object) -> None:
    path = app_paths.var_dir / "logs" / "mcp-input.jsonl"; path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as file:
        file.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "action": action, **details}) + "\n")

@mcp.tool()
def gamesight_status() -> dict[str, object]:
    """Get version, workspace games, and the currently selected capture source."""
    selected = capture_manager.selected
    return {
        "version": __version__,
        "games": [game.id for game in profile_registry.games()],
        "workspace": str(profile_registry.paths.workspace_dir),
        "capture_source": selected.json() if selected else None,
    }

@mcp.tool()
def list_capture_sources() -> list[dict[str, object]]:
    """List available monitors and visible top-level windows that can be selected for capture."""
    return [source.json() for source in capture_manager.sources()]

@mcp.tool()
def select_capture_source(source_id: str) -> dict[str, object]:
    """Select one source returned by list_capture_sources for subsequent capture operations."""
    try:
        return capture_manager.select(source_id).json()
    except KeyError as error:
        raise ValueError("Capture source is unavailable; call list_capture_sources again.") from error

@mcp.tool()
def selected_capture_source() -> dict[str, object] | None:
    """Return the capture source currently selected by an agent or the WebUI."""
    selected = capture_manager.selected
    return selected.json() if selected else None

@mcp.tool()
def foreground_window() -> dict[str, object]:
    """Get the focused Windows window before performing an input action."""
    user32 = ctypes.windll.user32
    hwnd = user32.GetForegroundWindow(); length = user32.GetWindowTextLengthW(hwnd)
    title = ctypes.create_unicode_buffer(length + 1); user32.GetWindowTextW(hwnd, title, len(title))
    return {"hwnd": int(hwnd), "title": title.value}

@mcp.tool()
def press_scan_codes(scan_codes: list[int], hold_ms: int = 40) -> dict[str, object]:
    """Press Windows keyboard scan codes on the foreground window. Example: Esc is 1, Enter is 28, Space is 57."""
    controller = _input()
    for scan_code in scan_codes:
        controller.key_down(scan_code); time.sleep(max(0, hold_ms) / 1000); controller.key_up(scan_code)
    _audit("press_scan_codes", scan_codes=scan_codes, hold_ms=hold_ms)
    return {"pressed": scan_codes}

@mcp.tool()
def press_chord(scan_codes: list[int], hold_ms: int = 40) -> dict[str, object]:
    """Press a simultaneous scan-code chord. Example: Ctrl+L is [29, 38]."""
    controller = _input()
    for scan_code in scan_codes: controller.key_down(scan_code)
    time.sleep(max(0, hold_ms) / 1000)
    for scan_code in reversed(scan_codes): controller.key_up(scan_code)
    _audit("press_chord", scan_codes=scan_codes, hold_ms=hold_ms)
    return {"pressed": scan_codes}

@mcp.tool()
def type_text(text: str) -> dict[str, int]:
    """Type Unicode text into the currently focused control using standard Windows input injection."""
    _input().type_text(text); _audit("type_text", characters=len(text)); return {"characters": len(text)}

@mcp.tool()
def move_mouse(x: int, y: int) -> dict[str, int]:
    """Move the mouse to absolute desktop coordinates."""
    _input().move_to(x, y); _audit("move_mouse", x=x, y=y); return {"x": x, "y": y}

@mcp.tool()
def click_screen_position(x: int, y: int, button: str = "left") -> dict[str, object]:
    """Move then click left, right, or middle at absolute desktop coordinates on the foreground application."""
    controller = _input(); controller.move_to(x, y); controller.mouse_down(button); controller.mouse_up(button)
    _audit("click_screen_position", x=x, y=y, button=button)
    return {"x": x, "y": y, "button": button}

@mcp.tool()
def resize_foreground_window(width: int, height: int) -> dict[str, object]:
    """Resize the foreground window to an exact client resolution without dragging resize borders."""
    result = _windows().resize_foreground_client(width, height)
    _audit("resize_foreground_window", width=width, height=height)
    return result.json()

@mcp.tool()
def set_foreground_window_aspect(width: int, height: int) -> dict[str, object]:
    """Keep the foreground window width and resize its client area to an aspect ratio, e.g. 16, 9."""
    result = _windows().resize_foreground_aspect(width, height)
    _audit("set_foreground_window_aspect", width=width, height=height)
    return result.json()

def main() -> None:
    """Run as an MCP stdio server. Keep stdout reserved for MCP protocol frames."""
    mcp.run(transport="stdio")

if __name__ == "__main__": main()
