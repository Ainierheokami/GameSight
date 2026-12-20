from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from gamesight.capture import live
from gamesight.web import app as web_app


class FakeCapture:
    opened: list["FakeCapture"] = []

    def __init__(self, hwnd: int, _fps: int) -> None:
        self.hwnd = hwnd
        self.closed = False
        FakeCapture.opened.append(self)

    def grab(self, _timeout: float = 1.0) -> np.ndarray:
        if self.closed:
            raise RuntimeError("closed")
        return np.full((1080, 1920, 3), self.hwnd, np.uint8)

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def viewer(monkeypatch):
    clock = [100.0]
    FakeCapture.opened = []
    monkeypatch.setattr(live, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda _s: None))
    monkeypatch.setattr(live, "Thread", lambda **_kw: SimpleNamespace(start=lambda: None))
    return SimpleNamespace(view=live.LiveViewer(FakeCapture), clock=clock)


def test_sessions_are_shared_and_closed_when_nobody_watches(viewer) -> None:
    viewer.view.grab(1)
    viewer.view.grab(2)
    viewer.clock[0] += 8
    viewer.view.grab(2)
    assert len(FakeCapture.opened) == 2
    viewer.clock[0] += 4
    assert viewer.view._close_idle() is True
    assert [item.closed for item in FakeCapture.opened] == [True, False]
    viewer.clock[0] += 20
    assert viewer.view._close_idle() is False


def test_ended_session_is_reopened_but_not_on_every_poll(viewer) -> None:
    viewer.view.grab(1)
    FakeCapture.opened[0].closed = True
    for _ in range(3):
        with pytest.raises(RuntimeError):
            viewer.view.grab(1)
    assert len(FakeCapture.opened) == 1
    viewer.clock[0] += 4
    viewer.view.grab(1)
    assert len(FakeCapture.opened) == 2


def test_live_frame_endpoint_sizes_and_reuses_the_bound_window(monkeypatch) -> None:
    import cv2

    client = TestClient(web_app.app, base_url="http://127.0.0.1:8787")
    monkeypatch.setattr(web_app, "live_viewer", live.LiveViewer(FakeCapture))
    monkeypatch.setattr(web_app, "_window_exists", lambda hwnd: hwnd != 404)
    monkeypatch.setattr(web_app, "programs", SimpleNamespace(owns_hwnd=lambda hwnd: hwnd != 66))
    assert client.get("/api/live/66/frame").status_code == 403
    FakeCapture.opened = []

    def size(url: str) -> tuple[int, int]:
        response = client.get(url)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        return cv2.imdecode(np.frombuffer(response.content, np.uint8), cv2.IMREAD_COLOR).shape[:2]

    assert size("/api/live/7/frame?width=320") == (180, 320)
    assert size("/api/live/7/frame") == (720, 1280)
    assert len(FakeCapture.opened) == 1
    assert client.get("/api/live/404/frame").status_code == 404

    monkeypatch.setattr(web_app.capture_manager, "_selected", SimpleNamespace(hwnd=9))
    monkeypatch.setattr(web_app.capture_manager, "grab", lambda timeout=1.0: np.zeros((540, 960, 3), np.uint8))
    assert size("/api/live/9/frame") == (540, 960)
    assert len(FakeCapture.opened) == 1
