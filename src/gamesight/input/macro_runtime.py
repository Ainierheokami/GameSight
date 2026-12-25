"""Global input recording, hotkey dispatch, and asynchronous macro playback."""

from __future__ import annotations

import ctypes
import sys
from contextlib import AbstractContextManager, nullcontext
from dataclasses import asdict, dataclass
from threading import Event, RLock, Thread, current_thread
from typing import Any, Callable, Literal

from gamesight.input.contracts import InputController
from gamesight.input.hotkeys import HotkeyService
from gamesight.input.macro import (
    ClickSnapshot,
    Macro,
    MacroRecorder,
    MacroReplayer,
    macro_to_semantic_steps,
    macro_to_task_steps,
)
from gamesight.input.quiet import InputCancelled
from gamesight.input.sendinput import SendInputController

MacroState = Literal["idle", "recording", "playing"]
_HOTKEY_BINDINGS = {"<f8>": "record", "<f9>": "play", "<f10>": "stop"}
_HOTKEY_LABELS = {"record": "F8", "play": "F9", "stop": "F10"}
_HOTKEY_VIRTUAL_KEYS = frozenset((0x77, 0x78, 0x79))


@dataclass(frozen=True, slots=True)
class MacroRuntimeStatus:
    state: MacroState
    event_count: int
    event_counts: dict[str, int]
    duration_ms: int
    revision: int
    hotkeys: dict[str, str]
    error: str | None = None

    def json(self) -> dict[str, object]:
        return asdict(self)


class MacroRuntime:
    """Own the latest in-memory macro and its opt-in global input hooks."""

    def __init__(
        self,
        *,
        controller_factory: Callable[[], InputController] = SendInputController,
        install_input_hooks: bool = True,
        move_interval_ms: int = 16,
        snapshot_provider: Callable[[int, int], tuple[Any, tuple[int, int]] | None] | None = None,
        session_factory: Callable[[Event], AbstractContextManager[Any]] | None = None,
    ) -> None:
        """``session_factory``：回放前后借用和归还焦点（安静模式）。"""
        self._controller_factory = controller_factory
        self._install_input_hooks = install_input_hooks
        self._move_interval_ms = max(1, move_interval_ms)
        self._snapshot_provider = snapshot_provider
        self._session_factory = session_factory or (lambda _stop: nullcontext())
        self._lock = RLock()
        self._state: MacroState = "idle"
        self._recorder: MacroRecorder | None = None
        self._latest: Macro | None = None
        self._click_snapshots: list[ClickSnapshot] = []
        self._latest_snapshots: list[ClickSnapshot] = []
        self._revision = 0
        self._last_move_ms = -self._move_interval_ms
        self._keyboard_listener = None
        self._mouse_listener = None
        self._mouse_button_states = {"left": False, "right": False, "middle": False}
        self._mouse_poll_stop = Event()
        self._mouse_poll_thread: Thread | None = None
        self._play_stop = Event()
        self._play_thread: Thread | None = None
        self._last_error: str | None = None
        self._hotkeys: HotkeyService | None = None
        self._dispatch_stop = Event()
        self._dispatch_thread: Thread | None = None

    def start(self) -> None:
        """Install global control hotkeys for the lifetime of the application."""

        with self._lock:
            if self._hotkeys is not None:
                return
            hotkeys = HotkeyService(_HOTKEY_BINDINGS)
            self._hotkeys = hotkeys
            self._dispatch_stop.clear()
            self._dispatch_thread = Thread(target=self._dispatch_hotkeys, name="gamesight-macro-hotkeys", daemon=True)
            hotkeys.start()
            self._dispatch_thread.start()

    def close(self) -> None:
        with self._lock:
            recording = self._state == "recording"
        if recording:
            self.stop_recording()
        self.stop_playback()
        self.wait_for_playback(1.0)
        with self._lock:
            hotkeys, dispatcher = self._hotkeys, self._dispatch_thread
            self._hotkeys = None
            self._dispatch_thread = None
            self._dispatch_stop.set()
        if hotkeys is not None:
            hotkeys.events.put("shutdown")
            hotkeys.stop()
        if dispatcher is not None and dispatcher is not current_thread():
            dispatcher.join(timeout=1.0)

    def status(self) -> MacroRuntimeStatus:
        with self._lock:
            macro = self._recorder.finish() if self._state == "recording" and self._recorder else self._latest
            duration_ms = self._recorder.elapsed_ms() if self._state == "recording" and self._recorder else (macro.duration_ms if macro else 0)
            events = macro.events if macro else ()
            return MacroRuntimeStatus(
                state=self._state,
                event_count=len(events),
                event_counts={
                    "move": sum(event.kind == "move" for event in events),
                    "click": sum(event.kind in {"mouse_down", "mouse_up"} for event in events),
                    "scroll": sum(event.kind == "scroll" for event in events),
                    "key": sum(event.kind in {"key_down", "key_up"} for event in events),
                },
                duration_ms=duration_ms,
                revision=self._revision,
                hotkeys=dict(_HOTKEY_LABELS),
                error=self._last_error,
            )

    def toggle_recording(self, *, control_clicks: tuple[tuple[int, int], ...] = ()) -> MacroRuntimeStatus:
        with self._lock:
            recording = self._state == "recording"
        if recording:
            self.stop_recording(control_clicks=control_clicks)
        else:
            self.start_recording()
        return self.status()

    def start_recording(self) -> None:
        with self._lock:
            if self._state != "idle":
                raise RuntimeError(f"Cannot record while macro state is {self._state}")
            self._recorder = MacroRecorder()
            self._latest = None
            self._click_snapshots = []
            self._latest_snapshots = []
            self._last_error = None
            self._last_move_ms = -self._move_interval_ms
            self._mouse_button_states = {"left": False, "right": False, "middle": False}
            self._mouse_poll_stop.clear()
            self._state = "recording"
        if self._install_input_hooks:
            try:
                self._start_input_hooks()
            except Exception:
                with self._lock:
                    self._state = "idle"
                    self._recorder = None
                raise

    def stop_recording(self, *, control_clicks: tuple[tuple[int, int], ...] = ()) -> Macro:
        with self._lock:
            if self._state != "recording" or self._recorder is None:
                raise RuntimeError("Macro recording is not active")
            recorder = self._recorder
            self._recorder = None
            macro = recorder.finish()
            trimmed = self._without_trailing_click(macro, control_clicks)
            self._latest = trimmed
            kept_downs = sum(1 for event in trimmed.events if event.kind == "mouse_down")
            max_t = trimmed.events[-1].t_ms if trimmed.events else -1
            self._latest_snapshots = [snap for snap in self._click_snapshots if snap.t_ms <= max_t][:kept_downs]
            self._click_snapshots = []
            self._revision += 1
            self._state = "idle"
            keyboard_listener, mouse_listener, mouse_poll_thread = self._keyboard_listener, self._mouse_listener, self._mouse_poll_thread
            self._keyboard_listener = None
            self._mouse_listener = None
            self._mouse_poll_thread = None
            self._mouse_poll_stop.set()
        for listener in (keyboard_listener, mouse_listener):
            if listener is not None:
                listener.stop()
        if mouse_poll_thread is not None and mouse_poll_thread is not current_thread():
            mouse_poll_thread.join(timeout=1.0)
        return self._latest

    def task_steps(self) -> list[str]:
        """Export the most recently completed recording as editable task steps."""

        with self._lock:
            macro = self._latest
        return macro_to_task_steps(macro) if macro else []

    def semantic_steps(
        self,
        *,
        ocr_reader: Any | None = None,
        asset_registrar: Callable[[Any, tuple[int, int], int], str | None] | None = None,
        min_sleep_seconds: float = 0.35,
        lang: str = "",
    ) -> tuple[list[str], int]:
        """将最近一次录制导出为带视觉定位的语义化脚本步骤，返回 (steps, snapshot_count)。"""

        with self._lock:
            macro = self._latest
            snapshots = list(self._latest_snapshots)
        if not macro:
            return [], 0
        steps = macro_to_semantic_steps(
            macro,
            snapshots=snapshots,
            ocr_reader=ocr_reader,
            asset_registrar=asset_registrar,
            min_sleep_seconds=min_sleep_seconds,
            lang=lang,
        )
        return steps, len(snapshots)

    @staticmethod
    def _without_trailing_click(macro: Macro, control_clicks: tuple[tuple[int, int], ...]) -> Macro:
        """Remove a trailing WebUI control click only when its position is known."""

        events = list(macro.events)
        if not control_clicks:
            return macro
        mouse_down = next((index for index in range(len(events) - 1, -1, -1) if events[index].kind == "mouse_down"), None)
        if mouse_down is None or any(event.kind not in {"move", "mouse_down", "mouse_up"} for event in events[mouse_down:]):
            return macro
        position = next((event.value for event in reversed(events[:mouse_down]) if event.kind == "move"), None)
        if not isinstance(position, tuple) or not any(max(abs(position[0] - x), abs(position[1] - y)) <= 48 for x, y in control_clicks):
            return macro
        cut = mouse_down - 1 if mouse_down and events[mouse_down - 1].kind == "move" else mouse_down
        return Macro(tuple(events[:cut]))

    def record_event(self, kind: str, value: int | str | tuple[int, int], *, force: bool = False) -> bool:
        with self._lock:
            if self._state != "recording" or self._recorder is None:
                return False
            event_time = self._recorder.elapsed_ms()
            if kind == "move" and not force and event_time - self._last_move_ms < self._move_interval_ms:
                return False
            if kind == "move":
                self._last_move_ms = event_time
            self._recorder.record(kind, value, t_ms=event_time)
            return True

    def play(self) -> bool:
        with self._lock:
            if self._state != "idle" or self._latest is None or not self._latest.events:
                return False
            macro = self._latest
            self._state = "playing"
            self._last_error = None
            self._play_stop.clear()
            self._play_thread = Thread(target=self._run_playback, args=(macro,), name="gamesight-macro-playback", daemon=True)
            self._play_thread.start()
            return True

    def stop_playback(self) -> bool:
        with self._lock:
            playing = self._state == "playing"
            if playing:
                self._play_stop.set()
            return playing

    def wait_for_playback(self, timeout: float | None = None) -> bool:
        with self._lock:
            thread = self._play_thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    def _run_playback(self, macro: Macro) -> None:
        try:
            with self._session_factory(self._play_stop):
                MacroReplayer().play(macro, self._controller_factory(), self._play_stop)
        except InputCancelled:
            pass
        except Exception as error:
            with self._lock:
                self._last_error = str(error)
        finally:
            with self._lock:
                self._state = "idle"

    def _dispatch_hotkeys(self) -> None:
        while not self._dispatch_stop.is_set():
            hotkeys = self._hotkeys
            if hotkeys is None:
                return
            command = hotkeys.events.get()
            if command == "shutdown":
                return
            try:
                if command == "record":
                    self.toggle_recording()
                elif command == "play":
                    self.play()
                elif command == "stop":
                    self.stop_playback()
            except Exception as error:
                with self._lock:
                    self._last_error = str(error)

    def _start_input_hooks(self) -> None:
        from pynput import keyboard, mouse

        keyboard_listener = keyboard.Listener(
            on_press=lambda key: self._capture_key(key, "key_down"),
            on_release=lambda key: self._capture_key(key, "key_up"),
        )
        mouse_listener = mouse.Listener(
            on_move=lambda x, y: self.record_event("move", (round(x), round(y))),
            on_click=self._capture_click,
            on_scroll=self._capture_scroll,
        )
        with self._lock:
            self._keyboard_listener = keyboard_listener
            self._mouse_listener = mouse_listener
        keyboard_listener.start()
        mouse_listener.start()
        if sys.platform == "win32":
            mouse_poll_thread = Thread(target=self._poll_mouse_buttons, name="gamesight-macro-mouse-buttons", daemon=True)
            with self._lock:
                self._mouse_poll_thread = mouse_poll_thread
            mouse_poll_thread.start()

    def _capture_key(self, key, kind: str) -> None:
        virtual_key = getattr(key, "vk", None) or getattr(getattr(key, "value", None), "vk", None)
        if virtual_key is None or virtual_key in _HOTKEY_VIRTUAL_KEYS:
            return
        scan_code = self._virtual_key_to_scan_code(int(virtual_key))
        if scan_code:
            self.record_event(kind, scan_code)

    def _capture_click(self, x: int, y: int, button, pressed: bool) -> None:
        self._capture_mouse_button(getattr(button, "name", str(button)), pressed, round(x), round(y))

    def _capture_polled_mouse_button(self, button: str, pressed: bool, x: int, y: int) -> None:
        """Record a mouse-button transition observed by the Windows state fallback."""

        self._capture_mouse_button(button, pressed, x, y)

    def _capture_mouse_button(self, button: str, pressed: bool, x: int, y: int) -> None:
        if button not in self._mouse_button_states:
            return
        with self._lock:
            if self._state != "recording" or self._mouse_button_states[button] == pressed:
                return
            self._mouse_button_states[button] = pressed
        snapshot_data = None
        if pressed and self._snapshot_provider is not None:
            try:
                snapshot_data = self._snapshot_provider(x, y)
            except Exception:
                snapshot_data = None
        self.record_event("move", (x, y), force=True)
        self.record_event("mouse_down" if pressed else "mouse_up", button)
        if pressed and snapshot_data is not None:
            frame, frame_pos = snapshot_data
            with self._lock:
                if self._state == "recording" and self._recorder is not None and len(self._click_snapshots) < 60:
                    t_ms = self._recorder.elapsed_ms()
                    self._click_snapshots.append(
                        ClickSnapshot(
                            t_ms=t_ms,
                            screen_pos=(x, y),
                            frame_pos=frame_pos,
                            frame=frame,
                            button=button,
                        )
                    )

    def _capture_scroll(self, x: int, y: int, dx: int, dy: int) -> None:
        self.record_event("move", (round(x), round(y)), force=True)
        self.record_event("scroll", (round(dx), round(dy)))

    def _poll_mouse_buttons(self) -> None:
        """Fill in button transitions when a target bypasses low-level click hooks."""

        user32 = ctypes.windll.user32
        button_keys = ((0x01, "left"), (0x02, "right"), (0x04, "middle"))

        class Point(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        while not self._mouse_poll_stop.wait(0.008):
            point = Point()
            if not user32.GetCursorPos(ctypes.byref(point)):
                continue
            for virtual_key, button in button_keys:
                pressed = bool(user32.GetAsyncKeyState(virtual_key) & 0x8000)
                self._capture_polled_mouse_button(button, pressed, point.x, point.y)

    @staticmethod
    def _virtual_key_to_scan_code(virtual_key: int) -> int:
        if sys.platform != "win32":
            return virtual_key
        return int(ctypes.windll.user32.MapVirtualKeyW(virtual_key, 4))
