"""脚本步骤 auto_chess：把对局流程接到脚本运行器上（取画面、键鼠、求助、报告）。"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
import time
from typing import Any

import numpy as np

from gamesight.autochess.guides import GuideStore
from gamesight.autochess.memory import MatchMemory
from gamesight.autochess.perception import Look, Perception
from gamesight.autochess.profile import load_profile, profile_dir
from gamesight.autochess.session import ChessSession, ChessStuck, LookAgain, Options, Stopped
from gamesight.core.logging_service import log_service
from gamesight.core.managed import NotManagedError
from gamesight.input.quiet import InputAbandoned, InputCancelled, InputInterrupted, InputWaitTimeout
from gamesight.vision.screens import forbidden_screen, parse_rules, recognize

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

    def outside(self, look: Look) -> str:
        """游戏自己的 screens.json 里认出标题或大世界，就是已经不在这个玩法里了。"""

        rule = recognize(self._rules, look.lines, look.size)
        return {"title": "title", "starting": "title", "world": "left"}.get(rule.id, "") if rule else ""

    def metric(self, key: str, label: str, value: Any, unit: str = "") -> None:
        self._runner.add_metric(key, label, value, unit, "自走棋")

    def ask(self, reason: str) -> str:
        from gamesight.core.script_runner import SkipScriptException

        answer = self._runner.ask_for_help(reason, step="auto_chess", game=self._game, stop_event=self._stop)
        if answer == "skip_script":
            raise SkipScriptException(reason)
        return answer

    def ask_choice(self, reason: str, options: list[str], seconds: float) -> tuple[str, int, str, str]:
        return self._runner.ask_choice(
            reason, options, seconds=seconds, step="auto_chess", game=self._game, stop_event=self._stop
        )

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
        except NotManagedError as error:  # 别的窗口正好挡在上面，没有点下去
            raise LookAgain(str(error)) from error
        except InputCancelled as error:
            raise Stopped from error
        except InputWaitTimeout as error:
            raise ChessStuck(str(error) or "一直等不到用户停手", expected=True) from error

    def click(self, x: int, y: int, reason: str) -> None:
        with self._input(reason) as controller:
            controller.move_to(*self._runner._resolve_screen_point(x, y, self._game))
            time.sleep(0.06)
            self._runner._track_mouse_down("left", controller)
            try:
                time.sleep(0.06)
            finally:
                self._runner._track_mouse_up("left", controller)

    def drag(self, start: tuple[int, int], end: tuple[int, int], reason: str) -> None:
        with self._input(reason) as controller:
            self._runner._drag([*start, *end], _DRAG_SECONDS, controller, self._game, self._stop)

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


def chess_place(workspace_dir: Path, game_id: str, lines: list[Any], size: tuple[int, int], name: str = "") -> str:
    """整张画面的文字说明在自走棋的哪里：match 对局中，lobby 主界面，modes 选模式，difficulty 准备开始；都不是返回空。"""

    try:
        ui = load_profile(profile_dir(workspace_dir, game_id, name)).ui
    except (OSError, ValueError):
        return ""
    ready = {str(item["id"]) for item in ui["screens"] if item.get("calibrated") or item["id"] == "result"}
    rule = recognize([rule for rule in parse_rules(ui) if rule.id in ready], lines, size)
    if rule is None or rule.kind == "stop" or rule.id in {"reward", "loading", "network", "season"}:
        return ""
    return {"lobby": "lobby", "modes": "modes", "mode_rules": "modes", "difficulty": "difficulty"}.get(rule.id, "match")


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
        difficulty=int(number("difficulty", 0)),
        mode=params.get("mode", "").strip().lower(),
        choices=params.get("choices", "").strip().lower() or "hybrid",
        ask_seconds=number("ask_seconds", 240),
        unfinished=params.get("unfinished", "").strip().lower() or "continue",
        skip_if_full=None if params.get("skip_if_full", "").strip().lower() in {"", "auto"} else _flag(params, "skip_if_full", True),
    )
    if options.unfinished not in {"continue", "stop"}:
        raise ValueError("auto_chess 的 unfinished 只能是 continue 或 stop")
    if options.choices not in {"hybrid", "auto", "agent"}:
        raise ValueError("auto_chess 的 choices 只能是 hybrid、auto 或 agent")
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
    options, action = _options(params), params.get("action", "").strip().lower() or "play"
    if action not in {"play", "leave"}:
        raise ValueError("auto_chess 的 action 只能是 play 或 leave")
    name = params.get("profile", "").strip()
    profile = load_profile(profile_dir(Path(paths.workspace_dir), game_id, name))
    saved = Path(paths.var_dir) / "autochess" / game_id
    guides = GuideStore(saved / f"{name or 'default'}-guides.json")
    memory = MatchMemory.load(saved / f"{name or 'default'}-match.json", str(profile.rules.get("season") or ""))
    see = Perception(profile, lang=str(getattr(game, "ocr_lang", "") or ""), trial=_flag(params, "trial", False))
    device = RunnerDevice(runner, game, stop_event, runner._screen_rules(game), depth, max_depth)
    session = ChessSession(profile, device, see, options, guides, memory)
    what = f"打 {options.runs} 局" if action == "play" else "存进度退出对局"
    log_service.info("SCRIPT", f"♟️ 开始自走棋：{what}" + ("（试运行）" if see.trial else ""))
    try:
        if action == "leave":
            if not session.leave():
                raise ChessStuck("没能退到选模式的页面")
            return True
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
