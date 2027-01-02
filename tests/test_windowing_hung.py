from types import SimpleNamespace

from gamesight.windowing import window_hung


def _user32(flagged: bool, replies: bool):
    asked: list[int] = []
    return asked, SimpleNamespace(
        IsHungAppWindow=lambda _hwnd: flagged,
        SendMessageTimeoutW=lambda hwnd, *_args: asked.append(hwnd) or int(replies),
    )


def test_window_marked_by_system_but_still_answering_is_not_hung() -> None:
    assert window_hung(5, _user32(flagged=True, replies=True)[1]) is False
    assert window_hung(5, _user32(flagged=True, replies=False)[1]) is True


def test_healthy_window_is_not_asked() -> None:
    asked, user32 = _user32(flagged=False, replies=False)
    assert window_hung(5, user32) is False
    assert window_hung(None, user32) is False
    assert asked == []
