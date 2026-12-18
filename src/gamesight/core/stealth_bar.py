"""主屏极简防窥状态提示条（Stealth Status Bar）：无文字、纯几何图标、鼠标穿透。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import ctypes
from ctypes import wintypes
import math
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable

from PIL import Image, ImageDraw

from gamesight.storage import AppPaths, app_paths, read_json, write_json

CAPSULE_WIDTH = 98
CAPSULE_HEIGHT = 24
_SUPERSAMPLE = 4


@dataclass(frozen=True, slots=True)
class StealthBarConfig:
    """主屏提示条显示配置。"""

    # "auto"（有虚拟屏时自动显示） | "always"（常驻主屏） | "off"（关闭）
    mode: str = "auto"
    # "top_right" | "top_center" | "bottom_right"
    position: str = "top_right"
    # 不透明度百分比 40..100
    opacity: int = 88

    def normalized(self) -> "StealthBarConfig":
        clean_mode = (self.mode or "auto").strip().lower()
        if clean_mode not in {"auto", "always", "off"}:
            clean_mode = "auto"
        clean_pos = (self.position or "top_right").strip().lower()
        if clean_pos not in {"top_right", "top_center", "bottom_right"}:
            clean_pos = "top_right"
        alpha_pct = max(40, min(100, int(self.opacity)))
        return StealthBarConfig(mode=clean_mode, position=clean_pos, opacity=alpha_pct)

    def json(self) -> dict[str, Any]:
        return asdict(self)


class StealthBarRegistry:
    """持久化主屏提示条配置（config/local/stealth_bar.json）。"""

    def __init__(self, path: Path | None = None, *, paths: AppPaths | None = None) -> None:
        self.path = path or (paths or app_paths).config_dir / "stealth_bar.json"

    def load(self) -> StealthBarConfig:
        raw = read_json(self.path, {})
        if not isinstance(raw, dict):
            return StealthBarConfig()
        return StealthBarConfig(
            mode=str(raw.get("mode", "auto")),
            position=str(raw.get("position", "top_right")),
            opacity=int(raw.get("opacity", 88)),
        ).normalized()

    def save(self, config: StealthBarConfig) -> StealthBarConfig:
        normalized = config.normalized()
        write_json(self.path, normalized.json())
        return normalized


@dataclass(frozen=True, slots=True)
class StealthSnapshot:
    """某一瞬间的提示条纯状态快照。"""

    visible: bool
    vdd_active: bool
    virtual_display_enabled: bool
    input_controllable: bool
    # "free" | "borrowing" | "locked"
    input_status: str
    # "working" | "paused" | "waiting_user" | "idle"
    agent_state: str
    reason: str = ""

    def json(self) -> dict[str, Any]:
        return asdict(self)


def compute_stealth_snapshot(
    *,
    config: StealthBarConfig,
    vdd_active: bool,
    virtual_display_enabled: bool,
    script_running: bool,
    script_paused: bool,
    snap_back: bool,
    input_borrowing: bool,
    cursor_clipped: bool,
    foreground_on_managed: bool,
    waiting_user_prompt: bool,
    agent_heartbeat_active: bool,
) -> StealthSnapshot:
    """纯函数：聚合虚拟屏、键鼠控制权和 Agent/脚本工作态，决定图标表现与是否显示。"""
    if config.mode == "off":
        visible = False
    elif config.mode == "always":
        visible = True
    else:
        visible = bool(vdd_active or (virtual_display_enabled and (script_running or agent_heartbeat_active or waiting_user_prompt)))

    if cursor_clipped or foreground_on_managed:
        input_status = "locked"
        input_controllable = False
        reason = "cursor_clipped" if cursor_clipped else "foreground_on_game"
    elif input_borrowing or (script_running and not snap_back and vdd_active):
        input_status = "borrowing"
        input_controllable = False
        reason = "script_borrowing_input"
    else:
        input_status = "free"
        input_controllable = True
        reason = "ready"

    if waiting_user_prompt:
        agent_state = "waiting_user"
    elif script_paused:
        agent_state = "paused"
    elif script_running or agent_heartbeat_active:
        agent_state = "working"
    else:
        agent_state = "idle"

    return StealthSnapshot(
        visible=visible,
        vdd_active=vdd_active,
        virtual_display_enabled=virtual_display_enabled,
        input_controllable=input_controllable,
        input_status=input_status,
        agent_state=agent_state,
        reason=reason,
    )


def compute_primary_anchor(
    primary_bounds: tuple[int, int, int, int],
    *,
    position: str,
    width: int = CAPSULE_WIDTH,
    height: int = CAPSULE_HEIGHT,
) -> tuple[int, int]:
    """根据主屏幕像素矩形 (x, y, w, h) 计算提示条停靠坐标。"""
    px, py, pw, ph = primary_bounds
    if position == "top_center":
        return px + (pw - width) // 2, py + 8
    if position == "bottom_right":
        return px + pw - width - 18, py + ph - height - 56
    # 默认 top_right：避开绝大多数应用关闭按钮(右上最边缘)，落于顶部偏右空白安全区
    return px + pw - width - 156, py + 8


def render_stealth_capsule_rgba(
    snapshot: StealthSnapshot,
    *,
    opacity_pct: int = 88,
    phase: int = 0,
    width: int = CAPSULE_WIDTH,
    height: int = CAPSULE_HEIGHT,
) -> Image.Image:
    """绘制 4x 超采样零文字纯几何图标胶囊（返回 RGBA Image，供 Win32 分层窗口使用）。"""
    scale = _SUPERSAMPLE
    cw, ch = width * scale, height * scale
    img = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    bg_alpha = max(80, min(245, int(round(225 * (opacity_pct / 100.0)))))
    border_alpha = max(40, min(140, int(round(90 * (opacity_pct / 100.0)))))
    radius = ch // 2

    # 深灰暗调圆角胶囊底座 + 极细微光描边
    draw.rounded_rectangle((1, 1, cw - 2, ch - 2), radius=radius, fill=(18, 22, 32, bg_alpha), outline=(226, 232, 240, border_alpha), width=scale)

    # 3 个槽位中心 x 坐标（均匀 3 等分）：绝无任何文字、字母或品牌标识
    cx1, cx2, cx3 = int(cw * 0.21), int(cw * 0.50), int(cw * 0.79)
    cy = ch // 2

    # 1) 左槽：极简小显示器几何图标（表示虚拟屏激活/待机）
    vdd_color = (56, 189, 248, 250) if snapshot.vdd_active else (100, 116, 139, 175)
    mw, mh = 11 * scale, 7 * scale
    draw.rounded_rectangle(
        (cx1 - mw // 2, cy - mh // 2 - scale, cx1 + mw // 2, cy + mh // 2 - scale),
        radius=2 * scale,
        outline=vdd_color,
        width=int(1.6 * scale),
    )
    draw.line((cx1 - 3 * scale, cy + mh // 2 + 2 * scale, cx1 + 3 * scale, cy + mh // 2 + 2 * scale), fill=vdd_color, width=int(1.6 * scale))
    if snapshot.vdd_active:
        r_dot = int(1.4 * scale)
        draw.ellipse((cx1 - r_dot, cy - scale - r_dot, cx1 + r_dot, cy - scale + r_dot), fill=vdd_color)

    # 2) 中槽：键鼠是否可控图标（绿色几何鼠标指针 vs 琥珀忙碌环 vs 珊瑚橙小锁）
    if snapshot.input_status == "free":
        c_ok = (34, 197, 94, 255)
        # 经典紧凑光标箭头多边形（偏左斜上角）
        ptr = [
            (cx2 - 3 * scale, cy - 5 * scale),
            (cx2 - 3 * scale, cy + 4 * scale),
            (cx2 - 0.5 * scale, cy + 2 * scale),
            (cx2 + 1.5 * scale, cy + 5.5 * scale),
            (cx2 + 3 * scale, cy + 4.8 * scale),
            (cx2 + 1.1 * scale, cy + 1.3 * scale),
            (cx2 + 4 * scale, cy + 1.0 * scale),
        ]
        draw.polygon(ptr, fill=c_ok)
    elif snapshot.input_status == "borrowing":
        c_busy = (245, 158, 11, 255)
        r_o = 4.6 * scale
        draw.arc((cx2 - r_o, cy - r_o, cx2 + r_o, cy + r_o), start=30 + (phase * 45) % 360, end=300 + (phase * 45) % 360, fill=c_busy, width=int(1.8 * scale))
        r_i = 1.6 * scale
        draw.ellipse((cx2 - r_i, cy - r_i, cx2 + r_i, cy + r_i), fill=c_busy)
    else:
        c_lock = (251, 113, 133, 255)
        # 小锁拱门 + 实心锁体
        draw.arc((cx2 - 3 * scale, cy - 5.5 * scale, cx2 + 3 * scale, cy + 0.5 * scale), start=180, end=360, fill=c_lock, width=int(1.6 * scale))
        draw.rounded_rectangle((cx2 - 4 * scale, cy - 1.5 * scale, cx2 + 4 * scale, cy + 5 * scale), radius=int(1.3 * scale), fill=c_lock)

    # 3) 右槽：Agent / 脚本工作状态（靛紫波浪脉冲点 / 琥珀双竖暂停 / 青蓝询问环 / 深灰静点）
    if snapshot.agent_state == "working":
        active_dot = phase % 3
        offsets = (-4 * scale, 0, 4 * scale)
        for idx, dx in enumerate(offsets):
            is_peak = idx == active_dot
            r = (2.1 if is_peak else 1.4) * scale
            color = (167, 139, 250, 255) if is_peak else (99, 102, 241, 165)
            dy = int(-1.2 * scale) if is_peak else 0
            draw.ellipse((cx3 + dx - r, cy + dy - r, cx3 + dx + r, cy + dy + r), fill=color)
    elif snapshot.agent_state == "paused":
        c_pause = (245, 158, 11, 245)
        draw.rounded_rectangle((cx3 - 3.2 * scale, cy - 4 * scale, cx3 - 1.0 * scale, cy + 4 * scale), radius=scale, fill=c_pause)
        draw.rounded_rectangle((cx3 + 1.0 * scale, cy - 4 * scale, cx3 + 3.2 * scale, cy + 4 * scale), radius=scale, fill=c_pause)
    elif snapshot.agent_state == "waiting_user":
        c_wait = (56, 189, 248, 255)
        pulse = 0.5 + 0.5 * math.sin(phase * 0.9)
        r_ring = (4.2 + pulse * 0.9) * scale
        draw.ellipse((cx3 - r_ring, cy - r_ring, cx3 + r_ring, cy + r_ring), outline=c_wait, width=int(1.5 * scale))
        r_c = 1.7 * scale
        draw.ellipse((cx3 - r_c, cy - r_c, cx3 + r_c, cy + r_c), fill=c_wait)
    else:
        c_idle = (71, 85, 105, 190)
        r_idle = 2.0 * scale
        draw.ellipse((cx3 - r_idle, cy - r_idle, cx3 + r_idle, cy + r_idle), fill=c_idle)

    return img.resize((width, height), Image.Resampling.LANCZOS)


class StealthStatusBar:
    """后台运行的无焦点、鼠标穿透、全图形主屏状态指示条管理服务。"""

    def __init__(
        self,
        *,
        registry: StealthBarRegistry | None = None,
        state_collector: Callable[[StealthBarConfig], StealthSnapshot] | None = None,
    ) -> None:
        self.registry = registry or StealthBarRegistry()
        self._config = self.registry.load()
        self._state_collector = state_collector
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._started = False
        self._thread: threading.Thread | None = None
        self._agent_activity_until = 0.0
        self._agent_activity_source = ""
        self._borrowing_until = 0.0
        self._last_snapshot = StealthSnapshot(False, False, False, True, "free", "idle", "init")

    def configure(self, config: StealthBarConfig) -> StealthBarConfig:
        saved = self.registry.save(config)
        with self._lock:
            self._config = saved
        return saved

    @property
    def config(self) -> StealthBarConfig:
        with self._lock:
            return self._config

    def mark_agent_activity(self, source: str = "mcp", *, ttl_seconds: float = 5.0) -> None:
        """记录 Agent 外部工具活动脉冲，使提示条右指示灯亮起。"""
        until = time.monotonic() + max(0.5, min(60.0, float(ttl_seconds)))
        with self._lock:
            self._agent_activity_until = max(self._agent_activity_until, until)
            self._agent_activity_source = source

    def mark_input_borrowing(self, active: bool, *, hold_seconds: float = 1.5) -> None:
        """标记自动化正瞬时借用键鼠（非持久锁定）。"""
        with self._lock:
            if active:
                self._borrowing_until = max(self._borrowing_until, time.monotonic() + max(0.2, hold_seconds))
            else:
                self._borrowing_until = 0.0

    def agent_heartbeat_active(self) -> bool:
        with self._lock:
            return time.monotonic() < self._agent_activity_until

    def input_borrowing_active(self) -> bool:
        with self._lock:
            return time.monotonic() < self._borrowing_until

    def status(self) -> dict[str, Any]:
        with self._lock:
            snap = self._last_snapshot
            cfg = self._config
        return {
            "config": cfg.json(),
            "snapshot": snap.json(),
        }

    def set_state_collector(self, collector: Callable[[StealthBarConfig], StealthSnapshot]) -> None:
        with self._lock:
            self._state_collector = collector

    def collect_now(self) -> StealthSnapshot:
        with self._lock:
            cfg = self._config
            collector = self._state_collector
        if collector is None:
            return StealthSnapshot(cfg.mode == "always", False, False, True, "free", "idle", "no_collector")
        snap = collector(cfg)
        with self._lock:
            self._last_snapshot = snap
        return snap

    def start(self) -> None:
        if sys.platform != "win32":
            return
        with self._lock:
            if self._started:
                return
            self._started = True
            self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_windows_loop, name="gamesight-stealth-bar", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        with self._lock:
            self._started = False
            self._thread = None

    def _run_windows_loop(self) -> None:
        import win32api
        import win32con
        import win32gui
        from gamesight.windowing import list_monitors

        instance = win32api.GetModuleHandle(None)
        class_name = f"GameSightStealthBar{id(self)}"
        wnd_proc = lambda hwnd, msg, wp, lp: (
            win32con.HTTRANSPARENT if msg == win32con.WM_NCHITTEST else win32gui.DefWindowProc(hwnd, msg, wp, lp)
        )
        wc = win32gui.WNDCLASS()
        wc.hInstance = instance
        wc.lpszClassName = class_name
        wc.lpfnWndProc = wnd_proc
        try:
            win32gui.RegisterClass(wc)
        except Exception:
            pass

        style = win32con.WS_POPUP
        ex_style = (
            win32con.WS_EX_TOPMOST
            | win32con.WS_EX_TOOLWINDOW
            | win32con.WS_EX_NOACTIVATE
            | win32con.WS_EX_LAYERED
            | win32con.WS_EX_TRANSPARENT
        )
        hwnd = win32gui.CreateWindowEx(ex_style, class_name, "", style, 0, 0, CAPSULE_WIDTH, CAPSULE_HEIGHT, 0, 0, instance, None)

        phase = 0
        was_visible = False
        last_signature: tuple[Any, ...] | None = None

        try:
            while not self._stop_event.is_set():
                cfg = self.config
                try:
                    snap = self.collect_now()
                except Exception:
                    snap = self._last_snapshot

                if not snap.visible:
                    if was_visible and ctypes.windll.user32.IsWindow(hwnd):
                        win32gui.ShowWindow(hwnd, win32con.SW_HIDE)
                        was_visible = False
                        last_signature = None
                    self._stop_event.wait(0.35)
                    continue

                monitors = list_monitors()
                primary = next((m for m in monitors if m.is_primary), monitors[0] if monitors else None)
                bounds = (primary.x, primary.y, primary.width, primary.height) if primary else (0, 0, 1920, 1080)
                x, y = compute_primary_anchor(bounds, position=cfg.position)

                animating = snap.agent_state in {"working", "waiting_user"} or snap.input_status == "borrowing"
                anim_phase = phase if animating else 0
                sig = (snap.vdd_active, snap.input_status, snap.agent_state, cfg.opacity, cfg.position, x, y, anim_phase)

                if sig != last_signature or not was_visible:
                    rgba = render_stealth_capsule_rgba(snap, opacity_pct=cfg.opacity, phase=anim_phase)
                    _apply_layered_bitmap(hwnd, rgba, x, y)
                    if not was_visible:
                        win32gui.SetWindowPos(
                            hwnd,
                            win32con.HWND_TOPMOST,
                            x,
                            y,
                            CAPSULE_WIDTH,
                            CAPSULE_HEIGHT,
                            win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW,
                        )
                        was_visible = True
                    last_signature = sig

                win32gui.PumpWaitingMessages()
                phase = (phase + 1) % 24
                self._stop_event.wait(0.22 if animating else 0.45)
        finally:
            if ctypes.windll.user32.IsWindow(hwnd):
                win32gui.DestroyWindow(hwnd)
            try:
                win32gui.UnregisterClass(class_name, instance)
            except Exception:
                pass


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


def _apply_layered_bitmap(hwnd: int, rgba_img: Image.Image, x: int, y: int) -> None:
    """将 PIL RGBA 图像转换为预乘 BGRA 位图并通过 UpdateLayeredWindow 提交给 Win32 分层窗口。"""
    import numpy as np

    w, h = rgba_img.size
    arr = np.asarray(rgba_img.convert("RGBA"), dtype=np.uint16)
    alpha = arr[:, :, 3:4]
    rgb_pre = (arr[:, :, :3] * alpha + 127) // 255
    bgra = np.empty((h, w, 4), dtype=np.uint8)
    bgra[:, :, 0] = rgb_pre[:, :, 2]
    bgra[:, :, 1] = rgb_pre[:, :, 1]
    bgra[:, :, 2] = rgb_pre[:, :, 0]
    bgra[:, :, 3] = arr[:, :, 3]
    raw_bytes = bgra.tobytes()

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32

    screen_dc = user32.GetDC(0)
    mem_dc = gdi32.CreateCompatibleDC(screen_dc)
    bmi = _BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
    bmi.biWidth = w
    bmi.biHeight = -h  # 自上而下 DIB
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bmi.biCompression = 0  # BI_RGB

    bits_ptr = ctypes.c_void_p()
    hbitmap = gdi32.CreateDIBSection(mem_dc, ctypes.byref(bmi), 0, ctypes.byref(bits_ptr), None, 0)
    old_bmp = gdi32.SelectObject(mem_dc, hbitmap)
    try:
        if bits_ptr.value:
            ctypes.memmove(bits_ptr.value, raw_bytes, len(raw_bytes))
        pt_dst = wintypes.POINT(int(x), int(y))
        sz = wintypes.SIZE(int(w), int(h))
        pt_src = wintypes.POINT(0, 0)
        blend = _BLENDFUNCTION(0, 0, 255, 1)  # AC_SRC_OVER, AC_SRC_ALPHA
        user32.UpdateLayeredWindow(
            int(hwnd),
            screen_dc,
            ctypes.byref(pt_dst),
            ctypes.byref(sz),
            mem_dc,
            ctypes.byref(pt_src),
            0,
            ctypes.byref(blend),
            2,  # ULW_ALPHA
        )
    finally:
        gdi32.SelectObject(mem_dc, old_bmp)
        gdi32.DeleteObject(hbitmap)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(0, screen_dc)


stealth_status_bar = StealthStatusBar()
