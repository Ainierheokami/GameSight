"""Local-only HTTP API and WebUI entry point."""

from __future__ import annotations

from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from gamesight import __version__
from gamesight.games import available_games

WEB_DIR = Path(__file__).parent
STATIC_DIR = WEB_DIR / "static"

app = FastAPI(
    title="GameSight Local API",
    version=__version__,
    description="Local control surface for GameSight automation.",
)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
def dashboard() -> FileResponse:
    """Serve the local browser console."""

    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
def health() -> dict[str, str]:
    """Return a small, dependency-free service readiness response."""

    return {"status": "ready", "version": __version__}


@app.get("/api/games")
def games() -> dict[str, list[dict[str, str]]]:
    """Expose registered game adapters without leaking local profile details."""

    return {"games": [{"id": game, "status": "registered"} for game in available_games()]}


@app.get("/api/tasks")
def tasks() -> dict[str, list[object]]:
    """Placeholder task listing; task orchestration will populate this later."""

    return {"tasks": []}


def run() -> None:
    """Launch the console on localhost only."""

    uvicorn.run("gamesight.web.app:app", host="127.0.0.1", port=8787, reload=False)
