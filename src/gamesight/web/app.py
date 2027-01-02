"""Local-only HTTP API and WebUI entry point."""

from __future__ import annotations

import ctypes
from contextlib import asynccontextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import time
import sys
from urllib.parse import quote

import numpy as np
import uvicorn
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from threading import Thread
from typing import Any, Literal
from gamesight.core.run_params import declared_params, resolve_params, task_script_ids
from gamesight import __version__
from gamesight.mcp_follow import RUNNING_BUILD
from gamesight.web import system_ops
from gamesight.vision.screens import load_rules
from gamesight.core.screen_nav import destinations
from gamesight.web.access import LocalAccessMiddleware
from gamesight.web.agent_access import MESSAGE as AGENT_REFUSED, AgentAccessMiddleware
from gamesight.capture import CaptureManager
from gamesight.capture.live import LiveViewer
from gamesight.capture.remote import FeedClient, FeedError, RemoteSettings, RemoteSettingsStore, check_base_url, check_token, try_connection
from gamesight.core import view_only
from gamesight.core.callers import CallerBook, acting, is_remote_source
from gamesight.web.desk import Desk
from gamesight.web.web_user import web_key
from gamesight.core.capture import capture_screen
from gamesight.core.contracts import Rect
from gamesight.core.logging_service import log_service
from gamesight.core.overlay import LogOverlay
from gamesight.core.managed import ManagedPrograms, NotManagedError, game_process_name, program_key, remote_only
from gamesight.core.assist import MAX_TIMEOUT_SECONDS, MIN_TIMEOUT_SECONDS, AssistError
from gamesight.core.run_reports import INTERRUPTED_REASON, RunOptions, new_run_id, run_reports
from gamesight.core.script_runner import ScriptRunner, _process_is_elevated, _process_is_running
from gamesight.core.stealth_bar import (
    StealthBarConfig,
    compute_stealth_snapshot,
    stealth_status_bar,
)
from gamesight.core.user_prompts import user_prompt_broker
from gamesight.hud import HudSettingsRegistry
from gamesight.core.overlay import HudStyle
from gamesight.input.guarded import GuardedInputController
from gamesight.input.macro_runtime import MacroRuntime
from gamesight.input.quiet import QuietSettingsStore
from gamesight.input.quiet_win import quiet_desktop
from gamesight.input.sendinput import SendInputController
from gamesight.osd import OsdRegistry, OsdTarget
from gamesight.platform_windows import enable_per_monitor_dpi_awareness
from gamesight.profiles import GameProfile, ProfileRegistry, ScriptProfile, TaskProfile
from gamesight.stamina import (
    GameStaminaConfig,
    StaminaManager,
    StaminaScheduler,
    StaminaTargetOption,
    read_overflow_from_frame,
    read_stamina_details_from_frame,
    read_stamina_from_frame,
)
from gamesight.storage import (
    is_network_path,
    app_paths,
    archive_asset,
    asset_records,
    character_catalog,
    migrate_legacy_layout,
    register_asset,
    resolve_asset_reference,
    update_asset_metadata,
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


def _collect_stealth_snapshot(cfg: StealthBarConfig):
    from gamesight.vdd import parsec_vdd_manager
    from gamesight.windowing import get_input_control_probe

    vdd_info = parsec_vdd_manager.status()
    vdd_active = bool(vdd_info.get("active_indices"))
    managed_hwnds = {int(w["hwnd"]) for w in (vdd_info.get("managed_windows") or []) if w.get("hwnd")}
    selected = capture_manager.selected
    if selected is not None and selected.hwnd is not None and vdd_active:
        managed_hwnds.add(int(selected.hwnd))

    probe = get_input_control_probe(managed_hwnds if managed_hwnds else None)
    exec_status = script_runner.get_status()
    waiting_user = bool(user_prompt_broker.pending_snapshots())
    return compute_stealth_snapshot(
        config=cfg,
        vdd_active=vdd_active,
        virtual_display_enabled=bool(exec_status.virtual_display),
        script_running=bool(exec_status.is_running and not exec_status.is_paused),
        script_paused=bool(exec_status.is_paused),
        snap_back=bool(exec_status.snap_back or exec_status.quiet.get("enabled")),
        input_borrowing=stealth_status_bar.input_borrowing_active(),
        cursor_clipped=bool(probe.get("cursor_clipped")),
        foreground_on_managed=bool(probe.get("foreground_on_managed")),
        waiting_user_prompt=waiting_user,
        agent_heartbeat_active=stealth_status_bar.agent_heartbeat_active(),
    )


stealth_status_bar.set_state_collector(_collect_stealth_snapshot)


def _pre_restart_cleanup() -> None:
    """服务退出/重启前快速唤醒阻塞请求并停止后台守护与虚拟屏。"""
    for fn in (
        user_prompt_broker.shutdown_waiters,
        lambda: script_runner.interrupt(INTERRUPTED_REASON),
        stamina_scheduler.stop,
        stealth_status_bar.stop,
        execution_hotkey_manager.stop,
        capture_manager.close,
        live_viewer.close,
        _leave_virtual_display,
    ):
        try:
            fn()
        except Exception:
            pass


system_ops.register_shutdown_hook(_pre_restart_cleanup)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _patch_windows_proactor()
    enable_per_monitor_dpi_awareness()
    macro_runtime.start()
    execution_hotkey_manager.start()
    shelter.start()
    stealth_status_bar.start()
    stamina_scheduler.start()
    device_desk.start()
    log_service.info("SYSTEM", f"GameSight 服务已启动 (v{__version__})，端口 8787 就绪。")
    try:
        yield
    finally:
        from gamesight.vdd import parsec_vdd_manager

        device_desk.stop()
        script_runner.interrupt(INTERRUPTED_REASON)
        stamina_scheduler.stop()
        stealth_status_bar.stop()
        _leave_virtual_display()
        execution_hotkey_manager.stop()
        macro_runtime.close()
        capture_manager.close()
        live_viewer.close()
        log_service.info("SYSTEM", "GameSight 服务正在退出...")


# 谁在用由它们管；里面用到的对象在后面才建，所以传函数
device_desk = Desk(
    lambda: capture_manager,
    lambda: script_runner,
    lambda ticket: caller_book.resolve(ticket),
    lambda: macro_runtime.status().state == "playing",
)

app = FastAPI(
    title="GameSight Local API",
    version=__version__,
    description="Local control surface for GameSight automation.",
    lifespan=lifespan,
)
app.add_middleware(
    AgentAccessMiddleware,
    allowed=lambda: remote_settings.load().agent_access,
    watching=view_only.active,
    operating=lambda: bool(capture_manager.remote_control.get("state")),
    resolve=lambda ticket: caller_book.resolve(ticket),
    desk=device_desk,
    selected=lambda: capture_manager.selected,
    checkable=lambda: caller_book.ready(),
    required=lambda: remote_settings.load().must_identify,
    is_user=web_key.carried,
)
app.add_middleware(LocalAccessMiddleware)  # 后加的在外层，先判断
def _macro_click_snapshot(screen_x: int, screen_y: int) -> tuple[np.ndarray, tuple[int, int]] | None:
    """捕获点击瞬间的游戏帧并把桌面坐标映射到帧内像素坐标。"""
    import cv2

    frame, source = capture_manager.latest_frame_with_source()
    if frame is None or view_only.is_remote(source):  # 本机点的位置在远程画面上没有意义
        return None
    if frame.ndim == 3 and frame.shape[2] == 4:
        frame = cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)
    else:
        frame = frame.copy()
    frame_h, frame_w = frame.shape[:2]
    hwnd = getattr(source, "hwnd", None) if source is not None else None
    bounds = getattr(source, "bounds", None) if source is not None else None

    if hwnd and sys.platform == "win32":
        class Point(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        class ClientRect(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        pt = Point(int(screen_x), int(screen_y))
        rect = ClientRect()
        user32 = ctypes.windll.user32
        if not user32.ScreenToClient(int(hwnd), ctypes.byref(pt)) or not user32.GetClientRect(int(hwnd), ctypes.byref(rect)):
            return None
        client_w = max(1, rect.right - rect.left)
        client_h = max(1, rect.bottom - rect.top)
        fx = int(round(pt.x * (frame_w / client_w)))
        fy = int(round(pt.y * (frame_h / client_h)))
    elif bounds is not None:
        fx = int(screen_x) - int(getattr(bounds, "x", 0))
        fy = int(screen_y) - int(getattr(bounds, "y", 0))
    else:
        fx, fy = int(screen_x), int(screen_y)

    if not (0 <= fx < frame_w and 0 <= fy < frame_h):
        return None
    return frame, (fx, fy)


remote_settings = RemoteSettingsStore()
caller_book = CallerBook(remote_settings)
capture_manager = CaptureManager(remote_settings)
live_viewer = LiveViewer()
macro_runtime = MacroRuntime(
    snapshot_provider=_macro_click_snapshot,
    controller_factory=lambda: (
        script_runner._get_controller()
        if script_runner.quiet_active
        else GuardedInputController(SendInputController(), programs)
    ),
    session_factory=lambda stop: script_runner.input_session(
        "tap", "播放录制的键鼠", hwnd=getattr(capture_manager.selected, "hwnd", None) or 0, stop_event=stop
    ),
)
hud_registry = HudSettingsRegistry()
overlay = LogOverlay(lines=4, style=hud_registry.load())
osd_registry = OsdRegistry()
profile_registry = ProfileRegistry()
quiet_settings = QuietSettingsStore()
script_runner = ScriptRunner(
    overlay,
    profile_registry=profile_registry,
    capture_manager=capture_manager,
    quiet_settings=quiet_settings,
    quiet_desktop=quiet_desktop(),
)
programs = ManagedPrograms(lambda: profile_registry.games())


def _on_vdd_auto_teardown(expired_windows: list[Any]) -> None:
    """被虚拟屏托管的窗口全部退出后，同步清理已失效的捕获源与 HUD 状态。"""
    expired_hwnds = {int(getattr(item, "hwnd", 0) or 0) for item in expired_windows}
    selected = capture_manager.selected
    if selected is not None and selected.hwnd in expired_hwnds:
        capture_manager.clear()
        try:
            overlay.detach()
        except Exception:
            pass
    with script_runner._lock:
        if script_runner._current_status.captured_hwnd in expired_hwnds:
            script_runner._current_status.captured_hwnd = None
            script_runner._current_status.captured_process = ""
    _on_vdd_focus_release(expired_hwnds)


from gamesight.vdd import parsec_vdd_manager as _parsec_vdd_manager

_parsec_vdd_manager.add_teardown_listener(_on_vdd_auto_teardown)


def _on_vdd_focus_release(hwnds: set[int]) -> None:
    """串流重连或游戏卡住时把焦点还给主屏；脚本正在操作游戏时只有安静模式会让出，否则跑完自己还。"""
    if script_runner.get_status().is_running:
        script_runner.quiet_give_way("屏幕布局变了（多半是串流连接或断开）")
    else:
        script_runner.release_focus(hwnds)


_parsec_vdd_manager.add_focus_listener(_on_vdd_focus_release)
script_runner.guard_virtual_display(_parsec_vdd_manager.strays)
shelter = script_runner.attach_shelter(app_paths.var_dir / "run" / "shelter", _parsec_vdd_manager)


def _leave_virtual_display() -> None:
    """退出时虚拟屏上还有游戏，就留给守护进程看着；没有就照旧拔掉。"""
    if not shelter.leave():
        _parsec_vdd_manager.close()


execution_hotkey_manager = ExecutionHotkeyManager(
    config_path=app_paths.config_dir / "execution_hotkeys.json",
    script_runner=script_runner,
)
stamina_manager = StaminaManager(paths=app_paths)


def _stamina_task(cfg: GameStaminaConfig, target_id: str, dry_run: bool) -> TaskProfile | None:
    """没指定去向时跑配置里绑定的任务；返回 None 表示只跑清体力这一步。"""
    if target_id or dry_run or not cfg.task_id:
        return None
    return next((t for t in profile_registry.tasks() if t.id == cfg.task_id), None)


def _trigger_stamina_execution(
    cfg: GameStaminaConfig,
    *,
    target_id: str = "",
    dry_run: bool = False,
    reserve: int | None = None,
    options: RunOptions | None = None,
) -> tuple[bool, str]:
    """由后台定时调度器或手动触发的统一清体力入口。"""
    profile_registry.ensure_defaults()
    game = next((g for g in profile_registry.games() if g.id == cfg.game_id), None)
    target = cfg.current_target(target_id)
    remote = remote_only(game)
    if remote and script_runner.remote_input() is None:
        problem = f"「{game.name}」在远程电脑上，先在预览页连上并取得操作权限，再清体力。"
        log_service.warn("SYSTEM", problem)
        return False, problem
    if view_only.active() and not remote:
        problem = str(view_only.ViewOnlyError("清体力"))
        log_service.warn("SYSTEM", problem)
        return False, problem
    if problem := script_runner.quiet_problem(options.quiet if options else None, wake=True):
        log_service.warn("SYSTEM", problem)
        return False, problem
    if cfg.use_virtual_display and not remote:
        try:
            script_runner.set_virtual_display(True)
        except Exception as error:
            log_service.debug("SYSTEM", f"清体力开启虚拟屏略过: {error}")

    task = _stamina_task(cfg, target_id, dry_run)
    if task is not None:
        params = _checked_params(task_script_ids(task), {} if reserve is None else {"reserve_stamina": reserve})
        scripts_map = {s.id: s for s in profile_registry.scripts()}
        Thread(
            target=script_runner.run_task,
            args=(task, scripts_map),
            kwargs={"params": params, "options": options},
            name=f"stamina-task-{cfg.game_id}",
            daemon=True,
        ).start()
        return True, f"已启动任务「{task.name}」({task.id})"

    step_args = ['on_failure="skip_script"']
    if target is not None:
        step_args.append(f'target_id="{target.id}"')
    if dry_run:
        step_args.append("dry_run=true")
    if reserve is not None:
        step_args.append(f"reserve={reserve}")
    temp_script = ScriptProfile(
        id=f"__stamina_auto_{cfg.game_id}",
        game_id=cfg.game_id,
        name=f"智能清体力·{target.label if target else cfg.game_id}",
        description="按当前选定去向与体力规划自动执行一次清体力",
        enabled=True,
        steps=(f"smart_clear_stamina({', '.join(step_args)})",),
    )
    Thread(
        target=script_runner.run_script,
        args=(temp_script, game),
        kwargs={"options": options},
        name=f"stamina-run-{cfg.game_id}",
        daemon=True,
    ).start()
    return True, f"已启动智能清体力「{target.label if target else cfg.game_id}」"


stamina_scheduler = StaminaScheduler(
    manager=stamina_manager,
    game_ids_provider=lambda: [g.id for g in profile_registry.games() if not g.remote_only],  # 远程的不到点自己动别人的电脑
    is_busy_provider=lambda: bool(script_runner.get_status().is_running),
    trigger_callback=lambda cfg: _trigger_stamina_execution(cfg, options=RunOptions(trigger="schedule")),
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

    return {"status": "ready", "version": __version__, "build": RUNNING_BUILD}


class WebSessionRequest(BaseModel):
    key: str = Field(max_length=1000, repr=False)


@app.get("/api/enter", include_in_schema=False)
def enter(key: str = "") -> Response:
    """带口令的链接：换成 cookie，再跳到首页，口令不留在地址栏里。"""
    response = RedirectResponse("/", 303, {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
    if web_key.opens(key):
        web_key.give(response)
    return response


@app.get("/api/web-session")
def web_session(request: Request, response: Response) -> dict[str, bool]:
    """这个浏览器进来过没有，不进来能不能用。进来过的顺便把 cookie 续上。"""
    if signed_in := web_key.carried(request.scope):
        web_key.give(response)
    return {"signed_in": signed_in, "required": remote_settings.load().must_identify}


@app.post("/api/web-session")
def open_web_session(request: WebSessionRequest, response: Response) -> dict[str, bool]:
    if not web_key.opens(request.key):
        raise HTTPException(403, "口令不对，或者链接已经用过了")
    web_key.give(response)
    return {"signed_in": True}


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
    virtual_display: bool = False
    # 没带这个字段的旧页面保存时保持原值
    launch_script: str | None = None
    launcher_process: str | None = None
    stamina_sync_script: str | None = None
    stamina_exit_script: str | None = None
    remote_only: bool | None = None


class ScriptProfileRequest(BaseModel):
    id: str
    game_id: str = ""
    name: str
    description: str = ""
    enabled: bool = True
    steps: list[str] = Field(default_factory=list)
    scope: str = "game"
    # 没带这个字段的旧页面保存时保持原值
    params: list[dict[str, Any]] | None = None
    finish_at: str | None = None


class TaskProfileRequest(BaseModel):
    id: str
    game_id: str = ""
    name: str
    description: str = ""
    enabled: bool = True
    scripts: list[Any] = Field(default_factory=list)
    steps: list[str] = Field(default_factory=list)
    scope: str = "game"
    # 这两个不传就保留原来的
    finish_at: str | None = None
    recover: dict[str, Any] | None = None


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


class RemoteViewRequest(BaseModel):
    """看对方的整屏还是一个窗口；编号来自 /api/capture/remote/windows。"""

    mode: Literal["screen", "window"] = "screen"
    screen: str = Field(default="", max_length=100)
    window: str = Field(default="", max_length=100)

    def clean(self) -> dict[str, str]:
        if self.mode == "window" and not self.window.strip():
            raise HTTPException(422, "要写看哪个窗口")
        chosen = self.window if self.mode == "window" else self.screen
        return {"mode": self.mode, **({self.mode: chosen.strip()} if chosen.strip() else {})}


class CaptureSelectRequest(BaseModel):
    view: RemoteViewRequest | None = None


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


def _require_local() -> None:
    """会动到本机的接口都挂上它：选着远程来源时直接拒绝。"""
    try:
        view_only.require_local()
    except view_only.ViewOnlyError as error:
        raise HTTPException(409, str(error)) from error


LOCAL_ONLY = [Depends(_require_local)]


def _may_see(request: Request, source: str) -> bool:
    """来的人能不能看对着这台电脑的画面和运行细节；用户自己在网页上都能看。"""
    if (caller := request.scope.get("caller")) is not None:
        return caller.may_watch(source)
    return not (request.scope.get("no_remote_runs") and is_remote_source(source))


@app.get("/api/macro/status")
def macro_status() -> dict[str, object]:
    return macro_runtime.status().json()


@app.get("/api/macro/steps")
def macro_steps() -> dict[str, object]:
    status = macro_runtime.status()
    return {"revision": status.revision, "steps": macro_runtime.task_steps()}


@app.get("/api/macro/semantic-steps")
def macro_semantic_steps(game_id: str = "", save_templates: bool = True) -> dict[str, object]:
    """将最近一次录制导出为带 OCR 区域和自动模板的语义化脚本步骤。"""
    import cv2

    clean_game_id = game_id.strip()
    lang = ""
    if clean_game_id:
        try:
            lang = str(getattr(_game_profile(clean_game_id), "ocr_lang", "") or "")
        except HTTPException:
            clean_game_id = ""

    def register_click_crop(frame: np.ndarray, pos: tuple[int, int], click_index: int) -> str | None:
        if not save_templates or not clean_game_id:
            return None
        frame_h, frame_w = frame.shape[:2]
        fx, fy = pos
        half = 32
        left = max(0, min(frame_w - 1, fx - half))
        top = max(0, min(frame_h - 1, fy - half))
        right = min(frame_w, left + 64)
        bottom = min(frame_h, top + 64)
        if right - left < 16 or bottom - top < 16:
            return None
        success, encoded = cv2.imencode(".png", frame[top:bottom, left:right])
        if not success:
            return None
        record = register_asset(
            profile_registry.paths,
            clean_game_id,
            f"rec_{macro_runtime.status().revision}_{click_index}",
            encoded.tobytes(),
            source_size=(frame_w, frame_h),
            source_rect=(left, top, right - left, bottom - top),
        )
        return f"asset://{record['id']}"

    status = macro_runtime.status()
    steps, snapshot_count = macro_runtime.semantic_steps(
        asset_registrar=register_click_crop if (save_templates and clean_game_id) else None,
        lang=lang,
    )
    return {"revision": status.revision, "steps": steps, "snapshot_count": snapshot_count}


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


@app.post("/api/macro/play", dependencies=LOCAL_ONLY)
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
        data = request.model_dump()
        saved = next((item for item in profile_registry.games() if item.id == request.id.strip()), None)
        for key in ("launch_script", "launcher_process", "stamina_sync_script", "stamina_exit_script"):
            if data[key] is None:
                data[key] = getattr(saved, key) if saved else ""
        if data["remote_only"] is None:
            data["remote_only"] = bool(saved and saved.remote_only)
        data["added_by"] = saved.added_by if saved else ""
        profile = profile_registry.upsert_game(GameProfile(**data))
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return {"game": profile.json()}


def _effective_game_process_name(game: GameProfile) -> str:
    return game_process_name(game)


@app.get("/api/games/processes")
def list_game_processes() -> dict[str, object]:
    """Return runtime process, window, capture, and virtual-display state for configured games."""
    import psutil
    from gamesight.vdd import parsec_vdd_manager

    profile_registry.ensure_defaults()
    games_list = profile_registry.games()

    procs_by_name: dict[str, list[dict[str, object]]] = {}
    for proc in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            raw_name = (proc.info.get("name") or "").strip()
            if not raw_name:
                continue
            key = raw_name.lower().removesuffix(".exe")
            mem = proc.info.get("memory_info")
            rss_mb = round(float(mem.rss) / (1024 * 1024), 1) if mem else 0.0
            procs_by_name.setdefault(key, []).append({"pid": int(proc.info["pid"]), "memory_mb": rss_mb})
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    windows = [src.json() for src in capture_manager.sources() if src.kind == "window"]
    windows_by_name: dict[str, list[dict[str, object]]] = {}
    for win in windows:
        w_proc = str(win.get("process_name") or "").strip().lower().removesuffix(".exe")
        if w_proc:
            windows_by_name.setdefault(w_proc, []).append(win)

    vdd_info = parsec_vdd_manager.status()
    managed_windows = vdd_info.get("managed_windows") if isinstance(vdd_info, dict) else []
    managed_by_hwnd = {
        int(item["hwnd"]): item
        for item in (managed_windows or [])
        if isinstance(item, dict) and item.get("hwnd") is not None
    }
    selected_hwnd = capture_manager.selected.hwnd if capture_manager.selected else None

    entries: list[dict[str, object]] = []
    for g in games_list:
        target_proc = _effective_game_process_name(g)
        if g.remote_only:  # 这台电脑上的同名程序不归它管
            entries.append({"game_id": g.id, "name": g.name, "process_name": target_proc, "remote_only": True, "virtual_display_pref": False,
                            "running": False, "installed": None, "pids": [], "memory_mb": 0.0, "windows": [], "captured": False,
                            "on_virtual_display": False, "virtual_device": ""})
            continue
        key = target_proc.lower().removesuffix(".exe") if target_proc else ""
        matched_procs = procs_by_name.get(key, []) if key else []
        matched_wins = windows_by_name.get(key, []) if key else []
        pids = [int(p["pid"]) for p in matched_procs]
        memory_mb = round(sum(float(p["memory_mb"]) for p in matched_procs), 1)

        vdd_device = ""
        on_vdd = False
        captured = False
        for win in matched_wins:
            hwnd = int(win["hwnd"])
            if selected_hwnd is not None and hwnd == selected_hwnd:
                captured = True
            managed = managed_by_hwnd.get(hwnd)
            if managed:
                on_vdd = True
                vdd_device = str(managed.get("device_name") or "")

        entries.append(
            {
                "game_id": g.id,
                "name": g.name,
                "process_name": target_proc,
                "virtual_display_pref": bool(g.virtual_display),
                "running": bool(pids or matched_wins),
                "installed": os.path.isfile(g.launch_path) if g.launch_path else None,
                "pids": pids,
                "memory_mb": memory_mb,
                "windows": matched_wins,
                "captured": captured,
                "on_virtual_display": on_vdd,
                "virtual_device": vdd_device,
            }
        )
    return {"processes": entries}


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


def _game_here(game_id: str) -> GameProfile:
    """要动这台电脑上的游戏时用它。"""
    game = _game_profile(game_id)
    if game.remote_only:
        raise HTTPException(409, f"「{game.name}」是从远程电脑上登记的，只能对着远程窗口跑。这台电脑上也要用，先在「游戏」页取消「只在远程电脑上用」。")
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
        "category": record.get("category", "ui"),
    }
    for key in ("character_id", "character_name", "role", "variant", "tags"):
        if record.get(key):
            result[key] = record[key]
    size = record.get("source_size")
    if isinstance(size, dict) and size.get("width") and size.get("height"):
        result["source_size"] = f"{size['width']}x{size['height']}"
    return result


def _grab_capture_bgr() -> np.ndarray:
    """从当前已绑定的捕获源截取 BGR 帧，无可用源或超时则抛出 HTTPException。"""
    import cv2

    source = capture_manager.selected
    if source is None:
        raise HTTPException(409, "请先在【进程】页绑定游戏捕获窗口")
    if source.hwnd is not None or view_only.is_remote(source):
        try:
            frame = capture_manager.grab(timeout=2.0)
        except TimeoutError as error:
            raise HTTPException(504, "等待游戏窗口画面超时") from error
        except RuntimeError as error:
            raise HTTPException(503, str(error)) from error
    else:
        user32 = ctypes.windll.user32
        screen_width, screen_height = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
        left, top = max(0, source.bounds.x), max(0, source.bounds.y)
        right, bottom = min(screen_width, source.bounds.x + source.bounds.width), min(screen_height, source.bounds.y + source.bounds.height)
        if right <= left or bottom <= top:
            raise HTTPException(422, "Selected window is outside the visible desktop")
        with overlay.hidden_during_capture():
            frame = capture_screen(Rect(left, top, right - left, bottom - top))
    if frame.ndim == 3 and frame.shape[2] == 4:
        return cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)
    return frame


class AssetMetadataRequest(BaseModel):
    category: str | None = None
    name: str | None = None
    character_id: str | None = None
    character_name: str | None = None
    role: str | None = None
    variant: str | None = None
    tags: list[str] | None = None
    move_to_category_dir: bool = True


class CharacterIdentifyRequest(BaseModel):
    region: str = ""
    slot_regions: list[str] = Field(default_factory=list)
    threshold: float = 0.80
    variants: list[str] = Field(default_factory=list)


class CombatProfileRequest(BaseModel):
    id: str
    name: str
    description: str = ""
    enabled: bool = True
    adapter: str = "generic"
    tempo: float = 1.0
    auto_identify_squad: bool = False
    squad_scan_region: str = ""
    squad: list[dict[str, Any]] = Field(default_factory=list)
    opener_steps: list[str] = Field(default_factory=list)
    loop_steps: list[str] = Field(default_factory=list)
    indicators: list[dict[str, Any]] = Field(default_factory=list)
    triggers: list[dict[str, Any]] = Field(default_factory=list)
    completion: dict[str, Any] = Field(default_factory=dict)


class QuantizeMacroRequest(BaseModel):
    steps: list[str] = Field(default_factory=list)
    quantize_grid: float = 0.05


@app.get("/api/games/{game_id}/assets")
def game_assets(game_id: str, category: str = "") -> dict[str, object]:
    game = _game_profile(game_id)
    assets = [_asset_json(game, record) for record in asset_records(profile_registry.paths, game.id, category=category)]
    return {"game_id": game.id, "assets": assets}


@app.post("/api/games/{game_id}/assets")
async def upload_game_asset(
    game_id: str,
    file: UploadFile = File(...),
    source_width: int = Form(0),
    source_height: int = Form(0),
    source_x: int = Form(-1),
    source_y: int = Form(-1),
    category: str = Form("ui"),
    character_id: str = Form(""),
    character_name: str = Form(""),
    role: str = Form(""),
    variant: str = Form(""),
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
        category=category,
        character_id=character_id,
        character_name=character_name,
        role=role,
        variant=variant,
    )
    return {"asset": _asset_json(game, record)}


@app.patch("/api/games/{game_id}/assets/{asset_id}")
def update_game_asset_meta(game_id: str, asset_id: str, request: AssetMetadataRequest) -> dict[str, object]:
    game = _game_profile(game_id)
    try:
        updated = update_asset_metadata(
            profile_registry.paths,
            game.id,
            asset_id,
            category=request.category,
            name=request.name,
            character_id=request.character_id,
            character_name=request.character_name,
            role=request.role,
            variant=request.variant,
            tags=request.tags,
            move_to_category_dir=request.move_to_category_dir,
        )
    except KeyError as error:
        raise HTTPException(404, str(error)) from error
    return {"asset": _asset_json(game, updated)}


@app.get("/api/games/{game_id}/screens")
def game_screens(game_id: str) -> dict[str, object]:
    """脚本认路用的画面规则（screens.json），只读，给网页展示。"""
    game = _game_profile(game_id)
    try:
        rules = load_rules(Path(profile_registry.paths.workspace_dir), game.id)
    except (ValueError, KeyError, TypeError) as error:
        raise HTTPException(422, f"screens.json 写得不对：{error}") from error
    reachable = {rule.id for rule in destinations(rules)}
    return {
        "screens": [
            {
                "id": rule.id,
                "name": rule.name,
                "kind": rule.kind,
                "reason": rule.reason,
                "forbidden": bool(getattr(rule, "forbidden", False)),
                "texts": [text for text, _region in rule.all],
                "leave": list(rule.leave),
                "go": sorted(rule.go),
                "destination": rule.id in reachable,
                "calibrated": rule.calibrated,
            }
            for rule in rules
        ]
    }


@app.get("/api/games/{game_id}/characters")
def list_game_characters(game_id: str) -> dict[str, object]:
    game = _game_profile(game_id)
    catalog = character_catalog(profile_registry.paths, game.id)
    enriched = [
        {
            **entry,
            "assets": [_asset_json(game, a) for a in entry.get("assets", [])],
        }
        for entry in catalog
    ]
    return {"game_id": game.id, "characters": enriched}


@app.post("/api/games/{game_id}/characters/identify")
def identify_game_characters(game_id: str, request: CharacterIdentifyRequest | None = None) -> dict[str, object]:
    from gamesight.vision.character_matcher import identify_characters_on_frame

    game = _game_profile(game_id)
    req = request or CharacterIdentifyRequest()
    frame = _grab_capture_bgr()
    res = identify_characters_on_frame(
        frame,
        paths=profile_registry.paths,
        game_id=game.id,
        threshold=float(req.threshold),
        region=req.region,
        slot_regions=req.slot_regions or None,
        variants=tuple(req.variants) if req.variants else None,
    )
    return res


@app.get("/api/combat/adapters")
def get_combat_adapters() -> dict[str, object]:
    from gamesight.combat import get_combat_adapter, list_combat_adapters

    adapters = []
    for info in list_combat_adapters():
        adapter = get_combat_adapter(info["id"])
        adapters.append(
            {
                **info,
                "default_indicators": [ind.json() for ind in adapter.default_indicators()],
                "default_squad": [slot.json() for slot in adapter.default_squad()],
            }
        )
    return {"adapters": adapters}


@app.get("/api/games/{game_id}/combat-profiles")
def list_game_combat_profiles(game_id: str) -> dict[str, object]:
    from gamesight.combat import CombatProfileRegistry

    game = _game_profile(game_id)
    reg = CombatProfileRegistry(paths=profile_registry.paths)
    reg.ensure_default(game.id, game.name)
    return {"game_id": game.id, "profiles": [p.json() for p in reg.list_profiles(game.id)]}


@app.put("/api/games/{game_id}/combat-profiles")
def save_game_combat_profile(game_id: str, request: CombatProfileRequest) -> dict[str, object]:
    from gamesight.combat import CombatProfile, CombatProfileRegistry

    game = _game_profile(game_id)
    reg = CombatProfileRegistry(paths=profile_registry.paths)
    try:
        profile = CombatProfile.from_dict({**request.model_dump(), "game_id": game.id})
        saved = reg.upsert(profile)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return {"profile": saved.json()}


@app.delete("/api/games/{game_id}/combat-profiles/{profile_id}")
def delete_game_combat_profile(game_id: str, profile_id: str) -> dict[str, object]:
    from gamesight.combat import CombatProfileRegistry

    game = _game_profile(game_id)
    reg = CombatProfileRegistry(paths=profile_registry.paths)
    if not reg.delete(game.id, profile_id):
        raise HTTPException(404, "Combat profile not found")
    return {"deleted": True, "profile_id": profile_id}


@app.post("/api/games/{game_id}/combat-profiles/{profile_id}/inspect-frame")
def inspect_combat_profile_frame(game_id: str, profile_id: str) -> dict[str, object]:
    import base64
    from gamesight.combat import CombatPerception, CombatProfileRegistry, annotate_indicators_preview

    game = _game_profile(game_id)
    reg = CombatProfileRegistry(paths=profile_registry.paths)
    profile = reg.get(game.id, profile_id)
    if profile is None:
        raise HTTPException(404, "Combat profile not found")
    frame = _grab_capture_bgr()
    perception = CombatPerception(paths=profile_registry.paths, game_id=game.id, ocr_lang=game.ocr_lang)
    readings = perception.evaluate_all(frame, profile.indicators, force_ocr=True)
    preview_jpg = annotate_indicators_preview(frame, profile.indicators, readings)
    return {
        "game_id": game.id,
        "profile_id": profile.id,
        "frame_size": f"{frame.shape[1]}x{frame.shape[0]}",
        "readings": [r.json() for r in readings.values()],
        "preview_data_url": f"data:image/jpeg;base64,{base64.b64encode(preview_jpg).decode('ascii')}" if preview_jpg else "",
    }


@app.post("/api/combat/quantize-macro")
def quantize_macro_combat_steps(request: QuantizeMacroRequest | None = None) -> dict[str, object]:
    from gamesight.combat import quantize_macro_to_rotation

    raw_steps = list(request.steps) if (request and request.steps) else []
    if not raw_steps:
        raw_steps = list(macro_runtime.recorded_steps().get("steps", []))
    grid = max(0.01, min(0.5, float(request.quantize_grid if request else 0.05)))
    return {
        "source_count": len(raw_steps),
        "combat_steps": quantize_macro_to_rotation(raw_steps, quantize_grid=grid),
    }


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
    if is_network_path(raw_path):
        raise HTTPException(422, "不支持网络路径")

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


@app.post("/api/games/{game_id}/launch", dependencies=LOCAL_ONLY)
def launch_game(game_id: str) -> dict[str, object]:
    game = _game_here(game_id)
    _require_quiet_display()
    if game.launch_script:
        if script_runner.get_status().is_running:
            raise HTTPException(409, "有脚本或任务正在执行，等它结束或先停止再启动游戏")
        script = next((item for item in profile_registry.scripts() if item.id == game.launch_script), None)
        if script is None:
            raise HTTPException(422, f"游戏「{game.name}」的启动脚本不存在: {game.launch_script}")
        run = run_script(script.id)
        return {"started": True, "pid": 0, "capture_bound": False, "launch_script": script.id, "name": run["name"]}
    if not game.launch_path:
        raise HTTPException(409, "Set an executable path in the game profile first")
    try:
        from gamesight.core.script_runner import launch_executable

        quiet = script_runner.launch_quietly(game, outside_run=True)
        pid = launch_executable(
            game.launch_path,
            args=game.launch_args,
            cwd=game.launch_cwd,
            auto_elevate=True,
            activate=not quiet,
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
                vdd_move: dict[str, object] | None = None
                if source.hwnd and script_runner._should_use_virtual_display(game):
                    try:
                        vdd_move = script_runner._ensure_window_on_virtual_display(source.hwnd, game, ensure_vdd=True)
                    except Exception as error:
                        log_service.warn("CAPTURE", f"🖥️ 启动后自动移至虚拟屏略过: {error}")
                if source.hwnd:
                    script_runner._focus_game(source.hwnd)
                    try:
                        overlay.attach_to_window(source.hwnd)
                    except Exception as error:
                        log_service.debug("HUD", f"自动附着 HUD 略过: {error}")
                bound = {"capture_bound": True, "selected": source.json()}
                if held:
                    bound["window_size_lock"] = held
                if vdd_move:
                    bound["virtual_display_move"] = vdd_move
            except (LookupError, ValueError) as error:
                log_service.warn("CAPTURE", f"程序已启动，但自动绑定窗口失败: {error}")
                bound = {"capture_bound": False, "capture_error": str(error)}
        return {"started": True, "pid": pid or 0, "wait_seconds": game.launch_wait_seconds, **bound}
    except FileNotFoundError as error:
        raise HTTPException(422, str(error)) from error
    except Exception as error:
        raise HTTPException(500, f"Launch failed: {error}") from error


class TerminateGameRequest(BaseModel):
    force: bool = True
    tree: bool = True


@app.post("/api/games/{game_id}/terminate", dependencies=LOCAL_ONLY)
def terminate_game(game_id: str, request: TerminateGameRequest | None = None) -> dict[str, object]:
    """Terminate a configured game's processes and reclaim any orphaned virtual display."""
    game = _game_here(game_id)
    target_proc = _effective_game_process_name(game)
    if not target_proc:
        raise HTTPException(422, f"游戏「{game.name}」未配置可识别的进程名。")

    force = request.force if request else True
    tree = request.tree if request else True
    log_service.info("SYSTEM", f"🛑 WebUI 请求关闭游戏「{game.name}」进程 ({target_proc})...")

    closed = script_runner.close_game(game, force=force, tree=tree)
    log_service.info(
        "SYSTEM",
        f"✅ 游戏「{game.name}」进程处理完成 (terminated={closed['terminated']})",
    )
    return {
        "game_id": game.id,
        "name": game.name,
        "process_name": target_proc,
        **closed,
    }


@app.get("/api/scripts")
def scripts() -> dict[str, list[dict[str, object]]]:
    profile_registry.ensure_defaults()
    return {"scripts": [profile.json() for profile in profile_registry.scripts()]}


@app.put("/api/scripts")
def save_script(request: ScriptProfileRequest) -> dict[str, object]:
    try:
        saved = next((item for item in profile_registry.scripts() if item.id == request.id.strip()), None)
        params = request.params if request.params is not None else (saved.params if saved else ())
        finish_at = request.finish_at if request.finish_at is not None else (saved.finish_at if saved else "")
        profile = profile_registry.upsert_script(
            ScriptProfile(
                **{**request.model_dump(), "steps": tuple(request.steps), "params": tuple(params), "finish_at": finish_at}
            )
        )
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
    snap_back: bool | None = None
    quiet: bool | None = None  # 不填按安静模式的设置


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
        pinned = {"source": who.source} if (who := acting.get()) is not None else {}
        success = script_runner.run_single_step(step_expr, game=game, snap_back=request.snap_back, quiet=request.quiet, **pinned)
        return {"success": success, "step_expr": step_expr}
    except Exception as e:
        log_service.error("SCRIPT", f"单步调试执行失败: {e}")
        raise HTTPException(500, f"执行单步动作失败: {e}") from e


class RunStartOptions(BaseModel):
    """这次运行从哪里启动、步骤失败时要不要先停下来求助。"""

    run_id: str = Field(default="", pattern=r"^$|^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
    trigger: Literal["web", "mcp"] = "web"
    assist: bool = False
    assist_timeout_seconds: float = Field(default=180.0, ge=MIN_TIMEOUT_SECONDS, le=MAX_TIMEOUT_SECONDS)
    quiet: bool | None = None  # 不填按安静模式的设置

    def options(self, target_id: str) -> RunOptions:
        run_id = self.run_id
        if not run_id or run_reports.path(run_id).exists():
            run_id = new_run_id(target_id, run_reports.root)
        if (who := acting.get()) is None:
            return RunOptions(run_id, self.trigger, self.assist, self.assist_timeout_seconds, quiet=self.quiet)
        device_desk.run_starting(run_id, who.source, who.caller)
        return RunOptions(run_id, self.trigger, self.assist, self.assist_timeout_seconds, quiet=self.quiet, source=who.source)


class RunRequest(RunStartOptions):
    params: dict[str, Any] = Field(default_factory=dict)


def _require_quiet_display(quiet: bool | None = None) -> None:
    if problem := script_runner.quiet_problem(quiet, wake=True):
        raise HTTPException(409, problem)


def _require_idle_runner() -> None:
    current = script_runner.get_status()
    if current.is_running:
        raise HTTPException(409, f"「{current.target_name}」正在执行，等它结束或先停止再启动。")


def _checked_params(script_ids: list[str], given: dict[str, Any]) -> dict[str, Any]:
    """启动前先查参数，写错的马上报给调用方，而不是跑起来才失败。"""
    try:
        resolve_params(declared_params(profile_registry, script_ids), given)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return given


@app.get("/api/scripts/{script_id}/params")
def script_params(script_id: str) -> dict[str, object]:
    return {"params": declared_params(profile_registry, [script_id])}


@app.get("/api/tasks/{task_id}/params")
def task_params(task_id: str) -> dict[str, object]:
    task = next((item for item in profile_registry.tasks() if item.id == task_id), None)
    if task is None:
        raise HTTPException(404, "Task profile not found")
    return {"params": declared_params(profile_registry, task_script_ids(task))}


@app.post("/api/scripts/{script_id}/run")
def run_script(script_id: str, request: RunRequest | None = None) -> dict[str, object]:
    profile_registry.ensure_defaults()
    script = next((item for item in profile_registry.scripts() if item.id == script_id), None)
    if script is None:
        raise HTTPException(404, "Script profile not found")
    params = _checked_params([script.id], request.params if request else {})
    _require_idle_runner()
    options = (request or RunRequest()).options(script.id)
    _require_quiet_display(options.quiet)
    Thread(
        target=script_runner.run_script,
        args=(script,),
        kwargs={"params": params, "options": options},
        name=f"run-script-{script_id}",
        daemon=True,
    ).start()
    return {
        "success": True,
        "script_id": script.id,
        "run_id": options.run_id,
        "source": script_runner.selected_source() if options.source is None else options.source,
        "name": script.name,
        "step_count": len(script.steps),
    }



class GotoScreenRequest(RunStartOptions):
    screen: str = "world"


@app.post("/api/games/{game_id}/goto", dependencies=LOCAL_ONLY)
def goto_screen(game_id: str, request: GotoScreenRequest) -> dict[str, object]:
    """让游戏回到某个画面。和跑脚本走同一套：记运行报告，安静模式、让出键鼠、停止都照旧。"""
    game = _game_here(game_id)
    rules = {rule.id: rule for rule in destinations(load_rules(Path(profile_registry.paths.workspace_dir), game.id))}
    rule = rules.get(request.screen.strip())
    if rule is None:
        raise HTTPException(422, f"「{game.name}」没有能去的画面 {request.screen}")
    if not _process_is_running(game_process_name(game)):
        raise HTTPException(409, f"「{game.name}」还没启动，先启动游戏。")
    _require_idle_runner()
    _require_quiet_display(request.quiet)
    script = ScriptProfile(
        id=f"__goto_{game.id}",
        game_id=game.id,
        name=f"回到「{rule.name}」",
        steps=("foreground_window", f'ensure_screen(screen="{rule.id}")'),
    )
    options = request.options(script.id)
    Thread(
        target=script_runner.run_script, args=(script, game), kwargs={"options": options}, name=f"goto-{game.id}", daemon=True
    ).start()
    return {"success": True, "run_id": options.run_id, "name": script.name}


@app.get("/api/tasks")
def tasks() -> dict[str, list[dict[str, object]]]:
    profile_registry.ensure_defaults()
    return {"tasks": [profile.json() for profile in profile_registry.tasks()]}


@app.put("/api/tasks")
def save_task(request: TaskProfileRequest) -> dict[str, object]:
    try:
        saved = next((item for item in profile_registry.tasks() if item.id == request.id.strip()), None)
        finish_at = request.finish_at if request.finish_at is not None else (saved.finish_at if saved else "")
        recover = request.recover if request.recover is not None else (saved.recover if saved else {})
        profile = profile_registry.upsert_task(
            TaskProfile(
                **{
                    **request.model_dump(),
                    "scripts": tuple(request.scripts),
                    "steps": tuple(request.steps),
                    "finish_at": finish_at,
                    "recover": recover,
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
def run_task(task_id: str, from_script: str = "", request: RunRequest | None = None) -> dict[str, object]:
    profile_registry.ensure_defaults()
    task = next((item for item in profile_registry.tasks() if item.id == task_id), None)
    if task is None:
        raise HTTPException(404, "Task profile not found")
    if from_script and from_script not in {str(item.get("script_id")) for item in task.scripts if isinstance(item, dict)}:
        raise HTTPException(422, f"任务「{task.name}」里没有脚本 {from_script}")
    params = _checked_params(task_script_ids(task, from_script), request.params if request else {})
    _require_idle_runner()
    options = (request or RunRequest()).options(task.id)
    _require_quiet_display(options.quiet)
    scripts_map = {s.id: s for s in profile_registry.scripts()}
    Thread(
        target=script_runner.run_task,
        args=(task, scripts_map),
        kwargs={"from_script": from_script, "params": params, "options": options},
        name=f"run-task-{task_id}",
        daemon=True,
    ).start()
    return {
        "success": True,
        "task_id": task.id,
        "run_id": options.run_id,
        "source": script_runner.selected_source() if options.source is None else options.source,
        "name": task.name,
        "script_count": len(task.scripts),
    }


@app.get("/api/execution/status")
def execution_status(request: Request) -> dict[str, object]:
    status = script_runner.get_status().json()
    hidden = bool(request.scope.get("hide_remote")) and view_only.is_remote(capture_manager.selected)
    limited = hidden or not _may_see(request, status["source"])
    if limited:
        # 只说跑没跑、跑到哪；认出的文字、报错、求助现场都可能是对方屏幕上的
        shown = (
            "is_running", "is_paused", "runner_type", "target_id", "target_name", "total_steps", "current_step_index", "status", "started_at",
            "elapsed_seconds", "run_id", "source",
        )  # fmt: skip
        status = {key: status[key] for key in shown}
    caller = request.scope.get("caller")
    return {
        "status": status,
        **({"limited": True} if limited else {}),
        "pending_prompts": user_prompt_broker.pending_snapshots() if caller is None or caller.local else [],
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


class AssistActRequest(BaseModel):
    run_id: str
    action: str
    note: str = ""
    mark: int = 0
    x: float | None = None
    y: float | None = None
    text: str = ""
    key: str = ""
    dx: float = 0
    dy: float = 0
    seconds: float = 0


class AssistFinishRequest(BaseModel):
    resolution: str = ""
    note: str = ""
    run_id: str = ""
    by: Literal["user", "agent"] = "user"
    choice: int = 0


@app.post("/api/execution/assist/{assist_id}/act")
def assist_act(assist_id: str, request: AssistActRequest) -> dict[str, object]:
    """求助期间做一个动作；只有运行正停在这次求助上才执行。"""
    params = request.model_dump(exclude={"run_id", "action", "note"})
    try:
        result = script_runner.assist_act(request.run_id, assist_id, request.action, note=request.note, **params)
    except AssistError as error:
        raise HTTPException(error.code, str(error)) from error
    return {**result, "assist": script_runner.get_status().assist}


@app.post("/api/execution/assist/{assist_id}/finish")
def assist_finish(assist_id: str, request: AssistFinishRequest) -> dict[str, object]:
    try:
        return script_runner.assist_finish(
            assist_id, request.resolution, note=request.note, by=request.by, run_id=request.run_id, choice=request.choice
        )
    except AssistError as error:
        raise HTTPException(error.code, str(error)) from error


@app.get("/api/execution/assist/{assist_id}/screenshot")
def assist_screenshot(assist_id: str, marked: bool = False) -> Response:
    try:
        image = script_runner.assist_screenshot(assist_id, marked=marked)
    except AssistError as error:
        raise HTTPException(error.code, str(error)) from error
    if not image:
        raise HTTPException(404, "这次求助没拍到画面")
    return Response(image, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/runs")
def list_runs(request: Request, game_id: str = "", limit: int = 50, before: float = 0.0) -> dict[str, object]:
    """运行报告列表，从新到旧；翻页时 before 传上一页的 next_before。"""
    listing = run_reports.list(game_id=game_id, limit=limit, before=before)
    return {**listing, "runs": [item for item in listing["runs"] if _may_see(request, str(item.get("source") or ""))]}


@app.get("/api/runs/stats")
def run_stats(game_id: str = "", days: float = 7) -> dict[str, object]:
    return run_reports.stats(game_id=game_id, days=days)


@app.get("/api/runs/{run_id}/outcome")
def run_outcome(run_id: str) -> dict[str, object]:
    """只有文字状态，不带画面和认出的字；没说明是谁在用、看不了那台电脑的也能查。"""
    try:
        found = script_runner.run_outcome(run_id)
    except ValueError as error:
        raise HTTPException(422, "运行编号的格式不对") from error
    if found is None:
        raise HTTPException(404, "没有这次运行的报告")
    return found


@app.get("/api/runs/{run_id}")
def run_report(run_id: str, request: Request) -> dict[str, object]:
    try:
        report = script_runner.live_report(run_id) or run_reports.get(run_id)
    except ValueError as error:
        raise HTTPException(422, "运行编号的格式不对") from error
    if report is None:
        raise HTTPException(404, "没有这次运行的报告：可能是旧版本跑的，或报告文件坏了")
    if not _may_see(request, str(report.get("source") or "")):
        raise HTTPException(403, "这次是对着别人的电脑跑的，细节只给能看那台电脑的人。")
    return report


class SnapBackRequest(BaseModel):
    enabled: bool = True


@app.post("/api/execution/snap-back")
def set_execution_snap_back(request: SnapBackRequest) -> dict[str, object]:
    """开启或关闭瞬时借用归还模式（虚拟屏测试时点完立即解除锁鼠并归还主屏焦点）。"""
    enabled = script_runner.set_snap_back(request.enabled)
    return {"snap_back": enabled, "status": script_runner.get_status().json()}


@app.post("/api/execution/virtual-display")
def set_execution_virtual_display(request: SnapBackRequest) -> dict[str, object]:
    """开启或关闭运行时自动把目标窗口移至独立虚拟屏。"""
    enabled = script_runner.set_virtual_display(request.enabled)
    return {"virtual_display": enabled, "status": script_runner.get_status().json()}


@app.post("/api/execution/escape")
def escape_execution_focus() -> dict[str, object]:
    """手动触发解除 ClipCursor 锁鼠并归位焦点到主屏工作窗口。"""
    return script_runner.escape_focus()


@app.get("/api/monitors")
def monitors() -> dict[str, object]:
    from gamesight.windowing import list_monitors

    return {"monitors": [item.json() for item in list_monitors()]}


class MoveWindowRequest(BaseModel):
    hwnd: int | None = None
    monitor_index: int | None = None
    device_name: str = ""
    hide_from_taskbar: bool = False


@app.post("/api/windows/move-to-monitor", dependencies=LOCAL_ONLY)
def move_window_to_monitor_endpoint(request: MoveWindowRequest) -> dict[str, object]:
    from gamesight.vdd import parsec_vdd_manager
    from gamesight.windowing import move_window_to_monitor

    selected = capture_manager.selected
    target_hwnd = request.hwnd or (selected.hwnd if selected else None)
    if not target_hwnd:
        raise HTTPException(422, "未指定窗口句柄且当前未绑定游戏窗口")
    _require_managed_window(int(target_hwnd))
    try:
        result = move_window_to_monitor(
            int(target_hwnd),
            monitor_index=request.monitor_index,
            device_name=request.device_name,
            hide_from_taskbar=request.hide_from_taskbar,
        )
        mon = result.get("monitor") if isinstance(result, dict) else None
        if isinstance(mon, dict) and parsec_vdd_manager.is_managed_monitor(mon):
            proc_name = selected.process_name if (selected and selected.hwnd == int(target_hwnd) and selected.process_name) else ""
            parsec_vdd_manager.register_managed_window(
                int(target_hwnd),
                process_name=proc_name,
                device_name=str(mon.get("device_name") or ""),
                adapter_name=str(mon.get("adapter_name") or ""),
            )
        return result
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except RuntimeError as error:
        raise HTTPException(409, str(error)) from error


class AddVddDisplayRequest(BaseModel):
    resolution: str = "1920x1080"
    refresh_rate: int = 60
    auto_install: bool = True


@app.get("/api/vdd/status")
def get_vdd_status() -> dict[str, object]:
    from gamesight.vdd import parsec_vdd_manager

    return parsec_vdd_manager.status()


@app.post("/api/vdd/install", dependencies=LOCAL_ONLY)
def install_vdd_driver() -> dict[str, object]:
    """一键下载并静默安装开源/官方签名的 Parsec 独立虚拟显示器驱动。"""
    from gamesight.vdd import parsec_vdd_manager

    try:
        return parsec_vdd_manager.install()
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except Exception as error:
        raise HTTPException(409, str(error)) from error


@app.post("/api/vdd/displays", dependencies=LOCAL_ONLY)
def add_vdd_display(request: AddVddDisplayRequest) -> dict[str, object]:
    from gamesight.vdd import parsec_vdd_manager

    try:
        return parsec_vdd_manager.add_display(
            request.resolution,
            refresh_rate=request.refresh_rate,
            auto_install=request.auto_install,
        )
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except RuntimeError as error:
        raise HTTPException(409, str(error)) from error


@app.delete("/api/vdd/displays/{target}", dependencies=LOCAL_ONLY)
def remove_vdd_display(target: str) -> dict[str, object]:
    from gamesight.vdd import parsec_vdd_manager

    try:
        removed = parsec_vdd_manager.remove_display(target)
        if shelter.json()["guarding"]:
            shelter.show()  # 用户自己要拔的，游戏放到主屏，不藏着
        return removed
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except RuntimeError as error:
        raise HTTPException(409, str(error)) from error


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


class QuietSettingsRequest(BaseModel):
    """没给的项保持原样。"""

    enabled: bool | None = None
    idle_seconds: float | None = None
    max_wait_seconds: float | None = None
    restore_mouse: bool | None = None


def _quiet_info() -> dict[str, object]:
    return {
        "quiet": quiet_settings.load().json(),
        "supported": script_runner._quiet_mode is not None,
        "problem": script_runner.quiet_problem(True),
    }


@app.get("/api/settings/quiet")
def get_quiet_settings() -> dict[str, object]:
    """安静模式设置；problem 不为空表示现在没有可用的虚拟屏。"""
    return _quiet_info()


@app.put("/api/settings/quiet")
def save_quiet_settings(request: QuietSettingsRequest) -> dict[str, object]:
    quiet_settings.save(replace(quiet_settings.load(), **request.model_dump(exclude_none=True)))
    return _quiet_info()



class RemoteSettingsRequest(BaseModel):
    """没给的项保持原样；token 给空字符串是清掉。"""

    enabled: bool | None = None
    base_url: str | None = Field(default=None, max_length=300)
    token: str | None = Field(default=None, max_length=1000, repr=False)
    agent_access: bool | None = None
    identify: bool | None = None

    def merged(self) -> RemoteSettings:
        return replace(remote_settings.load(), **self.model_dump(exclude_none=True))


@app.get("/api/settings/remote-source")
def get_remote_settings() -> dict[str, object]:
    """远程画面的设置；令牌只说有没有。"""
    return {"remote": remote_settings.load().json()}


@app.put("/api/settings/remote-source")
def save_remote_settings(request: RemoteSettingsRequest) -> dict[str, object]:
    settings = request.merged()
    if settings.enabled and not settings.token.strip():
        raise HTTPException(422, "启用前先填令牌")
    try:
        return {"remote": capture_manager.save_remote_settings(settings).json()}
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@app.post("/api/settings/remote-source/test")
def test_remote_settings(request: RemoteSettingsRequest) -> dict[str, object]:
    """用填着的内容试一次，不保存，也不要画面。"""
    settings = request.merged()
    try:
        return try_connection(replace(settings, base_url=check_base_url(settings.base_url), token=check_token(settings.token)))
    except ValueError as error:
        return {"ok": False, "message": str(error)}


@app.post("/api/shelter/show", dependencies=LOCAL_ONLY)
def show_sheltered_game() -> dict[str, object]:
    """把虚拟屏上（或藏着）的游戏显示到主屏。正在跑的脚本会先暂停。"""
    if not shelter.json()["guarding"]:
        raise HTTPException(409, "现在没有放在虚拟屏上的游戏。")
    shelter.show()
    return {"ok": True}


@app.post("/api/shelter/retry", dependencies=LOCAL_ONLY)
def retry_virtual_display() -> dict[str, object]:
    """虚拟屏重建次数用完后，用户要求再试。"""
    _parsec_vdd_manager.try_again()
    return {"ok": True}


@app.post("/api/vdd/restart-driver", dependencies=LOCAL_ONLY)
def restart_vdd_driver() -> dict[str, object]:
    """用户点的「重启虚拟屏驱动」。只重启 Parsec 这一个虚拟显示设备；没有管理员权限时弹一次系统确认。"""
    from gamesight.vdd_device import find_devices, restart_device

    devices = find_devices()
    if len(devices) != 1:
        raise HTTPException(409, "没找到 Parsec 虚拟显示设备。" if not devices else "有不止一个 Parsec 虚拟显示设备，分不清该重启哪个。")
    if not devices[0].problem:
        raise HTTPException(409, "虚拟屏驱动现在是正常的，不用重启。")
    try:
        restart_device(devices[0], ask=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise HTTPException(500, str(error)) from error
    _parsec_vdd_manager.try_again()
    log_service.info("CAPTURE", "🖥️ 按你的要求重启了虚拟屏驱动。")
    return {"ok": True}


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
    if is_network_path(raw_path):
        raise HTTPException(422, "不支持网络路径")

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
        raise HTTPException(409, "截不到游戏画面，请先打开游戏并绑定窗口")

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





class StealthBarSettingsRequest(BaseModel):
    mode: str = "auto"
    position: str = "top_right"
    opacity: int = 88


class StealthActivityRequest(BaseModel):
    source: str = "mcp"
    ttl_seconds: float = 5.0


@app.get("/api/settings/stealth-bar")
def get_stealth_bar_settings() -> dict[str, object]:
    snap = stealth_status_bar.collect_now()
    return {"settings": stealth_status_bar.config.json(), "snapshot": snap.json()}


@app.put("/api/settings/stealth-bar")
def save_stealth_bar_settings(request: StealthBarSettingsRequest) -> dict[str, object]:
    saved = stealth_status_bar.configure(
        StealthBarConfig(mode=request.mode, position=request.position, opacity=request.opacity)
    )
    snap = stealth_status_bar.collect_now()
    return {"settings": saved.json(), "snapshot": snap.json()}


@app.get("/api/stealth-bar/status")
def stealth_bar_status() -> dict[str, object]:
    snap = stealth_status_bar.collect_now()
    return {"config": stealth_status_bar.config.json(), "snapshot": snap.json()}


@app.post("/api/stealth-bar/activity")
def report_stealth_bar_activity(request: StealthActivityRequest) -> dict[str, object]:
    stealth_status_bar.mark_agent_activity(request.source, ttl_seconds=request.ttl_seconds)
    snap = stealth_status_bar.collect_now()
    return {"ok": True, "snapshot": snap.json()}


class StaminaTargetOptionRequest(BaseModel):
    id: str
    label: str
    category: str = ""
    entry_text: str = ""
    entry_nth: int = 1
    cost_per_unit: int = 10
    max_batch: int = 24
    script_id: str = ""
    region_hint: str = ""
    description: str = ""
    select: bool = True


class StaminaConfigUpdateRequest(BaseModel):
    stamina_name: str | None = None
    max_stamina: int | None = None
    recovery_minutes_per_point: float | None = None
    selected_target_id: str | None = None
    reserve_stamina: int | None = None
    ocr_region: str | None = None
    overflow_name: str | None = None
    overflow_max: int | None = Field(default=None, ge=0)
    overflow_minutes_per_point: float | None = Field(default=None, gt=0)
    overflow_ocr_region: str | None = None
    schedule_enabled: bool | None = None
    schedule_mode: str | None = None
    trigger_stamina: int | None = None
    daily_time: str | None = None
    task_id: str | None = None
    quiet_hours: str | None = None
    use_virtual_display: bool | None = None
    target_options: list[dict[str, Any]] | None = None


class StaminaCalibrateRequest(BaseModel):
    current_stamina: int | None = None
    max_stamina: int | None = None
    next_point_in_seconds: float | None = None
    from_capture: bool = False


class StaminaRunNowRequest(RunStartOptions):
    target_id: str = ""
    dry_run: bool = False
    reserve_stamina: int | None = Field(default=None, ge=0)  # 只对这一次有效，不改保存的设置


@app.get("/api/stamina/status")
def get_all_stamina_status() -> dict[str, object]:
    profile_registry.ensure_defaults()
    game_ids = [g.id for g in profile_registry.games()]
    return {
        "games": [stamina_manager.telemetry(gid) for gid in game_ids],
        "scheduler_running": bool(stamina_scheduler._thread and stamina_scheduler._thread.is_alive()),
    }


@app.get("/api/games/{game_id}/stamina")
def get_game_stamina(game_id: str) -> dict[str, object]:
    return {"stamina": stamina_manager.telemetry(game_id)}


@app.put("/api/games/{game_id}/stamina")
def update_game_stamina(game_id: str, request: StaminaConfigUpdateRequest) -> dict[str, object]:
    cur = stamina_manager.get(game_id).json()
    updates = request.model_dump(exclude_none=True)
    cur.update(updates)
    try:
        saved = stamina_manager.upsert(GameStaminaConfig.from_dict(cur, game_id=game_id))
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return {"stamina": stamina_manager.telemetry(saved.game_id)}


@app.post("/api/games/{game_id}/stamina/target-options")
def add_game_stamina_target(game_id: str, request: StaminaTargetOptionRequest) -> dict[str, object]:
    option = StaminaTargetOption.from_dict(request.model_dump(exclude={"select"}))
    stamina_manager.add_target_option(game_id, option)
    if request.select:
        stamina_manager.select_target(game_id, option.id)
    return {"stamina": stamina_manager.telemetry(game_id)}


@app.post("/api/games/{game_id}/stamina/calibrate")
def calibrate_game_stamina(game_id: str, request: StaminaCalibrateRequest) -> dict[str, object]:
    cfg = stamina_manager.get(game_id)
    predicted_before = cfg.estimate_stamina() if cfg.last_calibrated_at > 0 else None
    if request.current_stamina is not None and not request.from_capture:
        updated = stamina_manager.calibrate(
            game_id,
            request.current_stamina,
            max_stamina=request.max_stamina,
            next_point_in_seconds=request.next_point_in_seconds,
        )
        return {
            "ok": True,
            "source": "manual",
            "alignment": {
                "predicted_before": predicted_before,
                "observed": updated.last_known_stamina,
                "error": updated.last_prediction_error,
                "phase_locked": updated.phase_locked,
                "avg_abs_error": updated.avg_abs_error,
            },
            "stamina": stamina_manager.telemetry(game_id),
        }

    game = next((g for g in profile_registry.games() if g.id == game_id), None)
    if view_only.active() != remote_only(game):
        if remote_only(game):
            raise HTTPException(409, f"「{game.name}」在远程电脑上，先连上它的画面再读。")
        raise HTTPException(409, "现在看的是远程画面，读到的体力不是这台电脑上的游戏的，没有校准。")
    frame, _ = capture_manager.latest_frame_with_source()
    if frame is None:
        raise HTTPException(409, "当前没有活跃捕获画面，无法执行 OCR 校准，请先手动输入或开启游戏捕获。")
    details = read_stamina_details_from_frame(
        frame,
        region=cfg.ocr_region,
        expected_max=cfg.max_stamina,
        recovery_seconds=cfg.recovery_seconds_per_point,
        lang=str(getattr(game, "ocr_lang", "") or ""),
    )
    if details is None:
        raise HTTPException(422, f"未能在区域 [{cfg.ocr_region or '全屏'}] 识别出体力数值（格式如 180/{cfg.max_stamina}），请检查是否处于含体力栏界面或改用手动校准。")
    cur, cap, next_sec = details
    updated = stamina_manager.calibrate(
        game_id,
        cur,
        max_stamina=cap,
        next_point_in_seconds=next_sec,
        overflow=read_overflow_from_frame(frame, cfg, lang=str(getattr(game, "ocr_lang", "") or "")),
    )
    return {
        "ok": True,
        "source": "ocr",
        "recognized": {"current": cur, "max": cap, "next_point_in_seconds": next_sec},
        "alignment": {
            "predicted_before": predicted_before,
            "observed": cur,
            "error": updated.last_prediction_error,
            "phase_locked": updated.phase_locked,
            "avg_abs_error": updated.avg_abs_error,
        },
        "stamina": stamina_manager.telemetry(game_id),
    }


@app.post("/api/games/{game_id}/stamina/run-now")
def run_game_stamina_now(game_id: str, request: StaminaRunNowRequest | None = None) -> dict[str, object]:
    req = request or StaminaRunNowRequest()
    if not remote_only(next((g for g in profile_registry.games() if g.id == game_id), None)):
        _require_local()
    current = script_runner.get_status()
    if current.is_running:
        raise HTTPException(
            409,
            f"「{current.target_name}」正在执行（第 {current.current_step_index}/{current.total_steps} 步），"
            "没有重复启动。等它跑完再看结果，不用再触发一次。",
        )
    cfg = stamina_manager.get(game_id)
    if req.target_id and all(option.id != req.target_id for option in cfg.target_options):
        raise HTTPException(422, f"没有体力去向 {req.target_id}，可选：{'、'.join(o.id for o in cfg.target_options)}")
    task = _stamina_task(cfg, req.target_id, req.dry_run)
    options = req.options(task.id if task is not None else f"__stamina_auto_{game_id}")
    ok, summary = _trigger_stamina_execution(
        cfg, target_id=req.target_id, dry_run=req.dry_run, reserve=req.reserve_stamina, options=options
    )
    stamina_manager.record_run_result(game_id, status="triggered" if ok else "failed", summary=summary)
    run = (
        {"kind": "task", "target_id": task.id, "target_name": task.name, "steps": [s.name for s in _task_scripts(task)]}
        if task is not None
        else {"kind": "script", "target_id": f"__stamina_auto_{game_id}", "target_name": "智能清体力", "steps": []}
    )
    run["run_id"] = options.run_id
    return {"ok": ok, "summary": summary, "run": run, "stamina": stamina_manager.telemetry(game_id)}


def _task_scripts(task: TaskProfile) -> list[ScriptProfile]:
    by_id = {s.id: s for s in profile_registry.scripts()}
    ids = [str(item.get("script_id")) for item in task.scripts if isinstance(item, dict) and item.get("enabled", True)]
    return [by_id[i] for i in ids if i in by_id]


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
def capture_sources(request: Request) -> dict[str, object]:
    if (caller := request.scope.get("caller")) is not None:
        found = [*(capture_manager.sources() if caller.local else ()), *capture_manager.remote_sources()]
        listed = [source.json() for source in found if caller.may_watch(source.id if is_remote_source(source.id) else "")]
        return {
            "sources": [
                {**item, "may_operate": caller.may_operate(item["id"])} if is_remote_source(item["id"]) else item for item in listed
            ],
            "caller": caller.problem or caller.name,
            "in_use_by": device_desk.user(),
        }
    if request.scope.get("hide_remote"):
        return {"sources": [source.json() for source in capture_manager.sources()]}
    sources = [source.json() for source in capture_manager.all_sources()]
    return {"sources": sources, "remote": capture_manager.remote_info()}

@app.get("/api/capture/status")
def capture_status(request: Request) -> dict[str, object]:
    selected = capture_manager.selected
    if selected is not None and selected.hwnd is not None and sys.platform == "win32":
        if not ctypes.windll.user32.IsWindow(int(selected.hwnd)):
            capture_manager.clear()
            selected = None
    if request.scope.get("hide_remote") and view_only.is_remote(selected):
        return {"selected": None, "remote_hidden": True, "note": AGENT_REFUSED, "fps": capture_manager.fps, "gpu_accelerated": True}
    if (caller := request.scope.get("caller")) is not None:
        user = device_desk.user()
        if not caller.may_watch(selected.id if view_only.is_remote(selected) else ""):
            note = f"{user}正在用 GameSight，等用完再来。" if user else "现在没有选着你能看的画面。"
            return {"selected": None, "note": caller.problem or note, "in_use_by": user, "fps": capture_manager.fps, "gpu_accelerated": True}
    described = capture_manager.selected_json() if selected else None
    return {"selected": described, "fps": capture_manager.fps, "gpu_accelerated": True}


@app.put("/api/capture/settings")
def save_capture_settings(request: CaptureSettingsRequest) -> dict[str, object]:
    return {"fps": capture_manager.configure(request.fps), "gpu_accelerated": True}


def _require_source_free(target_id: str = "") -> None:
    """有脚本或宏在跑时，不能在本机和远程画面之间换：后面的步骤会对着另一台电脑的画面操作。"""
    if not view_only.active() and not target_id.startswith("remote:"):
        return
    if script_runner.get_status().is_running or macro_runtime.status().state == "playing":
        raise HTTPException(409, "有脚本或宏在跑，等它结束或先停止，再换远程画面来源。")


def _require_managed(process_name: str) -> None:
    try:
        programs.require_process(process_name)
    except NotManagedError as error:
        raise HTTPException(403, str(error)) from error


def _require_managed_window(hwnd: int) -> None:
    if not programs.owns_hwnd(hwnd):
        raise HTTPException(403, "这个窗口不是已添加的游戏，请先在游戏设置里添加")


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
    if process_name:
        _require_managed(process_name)
    elif programs.window_owner(None, window_title) is None:
        raise HTTPException(403, f"「{window_title}」不是已添加的游戏")
    _require_source_free()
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
        script_runner._focus_game(source.hwnd)
        try:
            overlay.attach_to_window(source.hwnd)
        except Exception as error:
            log_service.debug("HUD", f"自动附着 HUD 略过: {error}")
    result: dict[str, object] = {"selected": source.json(), "capture_bound": True}
    if held:
        result["window_size_lock"] = held
    return result

@app.post("/api/capture/source/{source_id:path}")
def select_capture_source(source_id: str, request: CaptureSelectRequest | None = None) -> dict[str, object]:
    """选来源。远程的会向对方要画面；停了以后要再看，也是重新选一次。"""
    view = request.view.clean() if request and request.view else None
    _require_source_free(source_id)
    try:
        given = {"ticket": who.caller.ticket} if (who := acting.get()) is not None and is_remote_source(source_id) else {}
        capture_manager.select(source_id, view, **given) if view else capture_manager.select(source_id, **given)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    except KeyError as error:
        raise HTTPException(404, "这个画面来源已经不在了，重新扫描一下") from error
    if view_only.active():
        try:
            overlay.detach()  # HUD 不留在本机窗口上
        except Exception as error:
            log_service.debug("HUD", f"分离 HUD 略过: {error}")
    return {"selected": capture_manager.selected_json()}


def _game_of_program(app_name: str) -> GameProfile | None:
    """这个程序是不是在这里添加过的游戏。"""
    key = program_key(app_name)
    return next((item for item in profile_registry.games() if key and key == program_key(game_process_name(item))), None)


class RemoteGameRequest(BaseModel):
    """把对方电脑上的一个窗口登记成游戏；编号来自 /api/capture/remote/windows。"""

    window: str = Field(min_length=1, max_length=40)
    name: str = Field(default="", max_length=60)
    source_id: str = Field(default="", max_length=200)


@app.post("/api/capture/remote/games")
def add_remote_game(request: RemoteGameRequest) -> dict[str, object]:
    """对方电脑上开着、这里还没有的游戏，登记下来好给它写脚本。

    进程名取自那个真开着的窗口，不由调用方写；登记的只能在远程跑，操作前对方照样要亲手同意。"""
    who = acting.get()
    chosen = getattr(capture_manager.selected, "id", "")
    if any(item and item != chosen for item in (request.source_id, who.source if who is not None else "")):
        raise HTTPException(409, "现在选着的不是这台电脑，先选它再登记。")
    window = next((item for item in remote_windows()["windows"] if item.get("id") == request.window), None)
    if window is None:
        raise HTTPException(409, "对方那边没有这个窗口了，刷新一下再选")
    app_name = str(window.get("app") or "").strip()
    if not program_key(app_name):
        raise HTTPException(409, "读不到这个窗口是哪个程序，登记不了")
    if (known := _game_of_program(app_name)) is not None:
        return {"game": known.json(), "added": False}
    name = " ".join((request.name or str(window.get("title") or "")).split())[:60]
    try:
        game = profile_registry.upsert_game(GameProfile(
            "", name or app_name, process_name=app_name, remote_only=True, added_by=who.caller.who if who is not None else ""))
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    log_service.info("CONFIG", f"登记了远程电脑上的游戏「{game.name}」（{game.process_name}），只在远程跑")
    return {"game": game.json(), "added": True}


class RemoteControlRequest(BaseModel):
    """要操作对方的哪个窗口；编号来自 /api/capture/remote/windows。"""

    window: str = Field(min_length=1, max_length=40)
    game_id: str = Field(default="", max_length=100)  # 说好操作哪个游戏；窗口不是它就不申请
    source_id: str = Field(default="", max_length=200)  # 说好是哪台电脑；现在选着的不是它就不申请


@app.post("/api/capture/remote/control")
def operate_remote_window(request: RemoteControlRequest) -> dict[str, object]:
    """申请操作对方的一个游戏窗口。对方每次都要亲手同意；只能是在这里添加过的游戏。"""
    who = acting.get()
    chosen = getattr(capture_manager.selected, "id", "")
    if any(item and item != chosen for item in (request.source_id, who.source if who is not None else "")):
        raise HTTPException(409, "现在选着的不是这台电脑，先选它再申请。")
    _require_source_free()
    now = capture_manager.remote_control
    if now.get("state") and now.get("window") == request.window and request.game_id in ("", now.get("game_id")):
        return {"selected": capture_manager.selected_json()}  # 已经在等，或者已经能操作，不再问对方
    if now.get("state"):
        raise HTTPException(409, "已经在操作或申请操作另一个窗口，先停止再换。")
    window = next((item for item in remote_windows()["windows"] if item.get("id") == request.window), None)
    if window is None:
        raise HTTPException(409, "对方那边没有这个窗口了，刷新一下再选")
    app_name = str(window.get("app") or "")
    game = _game_of_program(app_name)
    if game is None:
        raise HTTPException(409, f"「{app_name or window.get('title') or '这个窗口'}」不是在这里添加的游戏，不能操作。先在「游戏」页添加它。")
    if request.game_id and request.game_id != game.id:
        raise HTTPException(409, f"这个窗口是「{game.name}」（{game.id}），不是 {request.game_id}。")
    title = f"GameSight 自动操作「{game.name}」"[:80]
    pinned = {"source_id": who.source, "ticket": who.caller.ticket} if who is not None else {}
    try:
        capture_manager.operate_remote(request.window, title, game.id, **pinned)
    except (FeedError, RuntimeError) as error:
        raise HTTPException(409, str(error)) from error
    return {"selected": capture_manager.selected_json()}


@app.post("/api/capture/remote/control/stop")
def stop_operating_remote_window() -> dict[str, object]:
    """停止操作。脚本还在跑就先停脚本；这一场也结束，还想看再重新要画面。"""
    if capture_manager.remote_control.get("state"):
        if script_runner.get_status().is_running:
            script_runner.stop()
        capture_manager.stop_operating_remote()
    return {"selected": capture_manager.selected_json()}


@app.get("/api/capture/remote/windows")
def remote_windows() -> dict[str, object]:
    """正在看的那台电脑有哪些屏幕和窗口能选。"""
    source = capture_manager.selected
    if not view_only.is_remote(source):
        raise HTTPException(409, "先选一个远程来源")
    client = FeedClient(remote_settings.load())
    try:
        found = client.windows(source.id.removeprefix("remote:"))
        for item in found["windows"]:
            game = _game_of_program(str(item.get("app") or ""))
            item["game_id"] = game.id if game is not None else ""  # 空的就是不能操作
        return found
    except FeedError as error:
        raise HTTPException(409 if error.status else 502, str(error)) from error
    finally:
        client.close()


@app.post("/api/capture/stop")
def stop_capture() -> dict[str, bool]:
    """Release the selected capture source without changing the HUD state."""

    _require_source_free()
    capture_manager.clear()
    return {"stopped": True}

@app.get("/api/capture/preview")
def capture_preview(width: int = 640) -> Response:
    source = capture_manager.selected
    if source is None: raise HTTPException(409, "Select a capture source first")
    if source.hwnd is not None or view_only.is_remote(source):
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
    jpeg = _encode_preview_jpeg(frame, max(160, min(1920, width)), 70 if width <= 640 else 80)
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/capture/frame")
def capture_frame() -> Response:
    """Return full-resolution uncompressed frame from active capture source."""
    import cv2
    source = capture_manager.selected
    if source is None:
        raise HTTPException(409, "Select a capture source first")
    if source.hwnd is not None or view_only.is_remote(source):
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


def _window_exists(hwnd: int) -> bool:
    return bool(ctypes.windll.user32.IsWindow(hwnd))


@app.get("/api/live/{hwnd}/frame")
def live_frame(hwnd: int, width: int = 1280) -> Response:
    """Latest frame of a game window, without changing the source that scripts use."""
    if not _window_exists(hwnd):
        raise HTTPException(404, "Window is gone")
    selected = capture_manager.selected
    if selected is None or selected.hwnd != hwnd:
        _require_managed_window(hwnd)
    try:
        if selected is not None and selected.hwnd == hwnd:
            frame = capture_manager.grab(timeout=2.0)
        else:
            frame = live_viewer.grab(hwnd, timeout=2.0)
    except (TimeoutError, RuntimeError) as error:
        raise HTTPException(503, str(error)) from error
    jpeg = _encode_preview_jpeg(frame, max(160, min(1920, width)), 80)
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


def _encode_preview_jpeg(frame: np.ndarray, max_width: int = 640, quality: int = 70) -> bytes:
    """Resize and encode a BGR frame without an intermediate RGB copy."""

    import cv2

    height, width = frame.shape[:2]
    scale = min(max_width / width, max_width * 9 / 16 / height, 1.0)
    if scale < 1.0:
        frame = cv2.resize(
            frame,
            (max(1, round(width * scale)), max(1, round(height * scale))),
            interpolation=cv2.INTER_AREA,
        )
    success, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not success:
        raise HTTPException(500, "Unable to encode capture preview")
    return encoded.tobytes()


@app.post("/api/overlay/attach/{source_id:path}")
def attach_overlay(source_id: str) -> dict[str, object]:
    """Attach the click-through HUD to a selected game window."""

    if source_id.startswith("remote:"):
        raise HTTPException(409, str(view_only.ViewOnlyError("附着 HUD")))
    _require_source_free(source_id)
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


class AgentPromptCreateRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=2000)
    title: str = "Agent 需要您的确认"
    options: list[str] = Field(default_factory=list)
    multi_select: bool = False
    allow_custom: bool = True
    default_option: str = ""
    game_id: str = ""
    context: str = ""
    timeout_seconds: float = 300.0
    wait_seconds: float = 0.0


class AgentPromptRespondRequest(BaseModel):
    selected_options: list[str] = Field(default_factory=list)
    answer_text: str = ""


class AgentPromptCancelRequest(BaseModel):
    reason: str = "用户或 Agent 取消了本次询问"


@app.get("/api/agent/prompts")
def list_agent_prompts(status: str = "") -> dict[str, object]:
    return {"prompts": user_prompt_broker.list_prompts(status=status)}


@app.post("/api/agent/prompts")
def create_agent_prompt(request: AgentPromptCreateRequest) -> dict[str, object]:
    try:
        prompt = user_prompt_broker.create_prompt(
            question=request.question,
            title=request.title,
            options=request.options,
            multi_select=request.multi_select,
            allow_custom=request.allow_custom,
            default_option=request.default_option,
            game_id=request.game_id,
            context=request.context,
            timeout_seconds=request.timeout_seconds,
        )
        wait = max(0.0, min(float(request.wait_seconds or 0.0), 40.0))
        if wait > 0:
            prompt = user_prompt_broker.get_prompt(str(prompt["prompt_id"]), wait_seconds=wait)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return {"prompt": prompt}


@app.get("/api/agent/prompts/{prompt_id}")
def get_agent_prompt(prompt_id: str, wait_seconds: float = 0.0) -> dict[str, object]:
    target = "" if prompt_id.strip().lower() == "latest" else prompt_id
    try:
        prompt = user_prompt_broker.get_prompt(target, wait_seconds=wait_seconds)
    except KeyError as error:
        raise HTTPException(404, str(error)) from error
    return {"prompt": prompt}


@app.post("/api/agent/prompts/{prompt_id}/respond")
def respond_agent_prompt(prompt_id: str, request: AgentPromptRespondRequest) -> dict[str, object]:
    try:
        prompt = user_prompt_broker.respond(
            prompt_id,
            selected_options=request.selected_options,
            answer_text=request.answer_text,
        )
    except KeyError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except RuntimeError as error:
        raise HTTPException(409, str(error)) from error
    return {"prompt": prompt}


@app.post("/api/agent/prompts/{prompt_id}/cancel")
def cancel_agent_prompt(prompt_id: str, request: AgentPromptCancelRequest | None = None) -> dict[str, object]:
    target = "" if prompt_id.strip().lower() == "latest" else prompt_id
    reason = request.reason if request else "用户或 Agent 取消了本次询问"
    try:
        prompt = user_prompt_broker.cancel(target, reason=reason)
    except KeyError as error:
        raise HTTPException(404, str(error)) from error
    return {"prompt": prompt}


class ApplyUpdatesRequest(BaseModel):
    pull_git: bool = False
    rebuild_frontend: bool = True
    restart_after: bool = False
    force_restart: bool = False


class RestartServiceRequest(BaseModel):
    force: bool = False


@app.get("/api/system/info")
def system_info() -> dict[str, object]:
    """返回轻量级运行实例标识信息。"""
    return system_ops.get_system_info()


@app.get("/api/system/updates")
def get_system_updates(fetch: bool = False) -> dict[str, object]:
    """检查本地源码、前端构建产物及 Git 更新状态。"""
    return system_ops.check_for_updates(fetch_remote=fetch)


@app.post("/api/system/updates/check")
def check_system_updates() -> dict[str, object]:
    """主动拉取 Git 远程元数据并检查前后端更新状态。"""
    return system_ops.check_for_updates(fetch_remote=True)


@app.post("/api/system/updates/apply")
def apply_system_updates(request: ApplyUpdatesRequest) -> dict[str, object]:
    """应用更新（可选 git pull 与前端重编译），并按需触发重启。"""
    try:
        result = system_ops.apply_updates(
            pull_git=request.pull_git,
            rebuild_frontend=request.rebuild_frontend,
        )
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except RuntimeError as error:
        raise HTTPException(500, str(error)) from error

    if request.restart_after:
        if script_runner.get_status().is_running and not request.force_restart:
            result["restart"] = {
                "restarting": False,
                "blocked": True,
                "reason": "当前有脚本或任务正在执行，更新已应用，请停止脚本后手动重启服务。",
            }
        else:
            try:
                result["restart"] = system_ops.schedule_service_restart()
            except RuntimeError as error:
                raise HTTPException(500, str(error)) from error
    return result


@app.post("/api/system/restart")
def restart_service(request: RestartServiceRequest | None = None) -> dict[str, object]:
    """优雅关闭当前服务实例并自动重新拉起。"""
    force = bool(request.force) if request else False
    if script_runner.get_status().is_running and not force:
        raise HTTPException(409, "当前有脚本或任务正在运行，请先停止或确认强制重启")
    try:
        return system_ops.schedule_service_restart()
    except RuntimeError as error:
        raise HTTPException(500, str(error)) from error


_RESTART_GAP_SECONDS = 60.0  # 刚起来的不再重启，免得被反复叫停


def _why_not_restart() -> str:
    """现在重启会打断什么；空的就是能重启。"""
    status = script_runner.get_status()
    if status.is_running or script_runner.running_source() is not None:
        return "有脚本或任务在跑"
    if macro_runtime.status().state != "idle":
        return "正在录制或回放操作"
    operating = capture_manager.remote_control.get("state")
    # 同意过、但好几分钟没人动的不算在用，不然操作权一直挂着，就永远重启不了
    if operating == "asking" or device_desk.held_for_someone() or (operating and device_desk.user()):
        return "有人在用远程电脑"
    if user_prompt_broker.pending_snapshots():
        return "有问题在等用户回答"
    if time.time() - system_ops.SERVER_STARTED_AT < _RESTART_GAP_SECONDS:
        return "刚启动不到一分钟"
    return ""


@app.post("/api/system/restart-when-idle", status_code=202)
def restart_when_idle() -> dict[str, object]:
    """给这台电脑上更新代码的程序用：只重启，不能强制，也不收参数。别的网页和容器在 access.py 就拦下了。"""
    if why := _why_not_restart():
        raise HTTPException(409, f"现在不能重启：{why}。")
    try:
        return system_ops.schedule_service_restart()
    except RuntimeError as error:
        raise HTTPException(500, str(error)) from error


def _open_browser_when_ready(url: str = "http://127.0.0.1:8787", *, timeout_seconds: float = 30.0) -> None:
    """后台等待本地服务健康检查就绪后再打开浏览器，避免一启动就弹出无法访问页面。

    打开的地址带一次性的码，用户不用输口令。口令刚生成时（第一次用、刚从旧版更新上来），由启动器重启的也打开一次。
    """
    import os
    import time
    from urllib.request import ProxyHandler, Request, build_opener
    import webbrowser

    asked = os.environ.get("GAMESIGHT_OPEN_BROWSER", "").strip().lower()
    if asked not in {"1", "true", "yes"} and not (asked and web_key.fresh):
        return

    health_url = f"{url.rstrip('/')}/api/health"

    def _wait_and_open() -> None:
        opener = build_opener(ProxyHandler({}))
        deadline = time.monotonic() + max(1.0, float(timeout_seconds))
        while time.monotonic() < deadline:
            try:
                with opener.open(Request(health_url, headers={"Connection": "close"}), timeout=1.0) as resp:
                    if getattr(resp, "status", 0) == 200:
                        webbrowser.open(f"{url.rstrip('/')}/api/enter?key={web_key.once()}")
                        return
            except Exception:
                pass
            time.sleep(0.15)

    Thread(target=_wait_and_open, name="gamesight-open-browser", daemon=True).start()


def _show_entry(url: str = "http://127.0.0.1:8787") -> None:
    """在启动窗口里写上带口令的链接。输出被转存到文件时不写，免得口令进日志。"""
    key = web_key.key
    if sys.stdout is not None and sys.stdout.isatty():
        print(f"换别的浏览器打开时，第一次用这个链接（带口令，别发给别人）：\n  {url}/api/enter?key={key}\n", flush=True)


def run() -> None:
    """Launch the console on localhost only."""

    _patch_windows_proactor()
    enable_per_monitor_dpi_awareness()
    from gamesight import enable_windows_ansi_support
    from gamesight.web.console import keep_running_while_selecting

    enable_windows_ansi_support()
    keep_running_while_selecting()
    _show_entry()
    _open_browser_when_ready()

    config = uvicorn.Config(
        "gamesight.web.app:app",
        host="127.0.0.1",
        port=8787,
        reload=False,
        access_log=False,
        proxy_headers=False,  # 来源地址用来判断是不是本机，不能由请求头改写
        log_level="debug",
        use_colors=True,
        timeout_graceful_shutdown=2,
        timeout_keep_alive=2,
    )
    server = uvicorn.Server(config)
    system_ops.register_uvicorn_server(server)
    server.run()
    if system_ops.is_restart_requested():
        sys.exit(system_ops.RESTART_EXIT_CODE)


if __name__ == "__main__":
    run()
