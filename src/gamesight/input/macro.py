"""Portable JSON macro timeline and safe, cancellable playback."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Event

from gamesight.input.contracts import InputController

@dataclass(frozen=True, slots=True)
class MacroEvent:
    t_ms: int
    kind: str
    value: int | str | tuple[int, int]
@dataclass(frozen=True, slots=True)
class Macro:
    events: tuple[MacroEvent, ...]
    def save(self, path: str | Path) -> Path:
        target = Path(path); target.write_text(json.dumps({"version": 1, "events": [asdict(e) for e in self.events]}, ensure_ascii=False, indent=2), encoding="utf-8"); return target
    @classmethod
    def load(cls, path: str | Path) -> "Macro":
        data = json.loads(Path(path).read_text(encoding="utf-8")); return cls(tuple(MacroEvent(**e) for e in data["events"]))
class MacroRecorder:
    def __init__(self) -> None: self._start = time.monotonic(); self._events: list[MacroEvent] = []
    def record(self, kind: str, value: int | str | tuple[int, int]) -> None: self._events.append(MacroEvent(round((time.monotonic() - self._start) * 1000), kind, value))
    def finish(self) -> Macro: return Macro(tuple(self._events))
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
            return True
        finally:
            for key in keys: controller.key_up(key)
            for button in buttons: controller.mouse_up(button)
