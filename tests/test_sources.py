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
