"""A small Windows-friendly transparent overlay for live automation logs."""

from __future__ import annotations

import logging
import queue
import tkinter as tk
from collections import deque
from threading import Thread


class OverlayLogHandler(logging.Handler):
    """Forwards formatted logging records to a :class:`LogOverlay`."""

    def __init__(self, overlay: "LogOverlay") -> None:
        super().__init__()
        self.overlay = overlay

    def emit(self, record: logging.LogRecord) -> None:
        self.overlay.write(self.format(record))


class LogOverlay:
    """Non-interactive, topmost log display running in its own UI thread."""

    def __init__(self, *, lines: int = 8, x: int = 24, y: int = 24) -> None:
        self._lines = deque(maxlen=lines)
        self._queue: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._x, self._y = x, y
        self._ready = False

    def start(self) -> None:
        if self._ready:
            return
        Thread(target=self._run, name="gamesight-overlay", daemon=True).start()

    def write(self, message: str) -> None:
        self._queue.put(message)

    def _run(self) -> None:
        root = tk.Tk()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.attributes("-alpha", 0.88)
        root.geometry(f"560x190+{self._x}+{self._y}")
        label = tk.Label(root, justify="left", anchor="nw", padx=14, pady=12, bg="#101514", fg="#cce8d9", font=("Consolas", 10), wraplength=530)
        label.pack(fill="both", expand=True)
        self._ready = True

        def pump() -> None:
            changed = False
            while not self._queue.empty():
                self._lines.append(self._queue.get())
                changed = True
            if changed:
                label.config(text="\n".join(self._lines))
            root.after(100, pump)

        pump()
        root.mainloop()
