"""启动窗口的输出：在窗口里选中文字时，只停显示，不停服务。

选中文字期间，系统会挂住所有往这个窗口写字的调用。日志如果由干活的线程直接写，整个服务就跟着卡住，
所以改成先放进队列，由单独的线程去写；这样「快速编辑」（鼠标选字、右键复制）可以一直开着。
"""

from __future__ import annotations

import atexit
import logging
import sys
import time
from collections import deque
from threading import Condition, Thread
from typing import Any, Callable

KEEP = 5000  # 停显示期间最多攒这么多段，再多就丢最早的
FORGOTTEN_SECONDS = 120.0  # 选中后忘了取消，过这么久替用户取消，免得服务重启时卡在窗口上


class Printer:
    """按先后把文字写到各自的输出上；写不动时只有它自己的线程在等。"""

    def __init__(self, cancel_selection: Callable[[], None] = lambda: None, *, forgotten: float = FORGOTTEN_SECONDS) -> None:
        self._cancel_selection = cancel_selection
        self._forgotten = forgotten
        self._waiting: deque[tuple[Any, str]] = deque()
        self._dropped = 0
        self._writing_since: float | None = None
        self._changed = Condition()
        Thread(target=self._write, name="gamesight-console", daemon=True).start()
        Thread(target=self._watch, name="gamesight-console-watch", daemon=True).start()

    def put(self, stream: Any, text: str) -> None:
        with self._changed:
            if len(self._waiting) >= KEEP:
                self._waiting.popleft()
                self._dropped += 1
            self._waiting.append((stream, text))
            self._changed.notify_all()

    def finish(self, timeout: float = 1.0) -> None:
        """退出前把剩下的写完；还选着字就先取消，最多等 timeout 秒。"""
        with self._changed:
            if self._changed.wait_for(self._idle, timeout / 2):
                return
        self._cancel_selection()
        with self._changed:
            self._changed.wait_for(self._idle, timeout / 2)

    def _idle(self) -> bool:
        return not self._waiting and self._writing_since is None

    def _write(self) -> None:
        while True:
            with self._changed:
                self._changed.wait_for(lambda: self._waiting)
                stream, text = self._waiting.popleft()
                if self._dropped:
                    text = f"\n…… 窗口停着的时候有 {self._dropped} 段输出没显示 ……\n{text}"
                    self._dropped = 0
                self._writing_since = time.monotonic()
            try:
                stream.write(text)
                stream.flush()
            except Exception:  # 窗口没了、字符写不出来，都不该影响服务
                pass
            with self._changed:
                self._writing_since = None
                self._changed.notify_all()

    def _watch(self) -> None:
        while True:
            time.sleep(min(5.0, self._forgotten / 4))
            since = self._writing_since
            if since is not None and time.monotonic() - since > self._forgotten:
                self._cancel_selection()


class QueuedStream:
    """代替 sys.stdout / sys.stderr：写就是放进队列，其余的照原来的。"""

    def __init__(self, stream: Any, printer: Printer) -> None:
        self._stream = stream
        self._printer = printer

    def write(self, text: str) -> int:
        if text:
            self._printer.put(self._stream, text)
        return len(text)

    def writelines(self, lines: Any) -> None:
        self.write("".join(lines))

    def flush(self) -> None:
        pass  # 每段写完都会刷新

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def _selection_canceller() -> Callable[[], None]:
    """给启动窗口发一个 Esc 取消选中。窗口句柄要先取好：选着字的时候再去问会一起卡住。"""
    import ctypes

    ctypes.windll.kernel32.GetConsoleWindow.restype = ctypes.c_void_p
    window = ctypes.c_void_p(ctypes.windll.kernel32.GetConsoleWindow())

    def cancel() -> None:
        ctypes.windll.user32.PostMessageW(window, 0x0100, 0x1B, 0)  # WM_KEYDOWN, VK_ESCAPE

    return cancel


def _allow_selecting() -> None:
    """打开「快速编辑」。旧版关掉过它，设置会留在窗口上，所以要明确打开。"""
    import ctypes

    kernel32, mode = ctypes.windll.kernel32, ctypes.c_uint32()
    kernel32.GetStdHandle.restype = ctypes.c_void_p
    handle = ctypes.c_void_p(kernel32.GetStdHandle(-10))  # STD_INPUT_HANDLE
    if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
        kernel32.SetConsoleMode(handle, mode.value | 0x0080 | 0x0040)  # EXTENDED_FLAGS | QUICK_EDIT_MODE


def queue_output(printer: Printer) -> None:
    replaced = {}
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if stream is not None:
            replaced[id(stream)] = QueuedStream(stream, printer)
            setattr(sys, name, replaced[id(stream)])
    # 导入时就建好的日志处理器拿的还是原来的输出，一并换掉
    loggers = [logging.getLogger(), *logging.Logger.manager.loggerDict.values()]
    for handler in {h for logger in loggers for h in getattr(logger, "handlers", ())}:
        if isinstance(handler, logging.StreamHandler) and id(handler.stream) in replaced:
            handler.stream = replaced[id(handler.stream)]


def keep_running_while_selecting() -> None:
    """只给独占一个窗口的服务用。输出没接在窗口上时什么都不改。"""
    if sys.platform != "win32" or sys.stdout is None or not sys.stdout.isatty():
        return
    printer = Printer(_selection_canceller())
    queue_output(printer)
    atexit.register(printer.finish)
    _allow_selecting()
