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

    def __init__(self) -> None:
        # A find_template step can inspect the same asset hundreds of times
        # while waiting. Cache decoded pixels and invalidate when the file
        # changes so repeated recognition does not perform disk I/O per frame.
        self._template_cache: dict[str, tuple[int, int, np.ndarray]] = {}

    def _load_template(self, template: str | Path) -> np.ndarray:
        path = Path(template)
        try:
            stat = path.stat()
        except OSError as error:
            raise FileNotFoundError(f"Template image not found or unreadable: {template}") from error

        key = str(path.resolve())
        signature = (stat.st_mtime_ns, stat.st_size)
        cached = self._template_cache.get(key)
        if cached is not None and cached[:2] == signature:
            return cached[2]

        target = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if target is None:
            raise FileNotFoundError(f"Template image not found or unreadable: {template}")
        self._template_cache[key] = (signature[0], signature[1], target)
        return target

    def locate(self, image: np.ndarray, template: str | Path, *, threshold: float = 0.85, region: Rect | None = None) -> Match | None:
        if not 0.0 <= threshold <= 1.0:
            raise ValueError("threshold must be between 0 and 1")
        source = image
        offset_x = offset_y = 0
        if region is not None:
            offset_x, offset_y = region.x, region.y
            source = source[region.y : region.y + region.height, region.x : region.x + region.width]
        target = self._load_template(template)
        source_bgr = source if source.shape[2] == 3 else cv2.cvtColor(source, cv2.COLOR_BGRA2BGR)
        height, width = target.shape[:2]
        if height > source_bgr.shape[0] or width > source_bgr.shape[1]:
            return None
        _, confidence, _, point = cv2.minMaxLoc(cv2.matchTemplate(source_bgr, target, cv2.TM_CCOEFF_NORMED))
        if confidence < threshold:
            return None
        return Match(box=Rect(point[0] + offset_x, point[1] + offset_y, width, height), confidence=float(confidence))

    def locate_detailed(
        self,
        image: np.ndarray,
        template: str | Path,
        *,
        threshold: float = 0.85,
    ) -> tuple[bool, float, Rect | None, tuple[int, int]]:
        target = self._load_template(template)
        source_bgr = image if image.shape[2] == 3 else cv2.cvtColor(image, cv2.COLOR_BGRA2BGR)
        height, width = target.shape[:2]
        if height > source_bgr.shape[0] or width > source_bgr.shape[1]:
            return False, 0.0, None, (0, 0)
        _, max_val, _, max_loc = cv2.minMaxLoc(cv2.matchTemplate(source_bgr, target, cv2.TM_CCOEFF_NORMED))
        score = float(max_val)
        box = Rect(max_loc[0], max_loc[1], width, height)
        center = (max_loc[0] + width // 2, max_loc[1] + height // 2)
        return (score >= threshold), score, box, center


def annotate_match_on_image(
    image: np.ndarray,
    box: Rect | None,
    confidence: float,
    target_point: tuple[int, int] | None = None,
    matched: bool = True,
) -> np.ndarray:
    annotated = image.copy()
    if annotated.shape[2] == 4:
        annotated = cv2.cvtColor(annotated, cv2.COLOR_BGRA2BGR)
    if box:
        x, y, w, h = box.x, box.y, box.width, box.height
        color = (0, 230, 0) if matched else (0, 0, 255)  # BGR: Green / Red
        cv2.rectangle(annotated, (x, y), (x + w, y + h), color, 2)
        label = f"Score: {confidence:.3f}"
        cv2.putText(annotated, label, (x, max(18, y - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.55, color, 2)
        if target_point:
            tx, ty = target_point
            cv2.drawMarker(annotated, (tx, ty), (0, 255, 255), markerType=cv2.MARKER_CROSS, markerSize=16, thickness=2)
            cv2.circle(annotated, (tx, ty), 4, (0, 0, 255), -1)
    return annotated
