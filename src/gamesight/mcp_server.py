"""MCP stdio server exposing safe GameSight discovery and capture tools."""
from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from gamesight import __version__
from gamesight.games import available_games
from gamesight.web.app import capture_manager

mcp = FastMCP(
    "GameSight",
    instructions="Use these tools to inspect GameSight and choose a capture source. Input injection is intentionally not exposed until a task-safety policy exists.",
)

@mcp.tool()
def gamesight_status() -> dict[str, object]:
    """Get version, registered game adapters, and the currently selected capture source."""
    selected = capture_manager.selected
    return {"version": __version__, "games": list(available_games()), "capture_source": selected.json() if selected else None}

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

def main() -> None:
    """Run as an MCP stdio server. Keep stdout reserved for MCP protocol frames."""
    mcp.run(transport="stdio")
