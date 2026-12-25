"""脚本步骤 auto_chess：把对局流程接到脚本运行器上（取画面、键鼠、求助、报告）。"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
import time
from typing import Any

import numpy as np

from gamesight.autochess.perception import Look, Perception
from gamesight.autochess.profile import load_profile, profile_dir
from gamesight.autochess.session import ChessSession, ChessStuck, LookAgain, Options, Stopped
from gamesight.core.logging_service import log_service
from gamesight.input.quiet import InputAbandoned, InputCancelled, InputInterrupted, InputWaitTimeout
from gamesight.vision.screens import forbidden_screen

_STALE_SECONDS = 1.0  # 等用户让出键鼠超过这么久，之前认出的位置就不算数了
_DRAG_SECONDS = 0.5


class RunnerDevice:
    """键鼠都在 ``runner.input_session`` 里发；看画面和等待不进去，不占焦点。"""

    def __init__(self, runner: Any, game: Any | None, stop_event: Any, rules: list[Any], depth: int, max_depth: int) -> None:
        self._runner = runner
        self._game = game
        self._stop = stop_event
        self._rules = rules
        self._depth = depth
        self._max_depth = max_depth

    def frame(self) -> np.ndarray:
        return self._runner._latest_match_frame()[0]

    def clock(self) -> float:
        return self._runner._active_clock()

    def wait(self, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while self._runner._wait_if_paused(self._stop):
            left = deadline - time.monotonic()
            if left <= 0:
                return True
            time.sleep(min(0.1, left))
        return False

    def forbidden(self, look: Look) -> str:
        rule = forbidden_screen(self._rules, look.lines, look.size)
        return rule.name if rule else ""

    def metric(self, key: str, label: str, value: Any, unit: str = "") -> None:
        self._runner.add_metric(key, label, value, unit, "自走棋")

    def ask(self, reason: str) -> str:
        from gamesight.core.script_runner import SkipScriptException

        answer = self._runner.ask_for_help(reason, step="auto_chess", game=self._game, stop_event=self._stop)
        if answer == "skip_script":
            raise SkipScriptException(reason)
        return answer

    @contextmanager
    def _input(self, reason: str) -> Iterator[Any]:
        """用户动了键鼠就作废这一步，由流程重新看画面再决定，不原样重发。"""

        try:
            with self._runner.input_session(kind="tap", reason=reason or "自走棋", stop_event=self._stop) as session:
                if session.waited > _STALE_SECONDS:
                    raise LookAgain("等用户停手期间画面可能变了")
                yield self._runner._get_controller()
        except (InputInterrupted, InputAbandoned) as error:
            raise LookAgain(str(error)) from error
        except InputCancelled as error:
            raise Stopped from error
        except InputWaitTimeout as error:
            raise ChessStuck(str(error) or "一直等不到用户停手", expected=True) from error

    def _to_screen(self, point: tuple[float, float]) -> tuple[int, int]:
        return self._runner._resolve_screen_point(round(point[0]), round(point[1]), self._game)

    def click(self, x: int, y: int, reason: str) -> None:
        with self._input(reason) as controller:
            controller.move_to(*self._to_screen((x, y)))
            time.sleep(0.06)
            self._hold(controller, lambda: time.sleep(0.06))

    def _hold(self, controller: Any, while_down: Any) -> None:
        self._runner._track_mouse_down("left", controller)
        try:
            while_down()
        finally:
            self._runner._track_mouse_up("left", controller)

    def drag(self, start: tuple[int, int], end: tuple[int, int], reason: str) -> None:
        moves = 16

        def move() -> None:
            time.sleep(0.12)
            for index in range(1, moves + 1):
                if self._stop.is_set():
                    raise Stopped
                part = index / moves
                controller.move_to(*self._to_screen(tuple(a + (b - a) * part for a, b in zip(start, end, strict=True))))
                time.sleep(_DRAG_SECONDS / moves)
            time.sleep(0.12)

        with self._input(reason) as controller:
            controller.move_to(*self._to_screen(start))
            time.sleep(0.08)
            self._hold(controller, move)

    def key(self, name: str, reason: str) -> None:
        log_service.info("SCRIPT", f"♟️ {reason}（{name}）")
        self.steps([f'press_scan_codes(scan_code="{name}")'])

    def steps(self, steps: Iterable[str]) -> None:
        for step in steps:
            done = self._runner.execute_step(
                step, game=self._game, stop_event=self._stop, depth=self._depth + 1, max_depth=self._max_depth
            )
            if not done:
                raise Stopped


def _flag(params: dict[str, str], name: str, default: bool) -> bool:
    value = params.get(name, "").strip().lower()
    return default if not value else value in {"true", "1", "yes"}


def _options(params: dict[str, str]) -> Options:
    def number(name: str, default: float) -> float:
        value = params.get(name, "").strip()
        try:
            result = float(value) if value else default
        except ValueError:
            raise ValueError(f"auto_chess 的 {name} 要写数字，现在是「{value}」") from None
        if not 0 <= result < 100000:
            raise ValueError(f"auto_chess 的 {name} 不能是 {value}")
        return result

    options = Options(
        runs=max(1, int(number("runs", 1))),
        max_rounds=int(number("max_rounds", 0)),
        max_minutes=number("max_minutes", 0),
        difficulty=params.get("difficulty", "").strip(),
        mode=params.get("mode", "").strip().lower(),
        choices=params.get("choices", "").strip().lower() or "auto",
        skip_if_full=_flag(params, "skip_if_full", True),
    )
    if options.mode not in {"", "standard", "overclock"}:
        raise ValueError("auto_chess 的 mode 只能是 standard、overclock 或留空")
    if options.choices not in {"auto", "agent"}:
        raise ValueError("auto_chess 的 choices 只能是 auto 或 agent")
    return options


def execute_auto_chess(
    runner: Any, params: dict[str, str], *, game: Any | None, stop_event: Any, depth: int = 0, max_depth: int = 10
) -> bool:
    """返回 False 表示被用户停止。求助在里面已经问过，外层不会再问一次。"""

    game_id = str(getattr(game, "id", "") or "")
    if not game_id:
        raise ValueError("auto_chess 需要关联游戏档案")
    paths = getattr(runner._profile_registry, "paths", None)
    if paths is None:
        from gamesight.storage import app_paths as paths
    options = _options(params)
    profile = load_profile(profile_dir(Path(paths.workspace_dir), game_id, params.get("profile", "").strip()))
    see = Perception(profile, lang=str(getattr(game, "ocr_lang", "") or ""), trial=_flag(params, "trial", False))
    device = RunnerDevice(runner, game, stop_event, runner._screen_rules(game), depth, max_depth)
    session = ChessSession(profile, device, see, options)
    log_service.info("SCRIPT", f"♟️ 开始自走棋：打 {options.runs} 局" + ("（试运行）" if see.trial else ""))
    try:
        summary = session.run()
    except Stopped:
        return False
    except ChessStuck as error:
        if error.limit:
            log_service.warn("SCRIPT", f"♟️ {error}")
            return True
        policy = "abort" if error.aborted else params.get("on_failure", "")
        detail = {"error_screenshot": runner._capture_error_snapshot()}
        return runner._handle_step_failure(policy, str(error), detail, expected=error.expected)
    log_service.info("SCRIPT", f"♟️ 自走棋结束：打完 {summary.games} 局，通关 {summary.wins} 局。{summary.note}")
    return True
