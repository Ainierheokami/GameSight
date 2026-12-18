from types import SimpleNamespace

from gamesight.input import sendinput


def test_absolute_move_uses_live_virtual_desktop_with_negative_origin(monkeypatch) -> None:
    metrics = {76: -1920, 77: -200, 78: 4480, 79: 1640}
    fake_user32 = SimpleNamespace(
        SendInput=lambda *_args: 1,
        GetSystemMetrics=lambda index: metrics[index],
    )
    monkeypatch.setattr(sendinput.ctypes, "windll", SimpleNamespace(user32=fake_user32))
    controller = sendinput.SendInputController()
    sent = []
    monkeypatch.setattr(controller, "_send_one", sent.append)

    controller.move_to(-960, 620)

    mouse = sent[0].union.mi
    assert mouse.dx == round(960 * 65535 / 4479)
    assert mouse.dy == round(820 * 65535 / 1639)
    assert mouse.dwFlags == (
        sendinput._MOUSE_MOVE | sendinput._MOUSE_ABSOLUTE | sendinput._MOUSE_VIRTUAL_DESK
    )


def test_relative_move_uses_mouse_move_without_absolute_and_splits_steps(monkeypatch) -> None:
    fake_user32 = SimpleNamespace(SendInput=lambda *_args: 1)
    monkeypatch.setattr(sendinput.ctypes, "windll", SimpleNamespace(user32=fake_user32))
    controller = sendinput.SendInputController()
    sent = []
    monkeypatch.setattr(controller, "_send_one", sent.append)

    controller.move_relative(10, -7, steps=3, interval_seconds=0.0)

    deltas = [(item.union.mi.dx, item.union.mi.dy, item.union.mi.dwFlags) for item in sent]
    assert sum(dx for dx, _, _ in deltas) == 10
    assert sum(dy for _, dy, _ in deltas) == -7
    assert all(flags == sendinput._MOUSE_MOVE for _, _, flags in deltas)
