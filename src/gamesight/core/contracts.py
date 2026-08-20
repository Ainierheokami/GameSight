"""Small interfaces that keep platform code independent of game workflows."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class Rect:
    """A pixel rectangle in the captured game-client image."""

    x: int
    y: int
    width: int
    height: int


class ScreenCapture(Protocol):
    """Captures the currently targeted game client as raw image bytes."""

    def capture(self) -> bytes: ...


class InputController(Protocol):
    """Sends basic input to the currently targeted game client."""

    def click(self, x: int, y: int) -> None: ...

    def press(self, key: str) -> None: ...
