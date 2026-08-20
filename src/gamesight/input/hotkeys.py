"""Global hotkeys that dispatch names into a queue instead of blocking hooks."""
from __future__ import annotations
import queue
from pynput import keyboard
class HotkeyService:
    def __init__(self, bindings: dict[str, str]) -> None:
        self.events: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._listener = keyboard.GlobalHotKeys({combo: lambda name=name: self.events.put(name) for combo, name in bindings.items()})
    def start(self) -> None: self._listener.start()
    def stop(self) -> None: self._listener.stop()
