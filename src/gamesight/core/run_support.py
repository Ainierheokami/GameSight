"""ScriptRunner 的运行报告和求助部分：每次运行记一份报告，步骤失败时停下来等人处理。

单独放一个文件，执行步骤的代码里只留很小的接入点。
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from typing import Any

from gamesight.core.assist import (
    MAX_TIMEOUT_SECONDS,
    MIN_TIMEOUT_SECONDS,
    AssistDesk,
    AssistRequest,
    AssistSession,
)
from gamesight.core import view_only
from gamesight.core.logging_service import log_service
from gamesight.core.run_reports import RunOptions, RunRecorder, new_run_id, run_reports

# 条件不成立是它们的正常结果，不算失败
_BRANCH_KINDS = {"if_text", "if_not_text", "if_template", "if_not_template", "while_template", "while_not_template"}
# 内部自己反复试、自己收拾的步骤：里面的小动作失败不单独求助，整步失败才求助
_WHOLE_KINDS = {"ensure_screen", "walk_to_glow", "walk_to_marker", "run_combat", "auto_chess"}
# 上一次运行刚被停止时，等它真正退出的时间
_PREVIOUS_RUN_EXIT_SECONDS = 15.0
_SETTLE_SECONDS = 0.8
_MAX_WAIT_ACTION_SECONDS = 10.0
_MARK_CHANGED = 28.0  # 图标那一块平均每个像素差这么多，就当它已经不是原来那个
_MAX_DRAG_SECONDS = 3.0
_MAX_HOLD_SECONDS = 5.0
_STATUS_TO_REPORT = {"completed": "succeeded", "skipped": "skipped", "failed": "failed", "stopped": "cancelled"}


@dataclass
class _ActiveRun:
    options: RunOptions
    recorder: RunRecorder
    thread_id: int
    assists: int = 0
    # 求助后仍按失败处理的次数；外层步骤看它就知道这次失败已经问过了
    declined: int = 0
    muted: int = 0
    limit_logged: bool = False
    script_id: str = ""
    script_name: str = ""
    script_started: float = field(default_factory=time.monotonic)


class RunSupportMixin:
    """依赖 ScriptRunner 的 _lock、_current_status、_stop_event、_pause_event 等成员。"""

    def _init_run_support(self) -> None:
        self._run_slot = threading.Lock()
        self._active_run: _ActiveRun | None = None
        self._assist_desk = AssistDesk()
        self._paused_seconds = 0.0
        self._paused_since: float | None = None
        self._user_wait_seconds = 0.0
        self._assist_wait_seconds = 0.0

    # ---- 运行报告 ----

    def current_run_id(self) -> str:
        run = self._active_run
        return run.recorder.run_id if run else ""

    def live_report(self, run_id: str) -> dict[str, Any] | None:
        run = self._active_run
        return run.recorder.snapshot() if run is not None and run.recorder.run_id == run_id else None

    def run_outcome(self, run_id: str) -> dict[str, Any] | None:
        """只有文字状态：跑没跑、跑到哪、什么结局。不带报错、认出的字和画面，给不能看那台电脑的人。"""
        report = self.live_report(run_id) or run_reports.get(run_id)
        if report is None:
            return None
        status = self.get_status()
        running = status.run_id == run_id and status.is_running
        asking = status.assist if running else None
        return {
            "run_id": run_id,
            "kind": report.get("target_type"),
            "target_id": report.get("target_id"),
            "target_name": report.get("target_name"),
            "source": report.get("source") or "",
            "outcome": report.get("outcome"),
            "started_at": report.get("started_at"),
            "elapsed_seconds": report.get("duration_seconds"),
            **(
                {
                    "step_index": status.current_step_index,
                    "total_steps": status.total_steps,
                    "paused": status.is_paused,
                    "assist_enabled": status.assist_enabled,
                }
                if running
                else {}
            ),
            **({"needs_help": asking["id"]} if asking else {}),
        }

    def _recorder(self) -> RunRecorder | None:
        run = self._active_run
        return run.recorder if run is not None else None

    def add_metric(self, key: str, label: str, value: Any, unit: str = "", group: str = "") -> bool:
        """给这次运行的报告记一项数据；同一个 key 以最后一次为准。没有运行时不记。"""
        recorder = self._recorder()
        return recorder.metric(key, label, value, unit, group) if recorder is not None else False

    def add_user_wait(self, seconds: float) -> None:
        """为了给用户让位等了多久（安静模式用），记进报告的 waits.user_seconds。"""
        seconds = max(0.0, float(seconds))
        self._user_wait_seconds += seconds
        if (recorder := self._recorder()) is not None:
            recorder.wait("user", seconds)

    def _report_stamina(self, **values: Any) -> None:
        if (recorder := self._recorder()) is not None:
            recorder.stamina(**values)

    def _report_log(self, entry: Any) -> None:
        """运行期间的警告和错误进报告的 issues。"""
        level = str(getattr(entry, "level", "")).upper()
        if level in {"WARN", "WARNING", "ERROR"} and getattr(entry, "category", "") in {"SCRIPT", "TASK", "INPUT", "CAPTURE"}:
            if (recorder := self._recorder()) is not None:
                recorder.issue("ERROR" if level == "ERROR" else "WARN", str(getattr(entry, "message", "")))

    def _report_outcome(self, entry: dict[str, Any]) -> None:
        run = self._active_run
        if run is not None:
            now = time.monotonic()
            run.recorder.script(
                str(entry.get("script_id", "")),
                str(entry.get("name", "")),
                _STATUS_TO_REPORT.get(str(entry.get("outcome")), "failed"),
                now - run.script_started,
                str(entry.get("reason", "")),
            )
            run.script_started = now

    def _scripts_mention(self, script_id: str, step_name: str) -> bool:
        """这个脚本或它调用的子脚本里有没有某种步骤。"""
        from gamesight.core.run_params import called_scripts

        scripts = {item.id: item for item in self._profile_registry.scripts()} if self._profile_registry else {}
        queue, seen = [script_id], set()
        while queue:
            current = queue.pop()
            if current in seen or current not in scripts:
                continue
            seen.add(current)
            for step in scripts[current].steps:
                if step.strip().startswith(step_name):
                    return True
                queue.extend(called_scripts(step))
        return False

    def _track_script(self, script: Any) -> None:
        if (run := self._active_run) is not None:
            run.script_id, run.script_name, run.script_started = script.id, script.name, time.monotonic()

    def _tracked_run(self, kind: str, profile: Any, game: Any | None, options: RunOptions | None, body: Callable[[], bool]) -> bool:
        """同一时间只跑一个；从开始到结束记一份报告，不管怎么结束都收尾。"""
        options = options or RunOptions()
        if not self._run_slot.acquire(blocking=False):
            with self._lock:
                busy = self._current_status.is_running
            if busy or not self._run_slot.acquire(timeout=_PREVIOUS_RUN_EXIT_SECONDS):
                log_service.error("SCRIPT", f"已经有脚本或任务在跑，没有启动「{profile.name}」。")
                return False
        try:
            self._paused_seconds, self._paused_since = 0.0, None
            self._stop_reason = ""
            source = self.selected_source()
            recorder = RunRecorder(
                run_reports,
                run_id=options.run_id or new_run_id(profile.id, run_reports.root),
                target_type=kind,
                target_id=profile.id,
                target_name=profile.name,
                game_id=str(getattr(game, "id", "") or getattr(profile, "game_id", "") or ""),
                game_name=str(getattr(game, "name", "") or ""),
                trigger=options.trigger,
                source=source if options.source is None else options.source,
            )
            self._active_run = _ActiveRun(options, recorder, threading.get_ident())
            self._run_source = source
            # 说好是远程的，来源刚好换回本机也不能操作本机
            self._watch_only_run = view_only.active() or bool(source) or bool(options.source)
            crash = ""
            try:
                if options.source not in (None, source):
                    crash = "画面来源刚换了，没有开始跑。"
                    self._mark_crashed(kind, profile, crash)
                    log_service.warn("SCRIPT", f"「{profile.name}」{crash}")
                    return False
                return body()
            except BaseException as error:
                crash = str(error) or type(error).__name__
                self._mark_crashed(kind, profile, crash)
                raise
            finally:
                recorder.finish(*self._report_result(recorder.run_id, crash))
                self._active_run = None
                self._watch_only_run = False
                self._run_source = None
        finally:
            self._run_slot.release()

    def _mark_crashed(self, kind: str, profile: Any, message: str) -> None:
        """没走到正常收尾就抛出来的异常（例如参数写错）：状态也要是失败，不能停在上一次或一直显示在跑。"""
        from gamesight.core.script_runner import ExecutionStatus

        with self._lock:
            run_id = self.current_run_id()
            if self._current_status.run_id != run_id:
                self._current_status = ExecutionStatus(
                    runner_type=kind,
                    target_id=profile.id,
                    target_name=profile.name,
                    started_at=time.time(),
                    run_id=run_id,
                    source=run.recorder.source if (run := self._active_run) is not None else "",
                )
            if self._current_status.status != "stopped":
                self._current_status.status = "failed"
                self._current_status.error_message = message
            self._current_status.is_running = False

    def _report_result(self, run_id: str, crash: str) -> tuple[str, str]:
        with self._lock:
            status = self._current_status
            state, message = status.status, status.error_message or ""
            skipped = [item for item in status.script_outcomes if item.get("outcome") == "skipped"]
        if state == "stopped":
            return "cancelled", "运行被手动停止。"
        if crash or status.run_id != run_id or state != "completed":
            return "failed", crash or message or "运行没有正常结束。"
        if skipped:
            return "partial", "；".join(f"{item.get('name')}：{item.get('reason') or '中途跳过'}" for item in skipped)
        return "succeeded", ""

    def _game_by_id(self, game_id: str) -> Any | None:
        try:
            return next((game for game in self._profile_registry.games() if game.id == game_id), None) if game_id else None
        except Exception:
            return None

    def interrupt(self, reason: str) -> None:
        """服务要退出或重启：马上给报告收尾，再停掉正在跑的。"""
        if (recorder := self._recorder()) is not None:
            recorder.finish("failed", reason)
        self.stop()

    # ---- 计时 ----

    def _pause_clock(self, paused: bool) -> None:
        now = time.monotonic()
        if paused:
            self._paused_since = now
        elif self._paused_since is not None:
            seconds, self._paused_since = now - self._paused_since, None
            self._paused_seconds += seconds
            if (recorder := self._recorder()) is not None:
                recorder.wait("paused", seconds)

    def _paused_total(self) -> float:
        since = self._paused_since
        return self._paused_seconds + (time.monotonic() - since if since is not None else 0.0)

    def _active_clock(self) -> float:
        """只算脚本自己干活的时间：等协助、给用户让位都不算。循环的总时限用它。"""
        return time.monotonic() - self._assist_wait_seconds - self._user_wait_seconds

    # ---- 键鼠的集中入口 ----

    def _open_input_session(self, kind: str, reason: str, **options: Any) -> Any:
        """协助动作发键鼠都从这里进；有安静模式的 input_session 就经过它，没有就直接执行。"""
        session = getattr(self, "input_session", None)
        return session(kind=kind, reason=reason, **options) if callable(session) else nullcontext()

    # ---- 步骤失败时求助 ----

    @contextmanager
    def _mute_assist(self) -> Iterator[None]:
        run = self._active_run
        if run is not None:
            run.muted += 1
        try:
            yield
        finally:
            if run is not None:
                run.muted -= 1

    def _step_with_help(self, step_expr: str, game: Any | None, stop_event: Any, depth: int, max_depth: int) -> bool:
        """执行一步；失败且开着协助时先求助。

        嵌套时由最里面真正失败的那一步求助：retry 只重做那一步，continue 接着做它后面的步骤，
        外层的子脚本、循环次数都不会重来。
        """
        from gamesight.core.script_runner import SkipScriptException, _parse_step_expression

        kind, params = _parse_step_expression(step_expr)
        policy = params.get("on_failure", "").strip().lower()
        explicit = policy.startswith("ask_agent")
        fallback = ""
        if explicit:
            # 体力不够这类正常情况也走失败策略，清体力默认只跳过本脚本
            fallback = policy.partition("|")[2].strip() or ("skip_script" if kind == "smart_clear_stamina" else "abort")

        run = self._active_run
        active = run is not None and run.thread_id == threading.get_ident()
        listening = active and not run.muted and not self._handling_screen and (explicit or run.options.assist)
        if not explicit and not listening:
            return self._perform_step(step_expr, game, stop_event, depth, max_depth)

        evt = stop_event or self._stop_event
        while True:
            declined = run.declined if active else 0
            try:
                with self._mute_assist() if kind in _WHOLE_KINDS else nullcontext():
                    return self._perform_step(step_expr, game, stop_event, depth, max_depth, on_failure="abort" if explicit else "")
            except view_only.ViewOnlyError:
                raise  # 点什么都不会发出去，不求助，也不按失败策略跳过
            except Exception as error:
                if evt.is_set() or self._stop_event.is_set():
                    raise
                reason = str(getattr(error, "reason", "") or error) or type(error).__name__
                answer = "unavailable"
                if listening and run.declined == declined and self._worth_asking(kind, error):
                    answer = self.ask_for_help(reason, step=step_expr, game=game, force=explicit, stop_event=evt)
                if answer == "retry":
                    continue
                if answer == "continue":
                    return True
                if answer == "stopped":
                    return False
                if answer == "skip_script":
                    raise SkipScriptException(reason) from error
                if answer == "abort" and isinstance(error, SkipScriptException):
                    raise RuntimeError(reason) from error
                if answer == "abort":
                    raise
                if explicit and fallback in {"skip_script", "exit_script", "abort_script"}:
                    raise SkipScriptException(reason) from error
                if explicit and fallback in {"skip", "continue", "ignore"}:
                    log_service.warn("SCRIPT", f"⚠️ {reason}，按失败策略【跳过本动作】继续。")
                    self._record_step_skip(reason)
                    return True
                raise

    def _worth_asking(self, kind: str, error: Exception) -> bool:
        from gamesight.core.recovery import GameInterrupted
        from gamesight.core.script_runner import GameHungError, GameNotRunningError, SkipScriptException
        from gamesight.input.quiet import QuietUnavailable

        if getattr(error, "expected", False):
            return False
        if isinstance(error, GameNotRunningError):
            return False
        # 游戏断了由恢复流程处理；没开恢复或次数用完时才值得问
        if self._can_recover() and (isinstance(error, GameInterrupted) or self._lost_game(self._step_game)):
            return False
        hopeless = (
            # 卡死只能重开，由重开流程处理；步骤写错了，点什么都没用
            isinstance(error, (GameHungError, QuietUnavailable, RecursionError, ValueError, NotImplementedError))
            or type(error) is PermissionError  # 权限不够，协助动作同样发不出去
            or (kind in _BRANCH_KINDS and isinstance(error, SkipScriptException))
            # 缺素材可以现裁一张再重试；缺脚本、缺档案点什么都没用
            or (isinstance(error, FileNotFoundError) and kind not in {"find_template", "retry_until", *_BRANCH_KINDS})
        )
        if hopeless:
            try:
                error.expected = True  # type: ignore[attr-defined]  # 外层步骤也不用再问
            except AttributeError:
                pass
        return not hopeless

    def ask_for_help(
        self, reason: str, *, step: str = "", game: Any | None = None, force: bool = False, stop_event: Any = None
    ) -> str:
        """停在原地求助，等到有结果为止。只能在执行脚本的线程里调用。

        返回 retry / continue / skip_script / abort / timeout / stopped；没开协助、次数用完时返回
        unavailable。timeout 和 unavailable 时调用方按自己原来的失败策略处理。
        """
        run = self._active_run
        if run is None or run.thread_id != threading.get_ident() or not (force or run.options.assist):
            return "unavailable"
        if run.assists >= max(0, run.options.assist_limit):
            run.declined += 1
            if not run.limit_logged:
                run.limit_logged = True
                log_service.warn("SCRIPT", f"这次运行已经求助 {run.assists} 次，到上限了，之后的失败按原来的失败策略处理。")
            return "unavailable"
        run.assists += 1
        resolution = self._hold_for_answer(run, reason, step, game, stop_event, run.options.assist_timeout_seconds).resolution
        if resolution in {"skip_script", "abort", "timeout"}:
            run.declined += 1
        return resolution

    def _ask_about_display(self, reason: str, over: Any) -> None:
        """虚拟屏一直没恢复：用求助通道告诉接手的人。恢复了自动收起；要求中断就停掉运行。"""
        run = self._active_run
        if run is None or run.thread_id != threading.get_ident() or not run.options.assist:
            log_service.warn("SCRIPT", f"🛡️ {reason}")
            return
        asked = self._hold_for_answer(run, reason, "虚拟屏", None, None, MAX_TIMEOUT_SECONDS, until=over)
        if asked.resolution in {"abort", "skip_script"}:
            self._stop_event.set()

    def ask_choice(
        self, reason: str, options: list[str], *, seconds: float, step: str = "", game: Any | None = None, stop_event: Any = None
    ) -> tuple[str, int, str, str]:
        """请接手的 agent 或用户几选一，返回（结果, 选项编号, 谁选的, 说明）；编号从 1 开始，没选出来是 0。

        不占求助次数，等的时间单独给。没开协助的运行没有人接手，直接返回 unavailable，不等。
        """
        run = self._active_run
        if run is None or run.thread_id != threading.get_ident() or not run.options.assist:
            return "unavailable", 0, "", ""
        asked = self._hold_for_answer(run, reason, step, game, stop_event, seconds, options)
        return asked.resolution, asked.choice, asked.by, asked.note

    def _hold_for_answer(
        self, run: _ActiveRun, reason: str, step: str, game: Any | None, stop_event: Any, seconds: float, options: list[str] | None = None,
        *, until: Any = None,
    ) -> AssistSession:  # fmt: skip
        """停住等处理，返回已经有结果的那次求助。until 给了就不拍画面，它返回真时自动结束。"""
        game = game or self._step_game
        evt = stop_event or self._stop_event
        timeout = min(MAX_TIMEOUT_SECONDS, max(MIN_TIMEOUT_SECONDS, float(seconds)))

        # 等人的时候不能一直按着键；处理完再按回去，后面的步骤才接得上
        with self._lock:
            held_keys, held_buttons = tuple(self._held_scan_codes), tuple(self._held_mouse_buttons)
        self._release_held_inputs()

        def clock() -> float:
            return time.monotonic() - self._paused_total()

        started, user_before = clock(), self._user_wait_seconds
        session = AssistSession(
            run_id=run.recorder.run_id,
            reason=reason,
            step=step,
            deadline=0.0,
            script_id=run.script_id,
            script_name=run.script_name,
            goal=self._script_goal(run.script_id),
            options=list(options or ()),
        )
        if until is None:
            self._look_for_assist(session, game)
        else:
            session.look(b"", [], "游戏正藏着")
        session.deadline = clock() + timeout
        run.recorder.assist_opened(session.id, reason, step, session.opened_at)
        with self._lock:
            if self._current_status.is_running and not self._current_status.is_paused:
                self._current_status.status = "needs_help"
        if options:
            log_service.info("SCRIPT", f"🙋 请人选一个（最多等 {timeout:.0f} 秒）：{reason}")
        else:
            log_service.warn("SCRIPT", f"🆘 卡在「{step or reason}」，等待协助（最多 {timeout:.0f} 秒）：{reason}")
        if self._overlay:
            self._overlay.write("等待协助处理")

        resolution, by, note = self._assist_desk.serve(
            session,
            stopped=lambda: evt.is_set() or self._stop_event.is_set() or (until is not None and until()),
            paused=lambda: not self._pause_event.is_set(),
            clock=clock,
            perform=lambda opened, request: self._perform_assist(opened, request, game),
        )

        waited = max(0.0, clock() - started - (self._user_wait_seconds - user_before))
        self._assist_wait_seconds += waited
        run.recorder.wait("assist", waited)
        run.recorder.assist_closed(session.id, resolution, by, note)
        with self._lock:
            if self._current_status.is_running and self._current_status.status == "needs_help":
                self._current_status.status = "running"
        if until is not None:
            return session
        if options:
            log_service.info("SCRIPT", f"🙋 收到回复：{session.choice or resolution}（{note}）" if by in {"agent", "user"} else "🙋 没有等到选择")
        elif resolution != "stopped":
            who = {"agent": "agent", "user": "用户"}.get(by, "")
            result = {
                "retry": "重试这一步",
                "continue": "当作已完成，继续下一步",
                "skip_script": "跳过这个脚本",
                "abort": "中断运行",
                "timeout": "没等到处理，按原来的失败策略继续",
            }[resolution]
            log_service.info("SCRIPT", f"🆘 求助结束：{who}{result}" + (f"（{note}）" if note else ""))
        if resolution in {"retry", "continue"}:
            if not self._wait_if_paused(evt):
                session.resolution, session.choice = "stopped", 0
                return session
            if held_keys or held_buttons:
                controller = self._get_controller()
                with self._open_input_session("tap", "恢复求助前按住的键"):
                    for scan_code in held_keys:
                        self._track_key_down(scan_code, controller)
                    for button in held_buttons:
                        self._track_mouse_down(button, controller)
        return session

    # ---- 协助动作 ----

    def assist_act(self, run_id: str, assist_id: str, action: str, *, note: str = "", **params: Any) -> dict[str, Any]:
        """接口线程调用：求助期间做一个动作，返回结果和做完后的画面。"""
        return self._assist_desk.act(run_id, assist_id, action, note[:300], params)

    def assist_finish(
        self, assist_id: str, resolution: str, *, note: str = "", by: str = "agent", run_id: str = "", choice: int = 0
    ) -> dict[str, Any]:
        active = self._active_run
        result = self._assist_desk.finish(assist_id, resolution, note=note[:300], by=by, run_id=run_id, choice=choice)
        return {**result, "assist_enabled": bool(active and active.options.assist)}

    def _script_goal(self, script_id: str) -> str:
        scripts = self._profile_registry.scripts() if self._profile_registry else ()
        return next((str(item.description or "")[:300] for item in scripts if item.id == script_id), "")

    def assist_screenshot(self, assist_id: str, *, marked: bool = False) -> bytes:
        return self._assist_desk.screenshot(assist_id, marked=marked)

    def _look_for_assist(self, session: AssistSession, game: Any | None) -> Any | None:
        """拍一张现在的画面、认字、看是不是不许碰的画面；返回这一帧，拍不到返回 None。"""
        from gamesight.vision.ocr import text_reader
        from gamesight.vision.screens import forbidden_screen

        try:
            import cv2

            frame, _hwnd, _origin = self._latest_match_frame()
            encoded_ok, encoded = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
            screenshot = encoded.tobytes() if encoded_ok else b""
        except Exception as error:
            log_service.debug("CAPTURE", f"求助时没拍到画面: {error}")
            session.look(b"", [], "")
            return None
        try:
            lines = text_reader.read(frame, lang=str(getattr(game, "ocr_lang", "") or ""))
            height, width = frame.shape[:2]
            rule = forbidden_screen(self._screen_rules(game), lines, (width, height))
            marks = self._icon_marks(frame, lines)
            session.look(screenshot, [line.text for line in lines][:60], rule.name if rule else "", marks, frame)
        except Exception as error:
            # 看不清是不是付费、账号这类画面，就按不许碰处理
            log_service.debug("CAPTURE", f"求助时没认出画面文字: {error}")
            session.look(screenshot, [], "没能认清的画面")
        return frame

    @staticmethod
    def _icon_marks(frame: Any, lines: list[Any]) -> list[Any]:
        from gamesight.vision.icon_marks import find_icons

        try:
            return find_icons(frame, [line.box for line in lines])
        except Exception as error:
            log_service.debug("CAPTURE", f"没能给图标编号: {error}")
            return []

    def _perform_assist(self, session: AssistSession, request: AssistRequest, game: Any | None) -> dict[str, Any]:
        action, params = request.action, request.params
        entry: dict[str, Any] = {"kind": action, "detail": "", "at": round(time.time(), 3), "note": request.note, "result": "ok"}
        error = ""
        try:
            if action == "wait":
                seconds = min(_MAX_WAIT_ACTION_SECONDS, max(0.1, float(params.get("seconds") or 2.0)))
                entry["detail"] = f"等 {seconds:g} 秒"
                if not self._assist_desk.commit(request):
                    raise RuntimeError("这次求助已经结束，没有执行。")
                self._stop_event.wait(seconds)
            else:
                if self.watching_remote():
                    self._require_remote_input(f"协助动作 {action}")
                entry["detail"] = self._send_assist_input(session, request, game)
                self._stop_event.wait(_SETTLE_SECONDS)
        except Exception as failure:
            error = str(failure) or type(failure).__name__
            entry["result"] = error
            self._release_held_inputs()
        entry["detail"] = entry["detail"] or self._describe_assist(params)
        if (recorder := self._recorder()) is not None:
            recorder.assist_action(session.id, entry)
        log_service.info("INPUT", f"🆘 协助动作 {action} {entry['detail']}" + (f"没有执行：{error}" if error else ""))
        self._look_for_assist(session, game)
        return {
            "ok": not error,
            "action": action,
            "detail": entry["detail"],
            **({"error": error} if error else {}),
            "actions_left": session.actions_left,
            "seen_text": list(session.seen_text),
            "forbidden": session.forbidden,
        }

    @staticmethod
    def _describe_assist(params: dict[str, Any]) -> str:
        return " ".join(f"{key}={value}" for key, value in params.items() if value not in (None, ""))

    def _send_assist_input(self, session: AssistSession, request: AssistRequest, game: Any | None) -> str:
        """核对画面后发一次键鼠；不满足条件就抛错，什么都不发。返回给人看的说明。"""
        pointed = self._pointed_mark(session, request)  # 编号是对着调用方看到的那张图说的，要在重新看画面之前取
        leaving = request.action == "key" and str(request.params.get("key") or "").strip().lower() == "esc"
        frame = self._checked_assist_frame(session, game, leaving=leaving)
        if pointed is not None:
            self._require_same_icon(pointed, frame)
        height, width = frame.shape[:2]
        controller = self._get_controller()
        if controller is None:
            raise RuntimeError("这台机器发不了键鼠。")
        looked_at = time.monotonic()
        # 画面是现在看的：途中让给用户就作废，不能等他停手后点在变了的画面上；调用方撤回后也不再等
        with self._open_input_session(
            "tap", f"协助动作 {request.action}", once=True, cancelled=lambda: request.state == "cancelled"
        ):
            if time.monotonic() - looked_at > 2.0:  # 等用户空出键鼠期间画面可能已经变了
                frame = self._checked_assist_frame(session, game, leaving=leaving)
            if pointed is not None:
                self._require_same_icon(pointed, frame)
            send, detail = self._plan_assist_input(request, frame, (width, height), game, controller)
            if self._stop_event.is_set() or not self._pause_event.is_set() or not self._assist_desk.commit(request):
                raise RuntimeError("运行已停止、暂停，或这次求助已经结束，没有执行。")
            send()
        return detail

    @staticmethod
    def _pointed_mark(session: AssistSession, request: AssistRequest) -> tuple[Any, Any] | None:
        number = request.params.pop("mark", None)
        if not number:
            return None
        if request.action not in {"click", "drag", "scroll"}:
            raise ValueError("mark 只能配合 click、drag、scroll")
        mark = next((item for item in session.marks if item.id == int(number)), None)
        if mark is None:
            raise ValueError(f"截图上没有编号 {number}，现在的编号是 1～{len(session.marks)}" if session.marks else "这张截图上没有编号")
        request.params["x"], request.params["y"] = mark.center
        return mark, session.frame

    @staticmethod
    def _require_same_icon(pointed: tuple[Any, Any], frame: Any) -> None:
        import cv2

        mark, before = pointed
        box = mark.box
        area = (slice(box.y, box.y + box.height), slice(box.x, box.x + box.width))
        if before.shape != frame.shape or cv2.absdiff(before[area][:, :, :3], frame[area][:, :, :3]).mean() > _MARK_CHANGED:
            raise RuntimeError(f"{mark.id} 号图标那里的画面已经变了，没有点；看新的截图重新选。")

    def _checked_assist_frame(self, session: AssistSession, game: Any | None, *, leaving: bool = False) -> Any:
        """``leaving``：只是按 Esc 退出去，不小心进了不许操作的画面时也放行。"""
        frame = self._look_for_assist(session, game)
        if frame is None:
            raise RuntimeError("截不到游戏画面，看不清就不点。")
        if session.forbidden and not leaving:
            raise RuntimeError(f"现在停在「{session.forbidden}」，这类画面不允许协助操作，只能按 Esc 退出去；退不出去就请用户来处理。")
        return frame

    def _plan_assist_input(
        self, request: AssistRequest, frame: Any, size: tuple[int, int], game: Any | None, controller: Any
    ) -> tuple[Callable[[], Any], str]:
        """检查参数，返回（执行它的函数, 说明）。坐标都是画面像素。"""
        from gamesight.core.script_runner import _resolve_scancode

        params = request.params
        width, height = size

        def point(x: Any, y: Any, what: str = "坐标") -> tuple[int, int]:
            if x is None or y is None:
                raise ValueError(f"{request.action} 需要 x 和 y")
            px, py = round(float(x)), round(float(y))
            if not (0 <= px < width and 0 <= py < height):
                raise ValueError(f"{what} ({px}, {py}) 不在游戏画面 {width}x{height} 里")
            return px, py

        def step(expr: str) -> None:
            if not self._perform_step(expr, game, self._stop_event, 0, 10):
                raise RuntimeError("运行已停止")

        if request.action == "click":
            x, y = point(params.get("x"), params.get("y"))
            return lambda: step(f"click(x={x}, y={y})"), f"({x}, {y})"

        if request.action == "click_text":
            x, y, label = self._find_assist_text(params, frame, game)
            return lambda: step(f"click(x={x}, y={y})"), f"「{label}」({x}, {y})"

        if request.action == "key":
            key = str(params.get("key") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9]{1,12}", key) or _resolve_scancode(key) <= 0:
                raise ValueError(f"不认识的按键「{key}」，写单个键名，例如 Esc、F1、W、Enter")
            if key.upper() == "WIN":
                raise ValueError("不能按 Win 键")
            hold = min(_MAX_HOLD_SECONDS, max(0.0, float(params.get("seconds") or 0.0)))
            if hold:
                return lambda: step(f"hold_key(scan_code={key}, seconds={hold})"), f"{key} 按住 {hold:g} 秒"
            return lambda: step(f"press_scan_codes(scan_code={key})"), key

        if request.action == "scroll":
            dx, dy = (max(-20, min(20, round(float(params.get(name) or 0)))) for name in ("dx", "dy"))
            if not dx and not dy:
                raise ValueError("scroll 需要 dx 或 dy（滚动格数，dy 为负是往下）")
            x, y = width // 2, height // 2
            if params.get("x") is not None or params.get("y") is not None:
                x, y = point(params.get("x"), params.get("y"))

            def scroll() -> None:
                step(f"input_move(x={x}, y={y})")
                step(f"input_scroll(dx={dx}, dy={dy})")

            return scroll, f"在 ({x}, {y}) 滚动 dx={dx} dy={dy}"

        # drag
        x, y = point(params.get("x"), params.get("y"), "起点")
        dx, dy = float(params.get("dx") or 0), float(params.get("dy") or 0)
        if not dx and not dy:
            raise ValueError("drag 需要 dx 或 dy（从 x、y 拖动多少像素）")
        end_x, end_y = point(x + dx, y + dy, "终点")
        seconds = min(_MAX_DRAG_SECONDS, max(0.2, float(params.get("seconds") or 0.6)))

        def drag() -> None:
            moves = max(5, round(seconds / 0.03))
            step(f"input_move(x={x}, y={y})")
            time.sleep(0.06)
            self._track_mouse_down("left", controller)
            try:
                for index in range(1, moves + 1):
                    if self._stop_event.is_set():
                        raise RuntimeError("运行已停止")
                    at = self._resolve_screen_point(round(x + dx * index / moves), round(y + dy * index / moves), game)
                    controller.move_to(*at)
                    time.sleep(seconds / moves)
                time.sleep(0.08)
            finally:
                self._track_mouse_up("left", controller)

        return drag, f"从 ({x}, {y}) 拖到 ({end_x}, {end_y})"

    def _find_assist_text(self, params: dict[str, Any], frame: Any, game: Any | None) -> tuple[int, int, str]:
        from gamesight.vision.ocr import find_in_lines, text_reader

        text = str(params.get("text") or "").strip()
        if not text:
            raise ValueError("click_text 需要 text")
        hits = find_in_lines(text_reader.read(frame, lang=str(getattr(game, "ocr_lang", "") or "")), text)
        if not hits:
            raise RuntimeError(f"画面上没有「{text}」")
        if params.get("x") is not None and params.get("y") is not None:
            near = (float(params["x"]), float(params["y"]))
            hits.sort(key=lambda hit: (hit.center[0] - near[0]) ** 2 + (hit.center[1] - near[1]) ** 2)
        elif len(hits) > 1:
            whole = [hit for hit in hits if hit.line.text.strip() == text]
            if len(whole) == 1:  # 整行就是这几个字的是按钮，其余是说明里提到的
                return (*whole[0].center, whole[0].line.text)
            places = "、".join(f"「{hit.line.text}」({hit.center[0]}, {hit.center[1]})" for hit in hits[:6])
            raise RuntimeError(f"画面上有 {len(hits)} 处「{text}」：{places}。再给一个 x、y，点离它最近的那处。")
        return (*hits[0].center, hits[0].line.text)

    # ---- report 步骤 ----

    def _execute_report(self, params: dict[str, str], game: Any | None) -> bool:
        """把一项数据记进报告：直接写的 value，或从画面某一块读出来的。读不到只记一条警告。"""
        from gamesight.core.script_runner import GameHungError
        from gamesight.vision.ocr import parse_region, text_reader

        key = params.get("key", "").strip()
        label = params.get("label", "").strip() or key
        value = params.get("value", "").strip()
        region, pattern = params.get("text_region", "").strip(), params.get("pattern", "").strip()
        try:
            if not value and (region or pattern):
                frame, _hwnd, _origin = self._latest_match_frame()
                height, width = frame.shape[:2]
                lines = text_reader.read(
                    frame, region=parse_region(region, (width, height)), lang=str(getattr(game, "ocr_lang", "") or "")
                )
                seen = " ".join(line.text for line in lines).strip()
                if pattern:
                    found = re.search(pattern, seen)
                    value = next((part for part in (*found.groups(), found.group(0)) if part), "") if found else ""
                else:
                    value = seen
                if not value:
                    raise RuntimeError(f"画面上读到的是「{seen[:80]}」" if seen else "那一块画面上没有文字")
            if not value or not label:
                raise RuntimeError("没有取到值" if label else "key 和 label 至少写一个")
        except GameHungError:
            raise
        except Exception as error:
            log_service.warn("SCRIPT", f"📊 没读到「{label or 'report'}」，这项不进报告：{error}")
            return True
        self.add_metric(key or label, label, value, params.get("unit", "").strip(), params.get("group", "").strip())
        log_service.info("SCRIPT", f"📊 {label}：{value}{params.get('unit', '')}")
        return True
