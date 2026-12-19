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


def test_window_matches_is_exact_and_does_not_trust_titles_of_other_programs() -> None:
    from gamesight.window_match import window_matches

    assert window_matches("Games.exe", "鹰角启动器", process_name="games.exe")
    assert not window_matches("gamesperf.exe", "GamesPerf", process_name="games.exe")
    # 浏览器标签页标题里有游戏名，不是游戏
    assert not window_matches("vivaldi.exe", "终末地 攻略", process_name="endfield.exe", window_title="终末地")
    # 读不到所属进程、或没给进程名时才看标题
    assert window_matches(None, "终末地", process_name="endfield.exe", window_title="终末地")
    assert window_matches("demo.exe", "终末地", window_title="终末地")
