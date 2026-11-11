"""Screenshot capture primitives independent of a specific game."""

from __future__ import annotations

import sys
from functools import lru_cache
from threading import Lock
from typing import Protocol

import numpy as np
from PIL import ImageGrab

from gamesight.core.contracts import Rect


class CaptureError(RuntimeError):
    """Raised when the operating system cannot provide a screenshot."""


class FrameCapture(Protocol):
    def grab(self, region: Rect | None = None) -> np.ndarray: ...


class PillowCapture:
    """Compatibility fallback for environments where DXcam cannot run."""

    def grab(self, region: Rect | None = None) -> np.ndarray:
        bbox = None if region is None else (region.x, region.y, region.x + region.width, region.y + region.height)
        try:
            # Keep every capture backend on the same BGR contract. OpenCV
            # template matching and JPEG/PNG encoding consume BGR frames;
            # returning Pillow's native RGB order makes colored templates
            # score incorrectly whenever DXcam is unavailable.
            rgb = np.asarray(ImageGrab.grab(bbox=bbox, all_screens=True).convert("RGB"))
            return rgb[:, :, ::-1].copy()
        except OSError as error:
            raise CaptureError("Unable to capture the desktop. Check that a graphical session is active.") from error


class DxcamCapture:
    """Windows Desktop Duplication capture returning BGR NumPy frames."""

    def __init__(self, *, output_index: int = 0, backend: str = "dxgi") -> None:
        if sys.platform != "win32":
            raise CaptureError("DXcam capture is available on Windows only.")
        import dxcam

        self._camera = dxcam.create(device_idx=0, output_idx=output_index, output_color="BGR", backend=backend)
        self._lock = Lock()

    def grab(self, region: Rect | None = None) -> np.ndarray:
        bounds = None if region is None else (region.x, region.y, region.x + region.width, region.y + region.height)
        # DXcam owns a persistent Desktop Duplication session. Serialize access
        # because FastAPI may run preview requests on multiple worker threads.
        with self._lock:
            frame = self._camera.grab(region=bounds, new_frame_only=False)
        if frame is None:
            raise CaptureError("DXcam returned no frame.")
        return frame


@lru_cache(maxsize=1)
def default_capture() -> FrameCapture:
    """Use GPU-backed capture where available, falling back safely elsewhere."""

    if sys.platform == "win32":
        try:
            return DxcamCapture()
        except Exception:
            pass
    return PillowCapture()


def capture_screen(region: Rect | None = None, *, all_screens: bool = False) -> np.ndarray:
    """Capture the desktop, or a pixel region, as a BGR NumPy image.

    On Windows, ``all_screens=True`` captures the complete virtual desktop.
    ``region`` always uses absolute desktop pixels.
    """

    del all_screens
    return default_capture().grab(region)
