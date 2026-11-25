"""Local-only HTTP API and WebUI entry point."""

from __future__ import annotations

import ctypes
from contextlib import asynccontextmanager
import json
from pathlib import Path
import subprocess
import sys
from urllib.parse import quote

import numpy as np
import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from threading import Thread
from typing import Any
from gamesight import __version__
from gamesight.capture import CaptureManager
from gamesight.core.capture import capture_screen
from gamesight.core.contracts import Rect
from gamesight.core.logging_service import log_service
from gamesight.core.overlay import LogOverlay
from gamesight.core.script_runner import ScriptRunner, _bring_to_foreground, _process_is_elevated
from gamesight.hud import HudSettingsRegistry
from gamesight.core.overlay import HudStyle
from gamesight.input.macro_runtime import MacroRuntime
from gamesight.osd import OsdRegistry, OsdTarget
from gamesight.platform_windows import enable_per_monitor_dpi_awareness
from gamesight.profiles import GameProfile, ProfileRegistry, ScriptProfile, TaskProfile
from gamesight.storage import (
    app_paths,
    archive_asset,
    asset_records,
    migrate_legacy_layout,
    register_asset,
    resolve_asset_reference,
)

WEB_DIR = Path(__file__).parent
PROJECT_DIR = WEB_DIR.parents[2]
STATIC_DIR = WEB_DIR / "static"
WEBUI_DIR = PROJECT_DIR / "webui"
WEBUI_DIST_DIR = WEBUI_DIR / "dist"
FRONTEND_DIR = WEBUI_DIST_DIR if WEBUI_DIST_DIR.is_dir() else STATIC_DIR
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".webp"}
MAX_ASSET_BYTES = 20 * 1024 * 1024
from gamesight.core.execution_hotkeys import ExecutionHotkeyConfig, ExecutionHotkeyManager

MIGRATION_REPORT = migrate_legacy_layout(app_paths)


def _patch_windows_proactor() -> None:
    """Silence harmless WinError 10054 on Windows Proactor event loop when clients close connections."""
    if sys.platform != "win32":
        return
    try:
        from asyncio.proactor_events import _ProactorBasePipeTransport

        orig_call_connection_lost = _ProactorBasePipeTransport._call_connection_lost

        def _safe_call_connection_lost(self, exc):
            try:
                orig_call_connection_lost(self, exc)
            except (ConnectionResetError, OSError) as error:
                if getattr(error, "winerror", None) == 10054 or "10054" in str(error):
                    return
                raise

        _ProactorBasePipeTransport._call_connection_lost = _safe_call_connection_lost
    except Exception:
        pass


_patch_windows_proactor()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _patch_windows_proactor()
    enable_per_monitor_dpi_awareness()
    macro_runtime.start()
    execution_hotkey_manager.start()
    log_service.info("SYSTEM", f"GameSight 服务已启动 (v{__version__})，端口 8787 就绪。")
    try:
        yield
    finally:
        execution_hotkey_manager.stop()
        macro_runtime.close()
        capture_manager.close()
        log_service.info("SYSTEM", "GameSight 服务正在退出...")


app = FastAPI(
    title="GameSight Local API",
    version=__version__,
    description="Local control surface for GameSight automation.",
    lifespan=lifespan,
)
capture_manager = CaptureManager()
macro_runtime = MacroRuntime()
hud_registry = HudSettingsRegistry()
overlay = LogOverlay(lines=4, style=hud_registry.load())
osd_registry = OsdRegistry()
profile_registry = ProfileRegistry()
script_runner = ScriptRunner(overlay, profile_registry=profile_registry, capture_manager=capture_manager)
execution_hotkey_manager = ExecutionHotkeyManager(
    config_path=app_paths.config_dir / "execution_hotkeys.json",
    script_runner=script_runner,
)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
if WEBUI_DIST_DIR.is_dir():
    app.mount("/assets", StaticFiles(directory=WEBUI_DIST_DIR / "assets"), name="webui-assets")


@app.get("/", include_in_schema=False)
def dashboard() -> FileResponse:
    """Serve the local browser console."""

    return FileResponse(FRONTEND_DIR / "index.html")


@app.get("/favicon.svg", include_in_schema=False)
def favicon() -> FileResponse:
    """Serve the Vite favicon without producing a browser-console 404."""

    built = WEBUI_DIST_DIR / "favicon.svg"
    return FileResponse(built if built.is_file() else WEBUI_DIR / "public" / "favicon.svg")


@app.get("/api/health")
def health() -> dict[str, str]:
    """Return a small, dependency-free service readiness response."""

    return {"status": "ready", "version": __version__}


@app.get("/api/storage")
def storage_status() -> dict[str, object]:
    return {
        "schema_version": MIGRATION_REPORT.get("schema_version", 2),
        "config_dir": str(app_paths.config_dir),
        "workspace_dir": str(app_paths.workspace_dir),
        "var_dir": str(app_paths.var_dir),
        "migration": MIGRATION_REPORT,
    }


class GameProfileRequest(BaseModel):
    id: str
    name: str
    process_name: str = ""
    assets_dir: str = ""
    launch_path: str = ""
    launch_args: str = ""
    launch_cwd: str = ""
    launch_wait_seconds: int = 8
    reference_resolution: str = ""
    window_size: str = ""
    ocr_lang: str = ""


class ScriptProfileRequest(BaseModel):
    id: str
    game_id: str = ""
    name: str
    description: str = ""
    enabled: bool = True
    steps: list[str] = Field(default_factory=list)
    scope: str = "game"


class TaskProfileRequest(BaseModel):
    id: str
    game_id: str = ""
    name: str
    description: str = ""
    enabled: bool = True
    scripts: list[Any] = Field(default_factory=list)
    steps: list[str] = Field(default_factory=list)
    scope: str = "game"


ScriptProfileRequest.model_rebuild()
TaskProfileRequest.model_rebuild()


class HudSettingsRequest(BaseModel):
    width: int = 340
    height: int = 104
    font_size: int = 16
    acrylic_opacity: int = 10
    background_opacity: int = 78
    blur_strength: int = 1


class CaptureSettingsRequest(BaseModel):
    fps: int = 30


class CaptureAutoBindRequest(BaseModel):
    game_id: str = ""
    process_name: str = ""
    window_title: str = ""
    wait_seconds: float = 8.0


class MacroRecordToggleRequest(BaseModel):
    screen_x: int | None = None
    screen_y: int | None = None
    device_pixel_ratio: float = 1


def _cursor_position() -> tuple[int, int] | None:
    """Return the physical Windows cursor position for WebUI click filtering."""

    if sys.platform != "win32":
        return None

    class Point(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    point = Point()
    return (point.x, point.y) if ctypes.windll.user32.GetCursorPos(ctypes.byref(point)) else None


@app.get("/api/macro/status")
def macro_status() -> dict[str, object]:
    return macro_runtime.status().json()


@app.get("/api/macro/steps")
def macro_steps() -> dict[str, object]:
    status = macro_runtime.status()
    return {"revision": status.revision, "steps": macro_runtime.task_steps()}


@app.post("/api/macro/record/toggle")
def toggle_macro_recording(request: MacroRecordToggleRequest | None = None) -> dict[str, object]:
    try:
        controls: tuple[tuple[int, int], ...] = ()
        if request and request.screen_x is not None and request.screen_y is not None:
            controls = ((request.screen_x, request.screen_y), (round(request.screen_x * request.device_pixel_ratio), round(request.screen_y * request.device_pixel_ratio)))
        cursor = _cursor_position()
        if cursor is not None:
            controls += (cursor,)
        return macro_runtime.toggle_recording(control_clicks=controls).json()
    except RuntimeError as error:
        raise HTTPException(409, str(error)) from error


@app.post("/api/macro/play")
def play_macro() -> dict[str, object]:
    if not macro_runtime.play():
        raise HTTPException(409, "Record a macro first, or wait for the current operation to finish")
    return macro_runtime.status().json()


@app.post("/api/macro/stop")
def stop_macro() -> dict[str, object]:
    macro_runtime.stop_playback()
    return macro_runtime.status().json()


@app.get("/api/games")
def games() -> dict[str, list[dict[str, object]]]:
    profile_registry.ensure_defaults()
    return {"games": [profile.json() for profile in profile_registry.games()]}


@app.put("/api/games")
def save_game(request: GameProfileRequest) -> dict[str, object]:
    try:
        profile = profile_registry.upsert_game(GameProfile(**request.model_dump()))
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return {"game": profile.json()}


@app.delete("/api/games/{game_id}")
def delete_game(game_id: str) -> dict[str, object]:
    profile_registry.delete_game(game_id)
    return {"deleted": True, "id": game_id}


def _game_profile(game_id: str) -> GameProfile:
    profile_registry.ensure_defaults()
    game = next((item for item in profile_registry.games() if item.id == game_id), None)
    if game is None:
        raise HTTPException(404, "Game profile not found")
    return game


def _assets_root(game: GameProfile) -> Path:
    return profile_registry.paths.assets_dir(game.id).resolve()


def _asset_file(game: GameProfile, asset_path: str) -> tuple[Path, Path]:
    root = _assets_root(game)
    candidate = (root / Path(asset_path)).resolve()
    if root not in candidate.parents or candidate.suffix.lower() not in IMAGE_SUFFIXES:
        raise HTTPException(404, "Asset not found")
    return root, candidate


def _asset_json(game: GameProfile, record: dict[str, Any]) -> dict[str, Any]:
    relative_path = record["file"]
    result: dict[str, Any] = {
        "id": record["id"],
        "name": record.get("name", record["id"]),
        "path": f"asset://{record['id']}",
        "relative_path": relative_path,
        "url": f"/api/games/{quote(game.id, safe='')}/assets/{quote(relative_path, safe='/')}",
    }
    size = record.get("source_size")
    if isinstance(size, dict) and size.get("width") and size.get("height"):
        result["source_size"] = f"{size['width']}x{size['height']}"
    return result


@app.get("/api/games/{game_id}/assets")
def game_assets(game_id: str) -> dict[str, object]:
    game = _game_profile(game_id)
    assets = [_asset_json(game, record) for record in asset_records(profile_registry.paths, game.id)]
    return {"game_id": game.id, "assets": assets}


@app.post("/api/games/{game_id}/assets")
async def upload_game_asset(
    game_id: str,
    file: UploadFile = File(...),
    source_width: int = Form(0),
    source_height: int = Form(0),
    source_x: int = Form(-1),
    source_y: int = Form(-1),
) -> dict[str, object]:
    game = _game_profile(game_id)
    raw_name = Path(file.filename or "upload.png").name
    stem = Path(raw_name).stem or "image"
    suffix = Path(raw_name).suffix.lower() or ".png"
    if suffix not in IMAGE_SUFFIXES:
        raise HTTPException(422, "Only PNG, JPG, JPEG, BMP, and WEBP images are supported")
    contents = await file.read()
    if not contents:
        raise HTTPException(422, "Uploaded asset is empty")
    if len(contents) > MAX_ASSET_BYTES:
        raise HTTPException(413, "Uploaded asset exceeds the 20 MB limit")
    # Crops cut from a capture frame say which resolution they came from, so the
    # matcher can rescale them when the game window later has another size.
    source_size = (source_width, source_height) if source_width > 0 and source_height > 0 else None
    source_rect = None
    if source_size and source_x >= 0 and source_y >= 0:
        try:
            from PIL import Image as PILImage
            from io import BytesIO

            with PILImage.open(BytesIO(contents)) as picture:
                source_rect = (source_x, source_y, picture.width, picture.height)
        except Exception:
            source_rect = None
    record = register_asset(
        profile_registry.paths,
        game.id,
        f"{stem}{suffix}",
        contents,
        source_size=source_size,
        source_rect=source_rect,
    )
    return {"asset": _asset_json(game, record)}


@app.get("/api/games/{game_id}/assets/{asset_path:path}")
def serve_game_asset(game_id: str, asset_path: str) -> FileResponse:
    game = _game_profile(game_id)
    _, asset = _asset_file(game, asset_path)
    if not asset.is_file():
        raise HTTPException(404, "Asset not found")
    return FileResponse(asset)


@app.delete("/api/games/{game_id}/assets/{asset_path:path}")
def delete_game_asset(game_id: str, asset_path: str) -> dict[str, object]:
    game = _game_profile(game_id)
    if not archive_asset(profile_registry.paths, game.id, asset_path):
        raise HTTPException(404, "Asset not found")
    return {"deleted": True, "archived": True, "relative_path": asset_path}


@app.get("/api/assets/preview")
def preview_asset_image(path: str, game_id: str = "") -> FileResponse:
    """Flexible image asset preview endpoint supporting relative names, asset IDs, files subfolder, and paths."""
    raw_path = path.strip()
    if not raw_path:
        raise HTTPException(422, "Image path is required")

    # 1. 尝试直接作为绝对路径
    p = Path(raw_path)
    if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES:
        return FileResponse(p)

    all_games = profile_registry.games()
    matched_game = next((g for g in all_games if g.id == game_id), None) if game_id else None

    # 2. 如果包含 asset:// 前缀
    clean_ref = raw_path
    if clean_ref.startswith("asset://"):
        asset_id = clean_ref.removeprefix("asset://").strip()
        games_to_check = [matched_game] if matched_game else all_games
        for g in games_to_check:
            resolved = resolve_asset_reference(profile_registry.paths, g.id, f"asset://{asset_id}")
            if resolved and resolved.is_file():
                return FileResponse(resolved)

    # 3. 提取纯文件名与纯 ID stem
    clean_name = Path(raw_path.removeprefix("asset://")).name
    clean_stem = Path(clean_name).stem.lower()
    clean_name_lower = clean_name.lower()

    # 4. 优先在指定 game 中查找
    games_list = []
    if matched_game:
        games_list.append(matched_game)
    games_list.extend([g for g in all_games if not matched_game or g.id != matched_game.id])

    for g in games_list:
        root = _assets_root(g)
        if not root.is_dir():
            continue
        # 直接路径检测
        for candidate_sub in [raw_path, f"files/{clean_name}", clean_name, f"files/{clean_stem}.png", f"{clean_stem}.png"]:
            cand = (root / candidate_sub).resolve()
            if cand.is_file() and cand.suffix.lower() in IMAGE_SUFFIXES:
                return FileResponse(cand)

        # 遍历 root 及 files 目录递归匹配
        for f in root.rglob("*"):
            if f.is_file() and f.suffix.lower() in IMAGE_SUFFIXES:
                if f.name.lower() == clean_name_lower or f.stem.lower() == clean_stem:
                    return FileResponse(f)

    # 5. 在项目根目录与 workspace 目录递归查找
    for base in [app_paths.workspace_dir, app_paths.project_root]:
        if not base.is_dir():
            continue
        for candidate_sub in [raw_path, clean_name, f"{clean_stem}.png"]:
            cand = (base / candidate_sub).resolve()
            if cand.is_file() and cand.suffix.lower() in IMAGE_SUFFIXES:
                return FileResponse(cand)
        for f in base.rglob("*"):
            if f.is_file() and f.suffix.lower() in IMAGE_SUFFIXES:
                if f.name.lower() == clean_name_lower or f.stem.lower() == clean_stem:
                    return FileResponse(f)

    raise HTTPException(404, f"Asset image not found: {raw_path}")




@app.get("/api/processes")
def processes() -> dict[str, list[dict[str, object]]]:
    """Visible top-level windows; the user chooses which one to bind."""

    return {"processes": [source.json() for source in capture_manager.sources() if source.kind == "window"]}


def _hold_window_size(game: GameProfile, hwnd: int | None) -> dict[str, object] | None:
    """Apply the profile's window size lock, logging what happened."""
    from gamesight.windowing import hold_game_window

    held = hold_game_window(game, hwnd)
    if held and held.get("changed") and held.get("ok"):
        log_service.info("CAPTURE", f"🪟 已把「{game.name}」窗口从 {held.get('previous_client_size')} 调到锁定大小 {held.get('client_size')}")
    elif held and not held.get("ok"):
        log_service.warn("CAPTURE", f"🪟 锁定窗口大小没生效: {held.get('note', '')}")
    return held


@app.post("/api/games/{game_id}/launch")
def launch_game(game_id: str) -> dict[str, object]:
    game = _game_profile(game_id)
    if not game.launch_path:
        raise HTTPException(409, "Set an executable path in the game profile first")
    try:
        from gamesight.core.script_runner import launch_executable
        pid = launch_executable(
            game.launch_path,
            args=game.launch_args,
            cwd=game.launch_cwd,
            auto_elevate=True,
        )
        bound: dict[str, object] = {"capture_bound": False}
        process_name = game.process_name.strip()
        window_title = game.name.strip()
        if process_name or window_title:
            try:
                source = capture_manager.auto_select(
                    process_name=process_name,
                    window_title=window_title if not process_name else "",
                    timeout=max(0.0, float(game.launch_wait_seconds)),
                )
                held = _hold_window_size(game, source.hwnd)
                if source.hwnd:
                    _bring_to_foreground(source.hwnd)
                    try:
                        overlay.attach_to_window(source.hwnd)
                    except Exception as error:
                        log_service.debug("HUD", f"自动附着 HUD 略过: {error}")
                bound = {"capture_bound": True, "selected": source.json()}
                if held:
                    bound["window_size_lock"] = held
            except (LookupError, ValueError) as error:
                log_service.warn("CAPTURE", f"程序已启动，但自动绑定窗口失败: {error}")
                bound = {"capture_bound": False, "capture_error": str(error)}
        return {"started": True, "pid": pid or 0, "wait_seconds": game.launch_wait_seconds, **bound}
    except FileNotFoundError as error:
        raise HTTPException(422, str(error)) from error
    except Exception as error:
        raise HTTPException(500, f"Launch failed: {error}") from error


@app.get("/api/scripts")
def scripts() -> dict[str, list[dict[str, object]]]:
    profile_registry.ensure_defaults()
    return {"scripts": [profile.json() for profile in profile_registry.scripts()]}


@app.put("/api/scripts")
def save_script(request: ScriptProfileRequest) -> dict[str, object]:
    try:
        profile = profile_registry.upsert_script(ScriptProfile(**{**request.model_dump(), "steps": tuple(request.steps)}))
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return {"script": profile.json()}


@app.delete("/api/scripts/{script_id}")
def delete_script(script_id: str) -> dict[str, object]:
    try:
        profile_registry.delete_script(script_id)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    return {"deleted": True, "id": script_id}


class StepRunRequest(BaseModel):
    step_expr: str
    game_id: str = ""


@app.post("/api/scripts/step/run")
@app.post("/api/steps/run")
def run_single_step(request: StepRunRequest) -> dict[str, object]:
    step_expr = request.step_expr.strip()
    if not step_expr:
        raise HTTPException(422, "Step expression cannot be empty")
    game = None
    if request.game_id:
        try:
            game = _game_profile(request.game_id)
        except Exception:
            pass
    try:
        success = script_runner.run_single_step(step_expr, game=game)
        return {"success": success, "step_expr": step_expr}
    except Exception as e:
        log_service.error("SCRIPT", f"单步调试执行失败: {e}")
        raise HTTPException(500, f"执行单步动作失败: {e}") from e


@app.post("/api/scripts/{script_id}/run")
def run_script(script_id: str) -> dict[str, object]:
    profile_registry.ensure_defaults()
    script = next((item for item in profile_registry.scripts() if item.id == script_id), None)
    if script is None:
        raise HTTPException(404, "Script profile not found")
    Thread(target=script_runner.run_script, args=(script,), name=f"run-script-{script_id}", daemon=True).start()
    return {
        "success": True,
        "script_id": script.id,
        "name": script.name,
        "step_count": len(script.steps),
    }



@app.get("/api/tasks")
def tasks() -> dict[str, list[dict[str, object]]]:
    profile_registry.ensure_defaults()
    return {"tasks": [profile.json() for profile in profile_registry.tasks()]}


@app.put("/api/tasks")
def save_task(request: TaskProfileRequest) -> dict[str, object]:
    try:
        profile = profile_registry.upsert_task(
            TaskProfile(
                **{
                    **request.model_dump(),
                    "scripts": tuple(request.scripts),
                    "steps": tuple(request.steps),
                }
            )
        )
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return {"task": profile.json()}


@app.delete("/api/tasks/{task_id}")
def delete_task(task_id: str) -> dict[str, object]:
    profile_registry.delete_task(task_id)
    return {"deleted": True, "id": task_id}


@app.post("/api/tasks/{task_id}/run")
def run_task(task_id: str) -> dict[str, object]:
    profile_registry.ensure_defaults()
    task = next((item for item in profile_registry.tasks() if item.id == task_id), None)
    if task is None:
        raise HTTPException(404, "Task profile not found")
    scripts_map = {s.id: s for s in profile_registry.scripts()}
    Thread(target=script_runner.run_task, args=(task, scripts_map), name=f"run-task-{task_id}", daemon=True).start()
    return {
        "success": True,
        "task_id": task.id,
        "name": task.name,
        "script_count": len(task.scripts),
    }


@app.get("/api/execution/status")
def execution_status() -> dict[str, object]:
    return {
        "status": script_runner.get_status().json(),
        # The stdio MCP process may run at a lower integrity level than this
        # WebUI service.  Advertising the service integrity lets it safely use
        # this process as the input-injection broker instead of spawning an
        # elevated game that the MCP process can no longer control.
        "process_elevated": _process_is_elevated(),
    }


@app.post("/api/execution/pause")
def pause_execution() -> dict[str, object]:
    paused = script_runner.pause()
    return {"paused": paused, "status": script_runner.get_status().json()}


@app.post("/api/execution/resume")
def resume_execution() -> dict[str, object]:
    resumed = script_runner.resume()
    return {"resumed": resumed, "status": script_runner.get_status().json()}


@app.post("/api/execution/toggle-pause")
def toggle_pause_execution() -> dict[str, object]:
    success = script_runner.toggle_pause()
    return {"success": success, "status": script_runner.get_status().json()}


@app.post("/api/execution/stop")
def stop_execution() -> dict[str, object]:
    stopped = script_runner.stop()
    return {"stopped": stopped, "status": script_runner.get_status().json()}


class ExecutionHotkeyRequest(BaseModel):
    enabled: bool = True
    pause_hotkey: str = "<f7>"
    pause_label: str = "F7"
    stop_hotkey: str = "<f12>"
    stop_label: str = "F12"


@app.get("/api/settings/hotkeys")
def get_execution_hotkeys() -> dict[str, object]:
    return {"hotkeys": execution_hotkey_manager.get_config().json()}


@app.put("/api/settings/hotkeys")
def save_execution_hotkeys(request: ExecutionHotkeyRequest) -> dict[str, object]:
    config = ExecutionHotkeyConfig(
        enabled=request.enabled,
        pause_hotkey=request.pause_hotkey,
        pause_label=request.pause_label,
        stop_hotkey=request.stop_hotkey,
        stop_label=request.stop_label,
    )
    execution_hotkey_manager.save_config(config)
    return {"hotkeys": config.json()}



class TemplateTestRequest(BaseModel):
    game_id: str = ""
    path: str
    confidence: float = 0.85
    anchor: str = "center"
    offset_x: int = 0
    offset_y: int = 0
    scale: str = "auto"


def _template_warning(path: Path) -> str | None:
    import cv2
    from gamesight.vision.template import template_quality_warning

    image = cv2.imread(str(path), cv2.IMREAD_COLOR)
    return template_quality_warning(image) if image is not None else None


@app.post("/api/vision/test-template")
def test_template_match_api(request: TemplateTestRequest) -> dict[str, object]:
    import base64
    import cv2
    from gamesight.vision.template import TemplateMatcher, annotate_match_on_image
    from gamesight.core.script_runner import _calculate_anchor_point

    raw_path = request.path.strip()
    if not raw_path:
        raise HTTPException(422, "Template path cannot be empty")

    candidate_p = Path(raw_path)
    if request.game_id and raw_path.startswith("asset://"):
        resolved_asset = resolve_asset_reference(profile_registry.paths, request.game_id, raw_path)
        if resolved_asset:
            candidate_p = resolved_asset
    if not candidate_p.is_file():
        if request.game_id:
            try:
                g = _game_profile(request.game_id)
                if g.assets_dir:
                    p = (Path(g.assets_dir) / raw_path).resolve()
                    if p.is_file():
                        candidate_p = p
                if not candidate_p.is_file():
                    p = (PROJECT_DIR / "games" / request.game_id / "assets" / raw_path).resolve()
                    if p.is_file():
                        candidate_p = p
            except Exception:
                pass
        if not candidate_p.is_file():
            p = (PROJECT_DIR / raw_path).resolve()
            if p.is_file():
                candidate_p = p

    if not candidate_p.is_file():
        raise HTTPException(404, f"Template file not found: {raw_path}")

    frame = capture_manager.latest_frame()
    if frame is None:
        frame = capture_screen()

    matcher = TemplateMatcher()
    found = matcher.locate_best(frame, candidate_p, threshold=request.confidence, scale_mode=request.scale)
    is_matched, score, box = found.matched, found.score, found.box
    target_point = None
    if box:
        target_point = _calculate_anchor_point(box, request.anchor, request.offset_x, request.offset_y)

    annotated = annotate_match_on_image(frame, box, score, target_point=target_point, matched=is_matched)
    _, encoded = cv2.imencode(".jpg", annotated, [cv2.IMWRITE_JPEG_QUALITY, 85])
    b64_img = base64.b64encode(encoded.tobytes()).decode("ascii")

    return {
        "matched": is_matched,
        "score": round(score, 4),
        "scale": found.scale,
        "scale_method": found.method,
        "template_warning": _template_warning(candidate_p),
        "threshold": request.confidence,
        "rect": {
            "x": box.x,
            "y": box.y,
            "width": box.width,
            "height": box.height,
        } if box else None,
        "target_point": {
            "x": target_point[0],
            "y": target_point[1],
        } if target_point else None,
        "preview_data_url": f"data:image/jpeg;base64,{b64_img}",
    }


@app.get("/api/logs")
def get_logs(
    since_id: int = 0,
    limit: int = 200,
    category: str = "ALL",
    level: str = "ALL",
    search: str = "",
) -> dict[str, list[dict[str, object]]]:
    entries = log_service.list(since_id=since_id, limit=limit, category=category, level=level)
    keyword = search.strip().casefold()
    if keyword:
        entries = [
            entry
            for entry in entries
            if keyword in entry.message.casefold()
            or keyword in entry.category.casefold()
            or keyword in entry.level.casefold()
            or keyword in json.dumps(entry.detail or {}, ensure_ascii=False).casefold()
        ]
    return {"logs": [entry.json() for entry in entries]}


@app.get("/api/logs/archives")
def get_log_archives() -> dict[str, object]:
    """List available historical log archive dates and summary information."""
    return {"archives": log_service.list_archives()}


@app.get("/api/logs/archives/{date_str}")
def get_log_archive_entries(
    date_str: str,
    limit: int = 500,
    category: str = "ALL",
    level: str = "ALL",
    search: str = "",
) -> dict[str, object]:
    """Query logs from a specific historical archive date."""
    entries = log_service.get_archive_entries(
        date_str=date_str,
        limit=limit,
        category=category,
        level=level,
        search=search,
    )
    return {"date": date_str, "logs": entries}


@app.get("/api/logs/export")
def export_logs(date: str = "") -> FileResponse:
    """Download plain-text log archive file for a specific date or today."""
    date_str = date.strip() or datetime.date.today().isoformat()
    export_file = log_service.get_export_file(date_str)
    if not export_file or not export_file.is_file():
        raise HTTPException(404, f"No log archive found for date: {date_str}")
    return FileResponse(
        export_file,
        media_type="text/plain; charset=utf-8",
        filename=f"gamesight-{date_str}.log",
    )


@app.post("/api/logs/clear")
def clear_logs() -> dict[str, object]:
    log_service.clear()
    log_service.info("SYSTEM", "日志已手动清空。")
    return {"cleared": True}





@app.get("/api/hud/settings")
def hud_settings() -> dict[str, object]:
    return {"settings": {
        "width": overlay.style.width,
        "height": overlay.style.height,
        "font_size": overlay.style.font_size,
        "acrylic_opacity": overlay.style.acrylic_opacity,
        "background_opacity": overlay.style.background_opacity,
        "blur_strength": overlay.style.blur_strength,
    }}


@app.put("/api/hud/settings")
def save_hud_settings(request: HudSettingsRequest) -> dict[str, object]:
    settings = hud_registry.save(HudStyle(**request.model_dump()))
    overlay.configure(settings)
    return {"settings": {
        "width": settings.width, "height": settings.height, "font_size": settings.font_size,
        "acrylic_opacity": settings.acrylic_opacity, "background_opacity": settings.background_opacity,
        "blur_strength": settings.blur_strength,
    }}

@app.get("/api/capture/sources")
def capture_sources() -> dict[str, list[dict[str, object]]]:
    return {"sources": [source.json() for source in capture_manager.sources()]}

@app.get("/api/capture/status")
def capture_status() -> dict[str, object]:
    return {"selected": capture_manager.selected.json() if capture_manager.selected else None, "fps": capture_manager.fps, "gpu_accelerated": True}


@app.put("/api/capture/settings")
def save_capture_settings(request: CaptureSettingsRequest) -> dict[str, object]:
    return {"fps": capture_manager.configure(request.fps), "gpu_accelerated": True}


@app.post("/api/capture/auto-bind")
def auto_bind_capture(request: CaptureAutoBindRequest) -> dict[str, object]:
    process_name = request.process_name.strip()
    window_title = request.window_title.strip()
    if request.game_id:
        game = _game_profile(request.game_id)
        process_name = process_name or game.process_name.strip()
        window_title = window_title or game.name.strip()
    if not process_name and not window_title:
        raise HTTPException(422, "Provide game_id, process_name, or window_title")
    try:
        source = capture_manager.auto_select(
            process_name=process_name,
            window_title=window_title,
            timeout=max(0.0, min(float(request.wait_seconds), 120.0)),
        )
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    held = _hold_window_size(game, source.hwnd) if request.game_id else None
    if source.hwnd:
        _bring_to_foreground(source.hwnd)
        try:
            overlay.attach_to_window(source.hwnd)
        except Exception as error:
            log_service.debug("HUD", f"自动附着 HUD 略过: {error}")
    result: dict[str, object] = {"selected": source.json(), "capture_bound": True}
    if held:
        result["window_size_lock"] = held
    return result

@app.post("/api/capture/source/{source_id:path}")
def select_capture_source(source_id: str) -> dict[str, object]:
    try: return {"selected": capture_manager.select(source_id).json()}
    except KeyError as error: raise HTTPException(404, "Capture source is no longer available") from error


@app.post("/api/capture/stop")
def stop_capture() -> dict[str, bool]:
    """Release the selected capture source without changing the HUD state."""

    capture_manager.clear()
    return {"stopped": True}

@app.get("/api/capture/preview")
def capture_preview() -> Response:
    source = capture_manager.selected
    if source is None: raise HTTPException(409, "Select a capture source first")
    if source.hwnd is not None:
        # WGC captures the target HWND itself, excluding our external HUD and
        # any other top-level desktop window.
        try:
            frame = capture_manager.grab(timeout=2.0)
        except TimeoutError as error:
            raise HTTPException(504, "Timed out waiting for a window frame") from error
        except RuntimeError as error:
            raise HTTPException(503, str(error)) from error
    else:
        # Window frames can extend outside a monitor; DXcam needs a valid crop.
        import ctypes
        user32 = ctypes.windll.user32
        screen_width, screen_height = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
        left, top = max(0, source.bounds.x), max(0, source.bounds.y)
        right, bottom = min(screen_width, source.bounds.x + source.bounds.width), min(screen_height, source.bounds.y + source.bounds.height)
        if right <= left or bottom <= top:
            raise HTTPException(422, "Selected window is outside the visible desktop")
        with overlay.hidden_during_capture():
            frame = capture_screen(Rect(left, top, right - left, bottom - top))
    return Response(_encode_preview_jpeg(frame), media_type="image/jpeg")


@app.get("/api/capture/frame")
def capture_frame() -> Response:
    """Return full-resolution uncompressed frame from active capture source."""
    import cv2
    source = capture_manager.selected
    if source is None:
        raise HTTPException(409, "Select a capture source first")
    if source.hwnd is not None:
        try:
            frame = capture_manager.grab(timeout=2.0)
        except TimeoutError as error:
            raise HTTPException(504, "Timed out waiting for a window frame") from error
        except RuntimeError as error:
            raise HTTPException(503, str(error)) from error
    else:
        import ctypes
        user32 = ctypes.windll.user32
        screen_width, screen_height = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
        left, top = max(0, source.bounds.x), max(0, source.bounds.y)
        right, bottom = min(screen_width, source.bounds.x + source.bounds.width), min(screen_height, source.bounds.y + source.bounds.height)
        if right <= left or bottom <= top:
            raise HTTPException(422, "Selected window is outside the visible desktop")
        with overlay.hidden_during_capture():
            frame = capture_screen(Rect(left, top, right - left, bottom - top))
    success, encoded = cv2.imencode(".png", frame)
    if not success:
        raise HTTPException(500, "Unable to encode capture frame")
    return Response(encoded.tobytes(), media_type="image/png")


def _encode_preview_jpeg(frame: np.ndarray) -> bytes:
    """Resize and encode a BGR frame without an intermediate RGB copy."""

    import cv2

    height, width = frame.shape[:2]
    scale = min(640 / width, 360 / height, 1.0)
    if scale < 1.0:
        frame = cv2.resize(
            frame,
            (max(1, round(width * scale)), max(1, round(height * scale))),
            interpolation=cv2.INTER_AREA,
        )
    success, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 70])
    if not success:
        raise HTTPException(500, "Unable to encode capture preview")
    return encoded.tobytes()


@app.post("/api/overlay/attach/{source_id:path}")
def attach_overlay(source_id: str) -> dict[str, object]:
    """Attach the click-through HUD to a selected game window."""

    try:
        source = capture_manager.select(source_id)
    except KeyError as error:
        raise HTTPException(404, "Capture source is no longer available") from error
    if source.hwnd is None:
        raise HTTPException(400, "A window capture source is required for the HUD")
    overlay.attach_to_window(source.hwnd)
    overlay.write(f"GameSight HUD attached: {source.label}")
    return {"attached": True, "source": source.json()}


@app.post("/api/overlay/detach")
def detach_overlay() -> dict[str, object]:
    overlay.detach()
    return {"attached": False}


@app.get("/api/overlay/status")
def overlay_status() -> dict[str, int | None]:
    return {"target_hwnd": overlay.target_hwnd}


class OsdTargetRequest(BaseModel):
    process_name: str
    backend: str
    enabled: bool = False
    label: str = ""


@app.get("/api/osd/targets")
def osd_targets() -> dict[str, list[dict[str, object]]]:
    return {"targets": [target.json() for target in osd_registry.list()]}


@app.put("/api/osd/targets")
def save_osd_target(request: OsdTargetRequest) -> dict[str, object]:
    """Persist one explicit, user-entered process whitelist target."""

    try:
        target = osd_registry.upsert(OsdTarget(**request.model_dump()))
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return {"target": target.json()}


def run() -> None:
    """Launch the console on localhost only."""

    _patch_windows_proactor()
    enable_per_monitor_dpi_awareness()
    from gamesight import enable_windows_ansi_support

    enable_windows_ansi_support()

    uvicorn.run(
        "gamesight.web.app:app",
        host="127.0.0.1",
        port=8787,
        reload=False,
        access_log=False,
        log_level="debug",
        use_colors=True,
    )


if __name__ == "__main__":
    run()
