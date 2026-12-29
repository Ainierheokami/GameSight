"""执行器和安静模式之间的一层：游戏窗口放在虚拟屏、只借一下焦点、运行期间看住新开的窗口。"""

from __future__ import annotations

from collections.abc import Callable
import ctypes
from ctypes import wintypes
import sys
import threading
import time
from typing import Any

from gamesight.core import view_only
from gamesight.core.logging_service import log_service
from gamesight.core.managed import game_process_name
from gamesight.input.quiet import (
    InputLease,
    QuietDesktop,
    QuietInputController,
    QuietSettings,
    QuietSettingsStore,
    QuietUnavailable,
)

NO_DISPLAY = (
    "安静模式要把游戏放在虚拟屏上，但现在没有可用的虚拟屏，所以没有启动。"
    "请让用户在 WebUI 检查或安装虚拟显示器驱动；要不要改成在主屏上跑只能由用户决定，不要自己关掉安静模式。"
)
# 游戏刚开时窗口会重建、自己跳回主屏，这段时间盯得紧一些
_STARTUP_SECONDS = 60.0
_STARTUP_POLL_SECONDS = 0.05
_POLL_SECONDS = 0.3
# 同一个窗口最多搬几次，之后当作用户自己拖走的
_MAX_MOVES = 3
_MIN_WINDOW_SIDE = 120
_QUICK_IDLE_SECONDS = 1.0
_MAX_STARTUP_RETURNS = 5


def display_problem() -> str:
    """能不能把游戏放到虚拟屏；能就返回空。只看，不创建。"""
    from gamesight.vdd import find_parsec_vdd_device_paths

    if game_monitors() or find_parsec_vdd_device_paths():
        return ""
    return NO_DISPLAY


def wake_display() -> str:
    """要启动了：没有虚拟屏时，如果是驱动崩在那里就先重启它。能用返回空。"""
    from gamesight.vdd import find_parsec_vdd_device_paths, parsec_vdd_manager

    if not display_problem():
        return ""
    reason = parsec_vdd_manager.device_reset.wake(lambda: bool(find_parsec_vdd_device_paths()))
    return f"{NO_DISPLAY}（{reason}）" if reason else ""


def game_monitors() -> list[Any]:
    """现在在桌面上、能放游戏的虚拟屏。"""
    from gamesight.windowing import is_virtual_monitor, list_monitors

    return [m for m in list_monitors() if is_virtual_monitor(m)]


def on_game_monitor(hwnd: int) -> bool:
    from gamesight.vdd import _monitor_at, _window_rect

    rect = _window_rect(hwnd)
    return rect is not None and _monitor_at(game_monitors(), rect) is not None


def managed_windows(programs: Any) -> list[tuple[int, Any]]:
    """已添加的游戏和启动器现在开着的顶层窗口：[(窗口, 所属游戏)]。"""
    from gamesight.core.managed import _window_program

    if sys.platform != "win32":
        return []
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    names: dict[int, str | None] = {}
    found: list[tuple[int, Any]] = []

    def visit(hwnd: int, _lparam: int) -> bool:
        rect, pid = wintypes.RECT(), wintypes.DWORD()
        handle = wintypes.HWND(hwnd)
        if not user32.IsWindowVisible(handle) or user32.IsIconic(handle):
            return True
        if not user32.GetWindowRect(handle, ctypes.byref(rect)):
            return True
        if rect.right - rect.left < _MIN_WINDOW_SIDE or rect.bottom - rect.top < _MIN_WINDOW_SIDE:
            return True
        user32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        if pid.value not in names:
            names[pid.value] = _window_program(hwnd)[0]
        exe = names[pid.value]
        game = programs.owner(exe) if exe else None
        if game is not None:
            found.append((int(hwnd), game))
        return True

    user32.EnumWindows(callback_type(visit), 0)
    return found


class GameWindowKeeper:
    """运行期间看着：游戏或启动器新开的窗口马上挪到虚拟屏，自己跳到前台就把焦点还给用户。"""

    def __init__(
        self,
        lease: InputLease,
        desktop: QuietDesktop,
        *,
        windows: Callable[[], list[tuple[int, Any]]],
        settled: Callable[[], bool],
        on_display: Callable[[int], bool],
        place: Callable[[int, Any], Any],
        owns_foreground: Callable[[], bool],
    ) -> None:
        self._lease = lease
        self._desktop = desktop
        self._windows = windows
        self._settled = settled
        self._on_display = on_display
        self._place = place
        self._owns_foreground = owns_foreground
        self._moves: dict[int, int] = {}
        self._newest_at = desktop.now()
        self._user_front = True
        self._returns = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def starting(self) -> bool:
        return self._desktop.now() - self._newest_at < _STARTUP_SECONDS

    def expect_window(self) -> None:
        """刚启动了程序，窗口随时会冒出来。"""
        self._newest_at = self._desktop.now()

    def tick(self) -> None:
        if view_only.active():
            return  # 在看远程画面，不动本机窗口
        if not self._lease.held:
            self._watch_focus()
        if not self._settled():
            return  # 虚拟屏还没建好，或刚被串流踢掉，由虚拟屏管理器接回
        for hwnd, game in self._windows():
            if hwnd not in self._moves:
                self._moves[hwnd] = 0
                self._newest_at = self._desktop.now()
                if self._on_display(hwnd):  # 守护进程已经抢先挪过来了，这里只登记
                    self._place(hwnd, game)
            if self._moves[hwnd] >= _MAX_MOVES or self._on_display(hwnd) or self._desktop.is_hung(hwnd):
                continue
            self._moves[hwnd] += 1
            try:
                self._place(hwnd, game)
            except Exception as error:
                log_service.warn("CAPTURE", f"🤫 没能把窗口 [{hwnd}] 挪到虚拟屏: {error}")

    def _watch_focus(self) -> None:
        front = self._desktop.foreground()
        if not front:
            return
        if not self._owns_foreground():
            self._user_front = True
            self._lease.remember_work(front, self._desktop.cursor())
            return
        if not self._user_front:
            return
        self._user_front = False  # 每次跳出来只还一次，用户自己切过去看的不抢
        self._lease.monitor.poll()
        idle = self._desktop.now() - self._lease.monitor.user_at
        if idle >= _QUICK_IDLE_SECONDS or (self.starting and self._returns < _MAX_STARTUP_RETURNS):
            self._returns += 1
            log_service.info("INPUT", "🤫 游戏自己跳到了前台，把焦点还给原来的窗口。")
            self._lease.reclaim_focus()

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="gamesight-quiet-keeper", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(_STARTUP_POLL_SECONDS if self.starting else _POLL_SECONDS):
            try:
                self.tick()
            except Exception as error:
                log_service.debug("CAPTURE", f"看守游戏窗口出错: {error}")

    def stop(self) -> None:
        self._stop.set()
        self._thread = None


class QuietMode:
    """一个执行器的安静模式：设置、这次运行的开关、焦点租约。"""

    def __init__(
        self,
        runner: Any,
        store: QuietSettingsStore,
        desktop: QuietDesktop,
    ) -> None:
        self._runner = runner
        self.store = store
        self.desktop = desktop
        self._run_choice: bool | None = None
        self._created_display = False
        # 这次运行在操作的游戏。用户把浏览器之类也加成游戏时，只有轮到它才搬它的窗口
        self._serving: set[str] = set()
        self.lease = InputLease(desktop, self, store.load)
        self.keeper: GameWindowKeeper | None = None
        self.shelter: Any | None = None  # 和守护进程打交道的，见 gamesight.shelter

    # ---- 开关 ----

    @property
    def settings(self) -> QuietSettings:
        return self.store.load()

    @property
    def active(self) -> bool:
        choice = self._run_choice
        return self.settings.enabled if choice is None else choice

    def choose(self, quiet: bool | None) -> bool:
        return self.settings.enabled if quiet is None else bool(quiet)

    def problem(self, quiet: bool | None = None, *, wake: bool = False) -> str:
        """这次启动会不会因为没有虚拟屏被拒绝；不会就返回空。wake：真的要启动，驱动崩了先救。"""
        if not self.choose(quiet) or not (problem := display_problem()):
            return ""
        return wake_display() if wake else problem

    def serve(self, game: Any | None) -> None:
        if name := str(getattr(game, "id", "") or ""):
            self._serving.add(name)

    def serves(self, game: Any | None) -> bool:
        return game is not None and str(getattr(game, "id", "") or "") in self._serving

    def programs(self) -> list[str]:
        """这次运行要放到虚拟屏的程序：游戏和它的启动器。没在运行、也不在启动时是空的。"""
        if self.keeper is None or self._runner._programs is None:
            return []
        self.serve(self._runner._step_game)
        found = []
        for game in self._runner._programs.games():
            if self.serves(game):
                found += [game_process_name(game), str(getattr(game, "launcher_process", "") or "")]
        return [f"{name.lower().removesuffix('.exe')}.exe" for name in found if name]

    def _game_windows(self) -> list[tuple[int, Any]]:
        programs = self._runner._programs
        self.serve(self._runner._step_game)
        return [item for item in managed_windows(programs) if self.serves(item[1])] if programs else []

    def begin(self, quiet: bool | None) -> None:
        self._run_choice = self.choose(quiet)
        self._serving.clear()
        self._runner._step_game = None  # 上一次运行留下的
        self.lease.reset_run()
        if self._run_choice:
            self.watch_windows()
            if self.shelter is not None:
                self.shelter.reclaim()  # 上次用户拿到主屏看的，这次要跑了可以放回去

    def end(self) -> None:
        if self._run_choice:
            self.lease.finish()
            if self._display_unused():
                self.launched_outside_run()  # 游戏可能还在启动，窗口出来时虚拟屏得在
            elif self.keeper is not None:
                self.keeper.stop()
                self.keeper = None
        self._run_choice = None

    def watch_windows(self) -> GameWindowKeeper:
        if self.keeper is None:
            self.keeper = GameWindowKeeper(
                self.lease,
                self.desktop,
                windows=self._game_windows,
                settled=lambda: bool(game_monitors()),
                on_display=on_game_monitor,
                place=lambda hwnd, game: self._runner._ensure_window_on_virtual_display(
                    hwnd, game, hide_from_taskbar=False
                ),
                owns_foreground=self.owns_foreground,
            )
            self.keeper.start()
        return self.keeper

    def before_launch(self, game: Any | None) -> None:
        """启动程序前先把虚拟屏准备好，窗口一出来就能挪过去。"""
        from gamesight.vdd import parsec_vdd_manager

        self.serve(game)
        had_any = bool(parsec_vdd_manager.status().get("active_indices"))
        self._runner._ensure_game_monitor(game)
        if not game_monitors():
            raise QuietUnavailable(NO_DISPLAY)
        self._created_display = not had_any and bool(parsec_vdd_manager.status().get("active_indices"))
        self.watch_windows().expect_window()
        if self.shelter is not None:
            self.shelter.ready()

    def launched_outside_run(self) -> None:
        """不经过脚本直接启动游戏时，也看着它的窗口一阵子。"""
        keeper = self.watch_windows()

        def wait() -> None:
            time.sleep(_STARTUP_SECONDS)
            if self._run_choice is None and self.keeper is keeper:
                keeper.stop()
                self.keeper = None
                if self._display_unused():
                    from gamesight.vdd import parsec_vdd_manager

                    parsec_vdd_manager.remove_display("all")
                self._created_display = False

        threading.Thread(target=wait, name="gamesight-quiet-launch", daemon=True).start()

    def _display_unused(self) -> bool:
        """为启动游戏建了虚拟屏，但还没有窗口放上去。"""
        from gamesight.vdd import parsec_vdd_manager

        return self._created_display and not parsec_vdd_manager.status().get("managed_windows")

    def json(self) -> dict[str, Any]:
        return {
            "enabled": self.active,
            "waiting": self.lease.waiting,
            **({"shelter": self.shelter.json()} if self.shelter is not None else {}),
            "reason": self.lease.reason,
            "waited_seconds": round(self.lease.waited_seconds, 1),
        }

    def controller(self, inner: Any) -> QuietInputController:
        return QuietInputController(inner, self.lease)

    # ---- 给 InputLease 的回答 ----

    def target_window(self) -> int:
        self.serve(self._runner._step_game)
        return self._runner._input_target_window()

    def place_window(self, hwnd: int) -> None:
        self._runner._place_input_window(hwnd)

    def owns_foreground(self) -> bool:
        programs = self._runner._programs
        if programs is not None and sys.platform == "win32":
            self.serve(self._runner._step_game)
            return self.serves(programs.foreground_owner())
        return self.desktop.foreground() == self.lease._hwnd != 0

    def held_inputs(self) -> list[tuple[str, int | str]]:
        runner = self._runner
        return [("key", code) for code in list(runner._held_scan_codes)] + [
            ("button", button) for button in list(runner._held_mouse_buttons)
        ]

    def send_up(self, kind: str, code: int | str) -> None:
        controller = self._runner._controller
        controller.key_up(code) if kind == "key" else controller.mouse_up(code)

    def send_down(self, kind: str, code: int | str) -> None:
        controller = self._runner._controller
        controller.key_down(code) if kind == "key" else controller.mouse_down(code)

    def lost_button(self, button: int | str) -> None:
        self._runner._held_mouse_buttons.discard(button)

    def is_paused(self) -> bool:
        return not self._runner._pause_event.is_set()

    def user_waited(self, seconds: float) -> None:
        self._runner.add_user_wait(seconds)

    def find_work_window(self) -> int:
        from gamesight.windowing import _find_primary_window

        return int(_find_primary_window(exclude_hwnd=self.lease._hwnd or None) or 0)

    def borrowing(self, active: bool) -> None:
        from gamesight.core.stealth_bar import stealth_status_bar

        stealth_status_bar.mark_input_borrowing(active, hold_seconds=30.0)
