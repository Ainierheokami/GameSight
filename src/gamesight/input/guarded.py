"""只往已添加的游戏里发键鼠。"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from gamesight.core.managed import ManagedPrograms, NotManagedError
from gamesight.input.contracts import InputController

_FOCUS_WAIT_SECONDS = 0.6


class GuardedInputController:
    """每次按下之前看一眼前台；不是游戏就先试着切回去，切不回去就报错，不把按键打进别的窗口。

    松开按键和鼠标不检查：已经按下的必须能松开。
    """

    def __init__(
        self,
        inner: InputController,
        programs: ManagedPrograms,
        refocus: Callable[[], Any] | None = None,
    ) -> None:
        self._inner = inner
        self._programs = programs
        self._refocus = refocus

    def _require_game_in_front(self) -> None:
        if self._programs.foreground_is_managed():
            return
        if self._refocus is not None:
            self._refocus()
        deadline = time.monotonic() + _FOCUS_WAIT_SECONDS
        while not self._programs.foreground_is_managed():
            if time.monotonic() >= deadline:
                raise NotManagedError("当前在最前面的不是已添加的游戏，没有发送键鼠操作。请确认游戏已打开且能切到前台。")
            time.sleep(0.03)

    def _require_cursor_on_game(self) -> None:
        self._require_game_in_front()
        if not self._programs.cursor_is_on_managed():
            raise NotManagedError("鼠标所在的位置不是已添加的游戏窗口，没有点击。")

    def key_down(self, scan_code: int) -> None:
        self._require_game_in_front()
        self._inner.key_down(scan_code)

    def key_up(self, scan_code: int) -> None:
        self._inner.key_up(scan_code)

    def type_text(self, text: str) -> None:
        for char in text:
            self._require_game_in_front()
            self._inner.type_text(char)  # type: ignore[attr-defined]

    def move_to(self, x: int, y: int) -> None:
        self._require_game_in_front()
        self._inner.move_to(x, y)

    def move_relative(self, dx: int, dy: int, *, steps: int = 1, interval_seconds: float = 0.0) -> None:
        self._require_game_in_front()
        self._inner.move_relative(dx, dy, steps=steps, interval_seconds=interval_seconds)  # type: ignore[attr-defined]

    def mouse_down(self, button: str) -> None:
        self._require_cursor_on_game()
        self._inner.mouse_down(button)

    def mouse_up(self, button: str) -> None:
        self._inner.mouse_up(button)

    def scroll(self, dx: int, dy: int) -> None:
        self._require_cursor_on_game()
        self._inner.scroll(dx, dy)
