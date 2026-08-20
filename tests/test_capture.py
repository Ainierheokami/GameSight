import numpy as np

from gamesight.core import capture
from gamesight.core.window_capture import WindowGraphicsCapture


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
