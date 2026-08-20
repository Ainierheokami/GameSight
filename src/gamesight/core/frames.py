"""Thread-safe latest-frame cache shared by every recognizer in a task."""

from __future__ import annotations

from dataclasses import dataclass
from threading import Lock

import numpy as np


@dataclass(frozen=True, slots=True)
class Frame:
    sequence: int
    pixels: np.ndarray


class FrameHub:
    def __init__(self) -> None:
        self._lock = Lock()
        self._sequence = 0
        self._latest: Frame | None = None

    def publish(self, pixels: np.ndarray) -> Frame:
        with self._lock:
            self._sequence += 1
            self._latest = Frame(self._sequence, pixels)
            return self._latest

    def latest(self) -> Frame | None:
        with self._lock:
            return self._latest
