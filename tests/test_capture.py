import sys
import time

import numpy as np
import pytest
from PIL import Image
from types import SimpleNamespace

from gamesight.core import capture, window_capture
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


_FAKE_WORKER = """
import os, sys, time
import numpy as np
from gamesight.core.capture_worker import FrameWriter, send
marker, mode = sys.argv[1], sys.argv[2]
first = not os.path.exists(marker)
open(marker, "a").write("x")
writer = FrameWriter()
writer.publish(np.full((2, 3, 4), 1 if first else 2, np.uint8))
if mode == "grow":
    time.sleep(0.5)
    writer.publish(np.full((5, 7, 4), 9, np.uint8))
elif mode == "always" or first:
    time.sleep(0.3)
    os._exit(3)
sys.stdin.buffer.read()
"""


def _fake_capture(monkeypatch, tmp_path, mode: str) -> WindowGraphicsCapture:
    script = tmp_path / "worker.py"
    script.write_text(_FAKE_WORKER, encoding="utf-8")
    monkeypatch.setattr(window_capture, "_window_exists", lambda _hwnd: True)
    # 假崩溃不要写进真实日志
    monkeypatch.setattr(window_capture, "log_service", SimpleNamespace(warn=lambda *_a: None, error=lambda *_a: None))
    monkeypatch.setattr(
        window_capture, "_worker_command", lambda *_a: [sys.executable, str(script), str(tmp_path / "runs"), mode]
    )
    return WindowGraphicsCapture(1)


def _wait(check, seconds: float = 15.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.02)
    return False


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_capture_worker_crash_is_restarted(monkeypatch, tmp_path) -> None:
    session = _fake_capture(monkeypatch, tmp_path, "once")
    try:
        frame = session.grab(15)
        assert frame.shape == (2, 3, 3) and frame[0, 0, 0] == 1
        assert not frame.flags.writeable and session.grab() is frame
        assert _wait(lambda: session.grab(15)[0, 0, 0] == 2)  # 崩溃后自动接上，且不返回旧画面
        assert not session.closed
    finally:
        session.close()
    assert session.closed and session._process.poll() is not None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_capture_worker_that_keeps_crashing_gives_up(monkeypatch, tmp_path) -> None:
    session = _fake_capture(monkeypatch, tmp_path, "always")
    assert _wait(lambda: session.closed, 30)
    assert len((tmp_path / "runs").read_text()) == 4
    with pytest.raises(RuntimeError):
        session.grab()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_capture_follows_a_window_that_grows(monkeypatch, tmp_path) -> None:
    session = _fake_capture(monkeypatch, tmp_path, "grow")
    try:
        assert session.grab(15).shape == (2, 3, 3)
        assert _wait(lambda: session.grab(5).shape == (5, 7, 3))
        assert session.grab().max() == session.grab().min() == 9
    finally:
        session.close()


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
