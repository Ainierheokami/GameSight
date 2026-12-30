import io
import logging
import sys
import time
from threading import Event

from gamesight.web import console


class Window(io.StringIO):
    """选着字的时候写不进去的窗口。"""

    def __init__(self) -> None:
        super().__init__()
        self.free = Event()
        self.free.set()

    def write(self, text: str) -> int:
        self.free.wait(10)
        return super().write(text)


def test_selecting_text_does_not_block_the_service_and_nothing_is_lost(monkeypatch) -> None:
    window = Window()
    handler = logging.StreamHandler(window)
    log = logging.getLogger("console-test")
    log.addHandler(handler)
    log.propagate = False
    monkeypatch.setattr(sys, "stdout", window)
    monkeypatch.setattr(sys, "stderr", window)
    printer = console.Printer()
    console.queue_output(printer)

    window.free.clear()
    started = time.monotonic()
    print("一")
    print("二", file=sys.stderr)
    log.warning("三")
    assert time.monotonic() - started < 1 and window.getvalue() == ""

    window.free.set()
    printer.finish()
    assert window.getvalue().split() == ["一", "二", "三"]
    log.removeHandler(handler)


def test_forgotten_selection_is_cancelled() -> None:
    window = Window()
    printer = console.Printer(window.free.set, forgotten=0.2)
    window.free.clear()
    printer.put(window, "字")
    assert window.free.wait(3)


def test_exit_cancels_the_selection() -> None:
    window = Window()
    printer = console.Printer(window.free.set)
    window.free.clear()
    printer.put(window, "字")
    printer.finish()
    assert window.getvalue() == "字"


def test_only_the_oldest_output_is_dropped(monkeypatch) -> None:
    monkeypatch.setattr(console, "KEEP", 3)
    window = Window()
    printer = console.Printer()
    window.free.clear()
    printer.put(window, "头 ")
    time.sleep(0.1)
    for index in range(5):
        printer.put(window, f"{index} ")
    window.free.set()
    printer.finish()
    assert "2 段" in window.getvalue() and window.getvalue().endswith("2 3 4 ")
