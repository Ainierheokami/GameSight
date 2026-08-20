"""Portable JSON macro timeline and safe, cancellable playback."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Event, Lock
from typing import Callable

from gamesight.input.contracts import InputController

@dataclass(frozen=True, slots=True)
class MacroEvent:
    t_ms: int
    kind: str
    value: int | str | tuple[int, int]
@dataclass(frozen=True, slots=True)
class Macro:
    events: tuple[MacroEvent, ...]

    @property
    def duration_ms(self) -> int:
        return self.events[-1].t_ms if self.events else 0

    def save(self, path: str | Path) -> Path:
        target = Path(path); target.write_text(json.dumps({"version": 1, "events": [asdict(e) for e in self.events]}, ensure_ascii=False, indent=2), encoding="utf-8"); return target
    @classmethod
    def load(cls, path: str | Path) -> "Macro":
        data = json.loads(Path(path).read_text(encoding="utf-8")); return cls(tuple(MacroEvent(**e) for e in data["events"]))
class MacroRecorder:
    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.monotonic
        self._start = self._clock()
        self._events: list[MacroEvent] = []
        self._lock = Lock()

    def elapsed_ms(self) -> int:
        return max(0, round((self._clock() - self._start) * 1000))

    def record(self, kind: str, value: int | str | tuple[int, int], *, t_ms: int | None = None) -> MacroEvent:
        event = MacroEvent(self.elapsed_ms() if t_ms is None else max(0, t_ms), kind, value)
        with self._lock:
            self._events.append(event)
        return event

    def finish(self) -> Macro:
        with self._lock:
            return Macro(tuple(self._events))

def macro_to_task_steps(macro: Macro) -> list[str]:
    """Convert an absolute macro timeline into editable task-step expressions."""

    steps: list[str] = []
    previous_time = 0
    for event in macro.events:
        delay_ms = max(0, event.t_ms - previous_time)
        previous_time = event.t_ms
        if delay_ms:
            seconds = f"{delay_ms / 1000:.3f}".rstrip("0").rstrip(".")
            steps.append(f"sleep(seconds={seconds})")
        if event.kind == "move":
            x, y = event.value
            steps.append(f"input_move(x={x}, y={y})")
        elif event.kind in {"mouse_down", "mouse_up"}:
            steps.append(f'input_{event.kind}(button="{event.value}")')
        elif event.kind == "scroll":
            dx, dy = event.value
            steps.append(f"input_scroll(dx={dx}, dy={dy})")
        elif event.kind in {"key_down", "key_up"}:
            steps.append(f"input_{event.kind}(scan_code={event.value})")
    return steps


class MacroReplayer:
    def play(self, macro: Macro, controller: InputController, stop: Event | None = None) -> bool:
        stop = stop or Event(); start = time.monotonic(); keys: set[int] = set(); buttons: set[str] = set()
        try:
            for event in macro.events:
                while not stop.is_set() and time.monotonic() - start < event.t_ms / 1000: time.sleep(.001)
                if stop.is_set(): return False
                if event.kind == "key_down": controller.key_down(int(event.value)); keys.add(int(event.value))
                elif event.kind == "key_up": controller.key_up(int(event.value)); keys.discard(int(event.value))
                elif event.kind == "move": controller.move_to(*event.value)  # type: ignore[arg-type]
                elif event.kind == "mouse_down": controller.mouse_down(str(event.value)); buttons.add(str(event.value))
                elif event.kind == "mouse_up": controller.mouse_up(str(event.value)); buttons.discard(str(event.value))
                elif event.kind == "scroll": controller.scroll(*event.value)  # type: ignore[arg-type]
            return True
        finally:
            for key in keys: controller.key_up(key)
            for button in buttons: controller.mouse_up(button)
