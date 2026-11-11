import numpy as np
from PIL import Image
from types import SimpleNamespace

from gamesight.core import capture
from gamesight.core.window_capture import WindowGraphicsCapture
from gamesight.capture import sources as capture_sources


def test_default_capture_reuses_backend(monkeypatch) -> None:
    created = 0

    class CaptureStub:
        def __init__(self) -> None:
            nonlocal created
            created += 1

    monkeypatch.setattr(capture.sys, "platform", "test")
    monkeypatch.setattr(capture, "PillowCapture", CaptureStub)
    capture.default_capture.cache_clear()
    try:
        assert capture.default_capture() is capture.default_capture()
        assert created == 1
    finally:
        capture.default_capture.cache_clear()


def test_window_grab_returns_shared_read_only_latest_frame() -> None:
    frame = np.zeros((2, 3, 3), dtype=np.uint8)
    frame.setflags(write=False)
    window_capture = WindowGraphicsCapture.__new__(WindowGraphicsCapture)
    window_capture._frame = frame
    window_capture._frame_ready = __import__("threading").Event()
    window_capture._frame_ready.set()
    window_capture._closed = __import__("threading").Event()
    window_capture._lock = __import__("threading").Lock()

    grabbed = window_capture.grab()

    assert grabbed is frame
    assert not grabbed.flags.writeable


def test_pillow_capture_returns_bgr_frames(monkeypatch) -> None:
    rgb = np.array([[[10, 20, 30]]], dtype=np.uint8)
    monkeypatch.setattr(capture.ImageGrab, "grab", lambda **_kwargs: Image.fromarray(rgb))

    frame = capture.PillowCapture().grab()

    assert frame.tolist() == [[[30, 20, 10]]]


def test_window_capture_fallback_does_not_claim_window_coordinates(monkeypatch) -> None:
    manager = capture_sources.CaptureManager()
    manager._selected = capture_sources.CaptureSource(
        "window:123", "window", "Game", capture.Rect(10, 20, 100, 80), hwnd=123
    )
    manager._window_capture = SimpleNamespace(
        closed=False,
        grab=lambda _timeout=1.0: (_ for _ in ()).throw(RuntimeError("WGC unavailable")),
    )
    desktop = np.zeros((80, 100, 3), dtype=np.uint8)
    monkeypatch.setattr(capture_sources, "capture_screen", lambda: desktop)

    frame, source = manager.latest_frame_with_source()

    assert frame is desktop
    assert source is None
