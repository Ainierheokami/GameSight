"""Template matching built on OpenCV's normalized correlation matcher."""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

from gamesight.core.contracts import Rect
from gamesight.vision.contracts import Match


class TemplateMatcher:
    """Locate a single template in a screenshot.

    Templates should be tight PNG crops of stable UI elements. Keep game-specific
    files inside that game's adapter; this class contains no game knowledge.
    """

    def locate(self, image: np.ndarray, template: str | Path, *, threshold: float = 0.85, region: Rect | None = None) -> Match | None:
        if not 0.0 <= threshold <= 1.0:
            raise ValueError("threshold must be between 0 and 1")
        source = image
        offset_x = offset_y = 0
        if region is not None:
            offset_x, offset_y = region.x, region.y
            source = source[region.y : region.y + region.height, region.x : region.x + region.width]
        target = cv2.imread(str(template), cv2.IMREAD_COLOR)
        if target is None:
            raise FileNotFoundError(f"Template image not found or unreadable: {template}")
        source_bgr = source if source.shape[2] == 3 else cv2.cvtColor(source, cv2.COLOR_BGRA2BGR)
        height, width = target.shape[:2]
        if height > source_bgr.shape[0] or width > source_bgr.shape[1]:
            return None
        _, confidence, _, point = cv2.minMaxLoc(cv2.matchTemplate(source_bgr, target, cv2.TM_CCOEFF_NORMED))
        if confidence < threshold:
            return None
        return Match(box=Rect(point[0] + offset_x, point[1] + offset_y, width, height), confidence=float(confidence))
