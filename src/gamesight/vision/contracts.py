"""Vision interfaces; implementations may use OpenCV, PaddleOCR, or another engine."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from gamesight.core.contracts import Rect


@dataclass(frozen=True, slots=True)
class Match:
    box: Rect
    confidence: float
    text: str | None = None


class TextRecognizer(Protocol):
    def find(self, image: bytes, expected: str, region: Rect | None = None) -> Match | None: ...


class TemplateRecognizer(Protocol):
    def find(self, image: bytes, template_name: str, region: Rect | None = None) -> Match | None: ...
