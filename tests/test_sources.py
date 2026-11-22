from gamesight.capture.sources import CaptureManager, CaptureSource
from gamesight.core.contracts import Rect
def test_capture_source_serializes_bounds():
    source=CaptureSource("region:1","region","区域",Rect(1,2,3,4))
    assert source.json()["bounds"] == {"x":1,"y":2,"width":3,"height":4}
def test_manager_has_no_selection_initially(): assert CaptureManager().selected is None


def test_clear_forgets_selected_source() -> None:
    manager = CaptureManager()
    manager._selected = CaptureSource("test", "monitor", "Test", Rect(0, 0, 1, 1))

    manager.clear()

    assert manager.selected is None


def test_auto_select_matches_process_without_manual_source_selection(monkeypatch) -> None:
    manager = CaptureManager()
    source = CaptureSource(
        "window:42",
        "window",
        "Demo",
        Rect(0, 0, 800, 600),
        hwnd=42,
        process_name="demo.exe",
    )
    monkeypatch.setattr(manager, "sources", lambda: [source])
    monkeypatch.setattr(manager, "select", lambda source_id: source if source_id == source.id else None)

    selected = manager.auto_select(process_name="demo.exe")

    assert selected is source


def test_auto_select_polls_until_window_appears(monkeypatch) -> None:
    manager = CaptureManager()
    source = CaptureSource("window:42", "window", "Demo", Rect(0, 0, 800, 600), hwnd=42, process_name="demo.exe")
    calls = 0

    def sources():
        nonlocal calls
        calls += 1
        return [] if calls == 1 else [source]

    monkeypatch.setattr(manager, "sources", sources)
    monkeypatch.setattr(manager, "select", lambda source_id: source)

    selected = manager.auto_select(process_name="demo.exe", timeout=0.2, poll_interval=0.01)

    assert selected is source
    assert calls >= 2
